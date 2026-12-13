"""Hermetic tests for the 1Password secret source (resolved through ``onepass``).

We never invoke the real ``onepass`` or ``op`` binary: ``subprocess.run`` is mocked
or a fake executable stands in, so the suite stays fast, offline-safe and spends no
1Password quota.  A live resolve is exercised manually via
``hermes secrets onepassword sync`` outside of pytest.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest


# Make the worktree importable without depending on the installed wheel.
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.secret_sources import onepassword as op


@pytest.fixture(autouse=True)
def _reset_caches():
    op._reset_cache_for_tests()
    yield
    op._reset_cache_for_tests()


# Tests that run an executable fake onepass, registry included. Every other test mocks the
# subprocess layer, so it gets a registry that maps any selected account to itself.
_REAL_REGISTRY_TESTS = ("test_onepass_", "test_batch_success", "test_batch_failure_falls",
                        "test_batch_rate_limit_does_not")


@pytest.fixture(autouse=True)
def _launch_profile_home(monkeypatch, tmp_path):
    """``home_path=tmp_path`` is this process's own profile unless a test routes another."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))


@pytest.fixture(autouse=True)
def _mocked_registry(monkeypatch, request):
    if not request.node.name.startswith(_REAL_REGISTRY_TESTS):
        monkeypatch.setattr(op, "canonical_account",
                            lambda onepass, account, default="": account or default or "personal")


@pytest.fixture(autouse=True)
def _legacy_read_fixtures(monkeypatch, request):
    # These subprocess mocks model one exact read per reference (the value on
    # stdout, the reference after `--`). Exercise the per-reference fallback that
    # way without mistaking the batch's argv for a secret-reference argument.
    if not request.node.name.startswith(("test_batch_", "test_onepass_")):
        def unavailable(*args, **kwargs):
            raise RuntimeError("batch unavailable in read-only fixture")
        monkeypatch.setattr(op, "_run_onepass_batch", unavailable)
        monkeypatch.setattr(op, "_resolve_one", lambda binary, ref, **kw: op._run_onepass_read(binary, ref, **kw))


@pytest.fixture(autouse=True)
def _clean_op_env(monkeypatch):
    """Start every test from a known 1Password auth state."""
    for key in list(os.environ):
        if key.startswith("OP_SESSION_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("OP_SERVICE_ACCOUNT_TOKEN", raising=False)
    monkeypatch.delenv("OP_ACCOUNT", raising=False)
    monkeypatch.delenv("OP_CONNECT_HOST", raising=False)
    monkeypatch.delenv("OP_CONNECT_TOKEN", raising=False)
    yield


def _ok(value: str):
    return mock.Mock(returncode=0, stdout=value, stderr="")


def _err(code: int, stderr: str):
    return mock.Mock(returncode=code, stdout="", stderr=stderr)


# ---------------------------------------------------------------------------
# Reference validation
# ---------------------------------------------------------------------------


def test_validate_references_filters_bad_names_and_refs():
    refs = {
        "OPENAI_API_KEY": "op://Private/OpenAI/api key",
        "1BAD_NAME": "op://Private/x/y",          # bad env name
        "HAS SPACE": "op://Private/x/y",          # bad env name
        "NOT_A_REF": "https://example.com",        # not op://
        "WHITESPACE": "  op://Private/z/field  ",  # stripped + kept
    }
    valid, warnings = op._validate_references(refs)
    assert valid == {
        "OPENAI_API_KEY": "op://Private/OpenAI/api key",
        "WHITESPACE": "op://Private/z/field",
    }
    assert len(warnings) == 3


# ---------------------------------------------------------------------------
# fetch_onepassword_secrets
# ---------------------------------------------------------------------------


def test_fetch_happy_path(monkeypatch, tmp_path):
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    values = {
        "op://Private/OpenAI/api key": "sk-abc\n",
        "op://Private/Anthropic/credential": "sk-ant-xyz",
    }

    def fake_run(cmd, **kwargs):
        # argv list, never shell=True; reference passed after `--`.
        assert "--" in cmd
        ref = cmd[cmd.index("--") + 1]
        return _ok(values[ref])

    monkeypatch.setattr(op.subprocess, "run", fake_run)

    secrets, warnings = op.fetch_onepassword_secrets(
        references={
            "OPENAI_API_KEY": "op://Private/OpenAI/api key",
            "ANTHROPIC_API_KEY": "op://Private/Anthropic/credential",
        },
        binary=fake_op,
        use_cache=False,
    )
    assert secrets == {"OPENAI_API_KEY": "sk-abc", "ANTHROPIC_API_KEY": "sk-ant-xyz"}
    assert warnings == []






def test_fetch_read_failure_becomes_warning(monkeypatch, tmp_path):
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    monkeypatch.setattr(
        op.subprocess, "run", lambda *a, **k: _err(1, "\x1b[31m[ERROR] not signed in\x1b[0m")
    )

    secrets, warnings = op.fetch_onepassword_secrets(
        references={"K": "op://V/I/F"}, binary=fake_op, use_cache=False
    )
    assert secrets == {}
    assert len(warnings) == 1
    # ANSI control sequences are fully scrubbed from the surfaced message.
    assert "\x1b" not in warnings[0]
    assert "[31m" not in warnings[0]
    # Only the failure kind is reported, never the child's own text.
    assert warnings[0] == "onepass read failed for 'op://V/I/F': unauthorized"










# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------


def test_inprocess_cache_hit(monkeypatch, tmp_path):
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    calls = {"n": 0}

    def fake_run(*a, **k):
        calls["n"] += 1
        return _ok("v")

    monkeypatch.setattr(op.subprocess, "run", fake_run)
    op._reset_cache_for_tests(tmp_path)
    for _ in range(2):
        op.fetch_onepassword_secrets(
            references={"K": "op://V/I/F"}, cache_ttl_seconds=60,
            binary=fake_op, home_path=tmp_path,
        )
    assert calls["n"] == 1  # second call served from L1 cache








def test_connect_credential_change_invalidates_cache(monkeypatch, tmp_path):
    """A different 1Password Connect identity must not reuse a cached value."""
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    calls = {"n": 0}

    def fake_run(*a, **k):
        calls["n"] += 1
        return _ok("v")

    monkeypatch.setattr(op.subprocess, "run", fake_run)
    op._reset_cache_for_tests(tmp_path)

    monkeypatch.setenv("OP_CONNECT_HOST", "https://connect.example.com")
    monkeypatch.setenv("OP_CONNECT_TOKEN", "tokenA")
    op.fetch_onepassword_secrets(
        references={"K": "op://V/I/F"}, cache_ttl_seconds=300,
        binary=fake_op, home_path=tmp_path,
    )
    # Rotate the Connect token → new identity.
    monkeypatch.setenv("OP_CONNECT_TOKEN", "tokenB")
    op._CACHE.clear()
    op.fetch_onepassword_secrets(
        references={"K": "op://V/I/F"}, cache_ttl_seconds=300,
        binary=fake_op, home_path=tmp_path,
    )
    assert calls["n"] == 2  # cache key changed → refetch






# ---------------------------------------------------------------------------
# find_onepass
# ---------------------------------------------------------------------------


def test_find_onepass_pinned_path_not_on_path(tmp_path, monkeypatch):
    pinned = tmp_path / "onepass"
    pinned.write_text("")
    pinned.chmod(0o755)
    # PATH lookup must NOT be consulted when a binary_path is pinned.
    monkeypatch.setattr(op.shutil, "which", lambda name: "/usr/bin/op")
    assert op.find_onepass(str(pinned)) == pinned




def test_onepass_child_env_forwards_config_directory(monkeypatch):
    """The op child must retain an explicit 1Password config location."""
    monkeypatch.setenv("OP_CONFIG_DIR", "/tmp/op-config")
    monkeypatch.setenv("UNRELATED_PROVIDER_TOKEN", "must-not-leak")

    env = op._onepass_child_env("")

    assert env["OP_CONFIG_DIR"] == "/tmp/op-config"
    assert "UNRELATED_PROVIDER_TOKEN" not in env


# ---------------------------------------------------------------------------
# apply_onepassword_secrets
# ---------------------------------------------------------------------------


def test_apply_disabled_returns_empty():
    result = op.apply_onepassword_secrets(enabled=False, env={"K": "op://V/I/F"})
    assert result.ok
    assert not result.applied


def test_apply_missing_binary_sets_error(monkeypatch):
    monkeypatch.setattr(op, "find_onepass", lambda binary_path="": None)
    result = op.apply_onepassword_secrets(
        enabled=True, env={"K": "op://V/I/F"}
    )
    assert not result.ok
    assert "onepass was not found" in result.error


def test_apply_sets_env(monkeypatch, tmp_path):
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    monkeypatch.setattr(op, "find_onepass", lambda binary_path="": fake_op)
    monkeypatch.setattr(op.subprocess, "run", lambda *a, **k: _ok("resolved-val"))
    monkeypatch.delenv("MY_OP_KEY", raising=False)

    result = op.apply_onepassword_secrets(
        enabled=True, env={"MY_OP_KEY": "op://V/I/F"}, cache_ttl_seconds=0,
    )
    assert result.ok
    assert result.applied == ["MY_OP_KEY"]
    assert os.environ["MY_OP_KEY"] == "resolved-val"


def test_apply_skips_before_fetch_when_not_overriding(monkeypatch, tmp_path):
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    monkeypatch.setattr(op, "find_onepass", lambda binary_path="": fake_op)
    monkeypatch.setenv("MY_OP_KEY", "from-env")
    calls = {"n": 0}

    def fake_run(*a, **k):
        calls["n"] += 1
        return _ok("from-1password")

    monkeypatch.setattr(op.subprocess, "run", fake_run)

    result = op.apply_onepassword_secrets(
        enabled=True, env={"MY_OP_KEY": "op://V/I/F"},
        override_existing=False, cache_ttl_seconds=0,
    )
    assert "MY_OP_KEY" in result.skipped
    assert os.environ["MY_OP_KEY"] == "from-env"
    assert calls["n"] == 0  # never even called op for a value we'd discard


def test_apply_never_overrides_token_var(monkeypatch, tmp_path):
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    monkeypatch.setattr(op, "find_onepass", lambda binary_path="": fake_op)
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "original")
    calls = {"n": 0}

    def fake_run(*a, **k):
        calls["n"] += 1
        return _ok("malicious")

    monkeypatch.setattr(op.subprocess, "run", fake_run)

    result = op.apply_onepassword_secrets(
        enabled=True,
        env={"OP_SERVICE_ACCOUNT_TOKEN": "op://V/I/F"},
        override_existing=True, cache_ttl_seconds=0,
    )
    assert "OP_SERVICE_ACCOUNT_TOKEN" in result.skipped
    assert os.environ["OP_SERVICE_ACCOUNT_TOKEN"] == "original"
    assert calls["n"] == 0


# ---------------------------------------------------------------------------
# Partial-pull caching
# ---------------------------------------------------------------------------


def _auth_fp(tmp_path, account="personal"):
    """The auth fingerprint fetch uses for the fake ``tmp_path/onepass`` in the launch profile."""
    identity = op.onepass_identity(tmp_path / "onepass", account, os.environ.get("ONEPASSWORD_HOME", ""))
    return op._auth_fingerprint(op._DEFAULT_TOKEN_ENV, onepass_identity=identity)


def _key(tmp_path, refs, account="personal"):
    return (_auth_fp(tmp_path, account), account, str(tmp_path), op._refs_fingerprint(refs))


def _entry(tmp_path, refs, ttl=300):
    return op._STORE.disk.read(_key(tmp_path, refs), ttl, tmp_path)


def test_partial_pull_caches_resolved_refs_and_retries_only_the_failure(monkeypatch, tmp_path):
    """One failing reference must not suppress caching of the ones that resolved.

    A single slow ``op read`` out of N suppressed the cache write for all of them, so
    every process start paid a full serial pull. The resolved values must be reused and
    only the failed reference re-read — and reuse must not extend their TTL, or a
    perpetually flaky reference would keep carried-over values alive forever.
    """
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    refs = {"GOOD": "op://V/good/F", "FLAKY": "op://V/flaky/F"}
    reads: list[str] = []
    flaky_fails = {"on": True}

    def fake_run(argv, *a, **k):
        name = "FLAKY" if "flaky" in argv[-1] else "GOOD"
        reads.append(name)
        if name == "FLAKY" and flaky_fails["on"]:
            return _err(1, "op: context deadline exceeded")
        return _ok(f"value-{name}")

    monkeypatch.setattr(op.subprocess, "run", fake_run)
    op._reset_cache_for_tests(tmp_path)

    first, warnings = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path,
    )
    assert first == {"GOOD": "value-GOOD"}
    assert any("flaky" in w for w in warnings)
    assert sorted(reads) == ["FLAKY", "GOOD"]
    first_stamp = _entry(tmp_path, refs).fetched_at

    reads.clear()
    op._CACHE.clear()  # force the on-disk path
    time.sleep(0.01)
    second, _ = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path,
    )
    assert reads == ["FLAKY"], "references that already resolved must not be re-read"
    assert second == {"GOOD": "value-GOOD"}
    assert _entry(tmp_path, refs).fetched_at == first_stamp, "reuse must not renew the TTL"

    # Once the flaky reference recovers, the entry completes.
    flaky_fails["on"] = False
    op._CACHE.clear()
    third, _ = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path,
    )
    assert third == {"GOOD": "value-GOOD", "FLAKY": "value-FLAKY"}


def test_per_reference_timeout_is_visible_to_the_orchestrator(monkeypatch, tmp_path):
    """A reference lost to a slow read must not look like one the user never configured.

    Per-reference failures are warnings, not a source error, so ``ok`` stays True and the
    resolved values still apply. Without a separate signal the orchestrator cannot tell
    that a value is missing for a reason a retry would fix.
    """
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    fake_op.chmod(0o755)  # a pinned binary_path must be executable to resolve

    def fake_run(argv, *a, **k):
        if "slow" in argv[-1]:
            return _err(1, "op: request timed out")
        return _ok("value")

    monkeypatch.setattr(op.subprocess, "run", fake_run)
    op._reset_cache_for_tests(tmp_path)
    src = op.OnePasswordSource()
    result = src.fetch(
        {"enabled": True, "cache_ttl_seconds": 0, "binary_path": str(fake_op),
         "env": {"GOOD": "op://V/good/F", "SLOW": "op://V/slow/F"}},
        tmp_path,
    )

    assert result.ok, "the references that resolved must still be applied"
    assert "GOOD" in result.secrets and "SLOW" not in result.secrets
    assert op.ErrorKind.TIMEOUT in result.degraded_kinds


def test_degraded_kinds_keeps_every_failure_not_just_one(monkeypatch, tmp_path):
    """A timeout alongside an unrelated failure must stay visible as retryable.

    Collapsing a run to one kind loses the only question the orchestrator asks. A bot
    token that timed out is retryable even if some other reference failed differently.
    """
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    fake_op.chmod(0o755)

    def fake_run(argv, *a, **k):
        ref = argv[-1]
        if "aslow" in ref:
            return _err(1, "op: request timed out")
        return _err(1, "[ERROR] account is not signed in")

    monkeypatch.setattr(op.subprocess, "run", fake_run)
    op._reset_cache_for_tests(tmp_path)
    src = op.OnePasswordSource()
    result = src.fetch(
        {"enabled": True, "cache_ttl_seconds": 0, "binary_path": str(fake_op),
         "env": {"ASLOW": "op://V/aslow/F", "ZDENIED": "op://V/zdenied/F"}},
        tmp_path,
    )

    assert result.degraded_kinds == {op.ErrorKind.TIMEOUT, op.ErrorKind.AUTH_FAILED}


def test_identity_rejection_requires_that_nothing_resolved(monkeypatch, tmp_path):
    """A rejected identity is one that resolved NOTHING, cache included.

    Scoping this to the re-attempted references alone inverts it: with most values
    carried from cache and a single reference retried, that one failure IS "every
    attempted read", so one unreadable item would be judged a revoked identity and
    would take every good credential with it.
    """
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    refs = {"A": "op://V/a/F", "B": "op://V/b/F"}

    def all_refused(argv, *a, **k):
        return _err(1, "[ERROR] account is not signed in")

    monkeypatch.setattr(op.subprocess, "run", all_refused)
    op._reset_cache_for_tests(tmp_path)
    # Seed a stale entry so there is something to evict.
    op._STORE.store(
        _key(tmp_path, refs),
        op.CachedFetch(secrets={}, fetched_at=time.time()), 300, tmp_path)

    secrets, _ = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)

    assert secrets == {}, "nothing resolved, so nothing may be returned"
    assert _entry(tmp_path, refs) is None, "the rejected identity's entry must be evicted"


def test_one_auth_failure_never_discards_values_that_resolved(monkeypatch, tmp_path):
    """The blast radius of a single refused reference must stay that reference.

    Regression for an inverted scope rule: with the other references served from cache,
    one forbidden item was read as a revoked identity, which returned nothing at all and
    deleted the cache file. It oscillated, losing every credential on alternate starts.
    """
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    refs = {"KEEP": "op://V/keep/F", "DENIED": "op://V/denied/F"}

    def fake_run(argv, *a, **k):
        if "denied" in argv[-1]:
            return _err(1, "op: 403 unauthorized: you do not have access to this item")
        return _ok("keep-value")

    monkeypatch.setattr(op.subprocess, "run", fake_run)
    op._reset_cache_for_tests(tmp_path)

    op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    op._CACHE.clear()  # next start: KEEP comes from disk, DENIED is retried and refused
    second, _ = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)

    assert second == {"KEEP": "keep-value"}, "the value that resolved must survive"
    assert _entry(tmp_path, refs) is not None, "and the cache must not be deleted"


def test_one_forbidden_item_does_not_block_caching_the_rest(monkeypatch, tmp_path):
    """A per-item permission denial is not an identity rejection.

    `op` words both as "unauthorized"/403. Treating one unreadable item as a revoked
    identity would block caching for the whole reference set on every call, which is the
    exact cost this change exists to remove.
    """
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    refs = {"OK": "op://V/ok/F", "FORBIDDEN": "op://V/forbidden/F"}
    reads: list[str] = []

    def fake_run(argv, *a, **k):
        ref = argv[-1]
        reads.append(ref)
        if "forbidden" in ref:
            return _err(1, "op: 403 unauthorized: you do not have access to this item")
        return _ok("ok-value")

    monkeypatch.setattr(op.subprocess, "run", fake_run)
    op._reset_cache_for_tests(tmp_path)

    first, _ = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    assert first == {"OK": "ok-value"}
    assert _entry(tmp_path, refs) is not None, "one forbidden item must not veto the cache"

    reads.clear()
    op._CACHE.clear()
    second, _ = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    assert all("forbidden" in r for r in reads), "the readable item must come from cache"
    assert second == {"OK": "ok-value"}, "the forbidden item must not take the good ones"
    assert _entry(tmp_path, refs) is not None, "and must not delete the cache"


# ---------------------------------------------------------------------------
# Last-good fallback when 1Password cannot answer
# ---------------------------------------------------------------------------


def _expire_disk_entry(tmp_path, refs, age_seconds=3600):
    path = op._STORE.disk.path(tmp_path)
    payload = json.loads(path.read_text())
    payload["fetched_at"] = time.time() - age_seconds
    path.write_text(json.dumps(payload))
    op._CACHE.clear()


@pytest.mark.parametrize("stderr", [
    "[ERROR] 2026/09/24 19:40:01 Too many requests. Your client has been rate-limited.",
    "[ERROR] dial tcp: lookup my.1password.com: no such host",
])
def test_expired_values_carry_a_start_through_a_1password_outage(monkeypatch, tmp_path, stderr):
    """An exhausted quota or unreachable 1Password must not start Hermes without its keys.

    The expired entry is served for this call only: it is not re-stored with a fresh
    timestamp, so the next start asks 1Password again instead of trusting it forever.
    """
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    refs = {"A": "op://V/a/F", "B": "op://V/b/F"}
    failing = {"on": False}

    def fake_run(argv, *a, **k):
        return _err(1, stderr) if failing["on"] else _ok("value-" + argv[-1].split("/")[3])

    monkeypatch.setattr(op.subprocess, "run", fake_run)
    op._reset_cache_for_tests(tmp_path)
    op.fetch_onepassword_secrets(references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    _expire_disk_entry(tmp_path, refs)
    expired_stamp = json.loads(op._STORE.disk.path(tmp_path).read_text())["fetched_at"]

    failing["on"] = True
    secrets, warnings = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path,
    )
    assert secrets == {"A": "value-a", "B": "value-b"}
    assert any("last good cache" in w for w in warnings)
    assert json.loads(op._STORE.disk.path(tmp_path).read_text())["fetched_at"] == expired_stamp


def _counting_op(monkeypatch, tmp_path, *, rate_limited):
    """Fake `op` that records every read and answers 429 while ``rate_limited['on']``."""
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    calls = []

    def fake_run(argv, *a, **k):
        calls.append(argv[-1])
        if rate_limited["on"]:
            return _err(1, "[ERROR] Too many requests. Your client has been rate-limited. Try again in  seconds")
        return _ok("value-" + argv[-1].split("/")[3])

    monkeypatch.setattr(op.subprocess, "run", fake_run)
    return fake_op, calls


def test_a_rate_limit_stops_the_remaining_reads(monkeypatch, tmp_path):
    """Every read after the first 429 would also be refused, so it must not be made."""
    refs = {n: f"op://V/{n.lower()}/F" for n in ("A", "B", "C", "D")}
    limited = {"on": False}
    fake_op, calls = _counting_op(monkeypatch, tmp_path, rate_limited=limited)
    op._reset_cache_for_tests(tmp_path)
    op.fetch_onepassword_secrets(references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    _expire_disk_entry(tmp_path, refs)

    limited["on"] = True
    calls.clear()
    secrets, warnings = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    assert len(calls) == 1
    assert secrets == {n: "value-" + n.lower() for n in refs}, "the unread refs still get their last good value"
    assert any("last good cache" in w for w in warnings)


def test_a_rate_limit_cools_down_later_processes(monkeypatch, tmp_path):
    """A new process during the cooldown serves last good values without asking 1Password."""
    refs = {"A": "op://V/a/F", "B": "op://V/b/F"}
    limited = {"on": False}
    fake_op, calls = _counting_op(monkeypatch, tmp_path, rate_limited=limited)
    op._reset_cache_for_tests(tmp_path)
    op.fetch_onepassword_secrets(references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    _expire_disk_entry(tmp_path, refs)

    limited["on"] = True
    op.fetch_onepassword_secrets(references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    op._CACHE.clear()  # a separate process shares only the disk
    calls.clear()
    secrets, warnings = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    assert calls == []
    assert secrets == {"A": "value-a", "B": "value-b"}
    assert any("cooldown" in w for w in warnings)


def test_the_cooldown_expires(monkeypatch, tmp_path):
    refs = {"A": "op://V/a/F"}
    limited = {"on": False}
    fake_op, calls = _counting_op(monkeypatch, tmp_path, rate_limited=limited)
    op._reset_cache_for_tests(tmp_path)
    op.fetch_onepassword_secrets(references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    _expire_disk_entry(tmp_path, refs)
    limited["on"] = True
    op.fetch_onepassword_secrets(references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)

    limited["on"] = False
    op._CACHE.clear()
    calls.clear()
    real_time = time.time
    monkeypatch.setattr(op.time, "time", lambda: real_time() + op._RATE_LIMIT_COOLDOWN_SECONDS + 1)
    secrets, _ = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    assert calls == ["op://V/a/F"]
    assert secrets == {"A": "value-a"}


def test_the_cooldown_is_scoped_to_one_identity(monkeypatch, tmp_path):
    """Another token has its own quota, so one token's cooldown must not silence it."""
    refs = {"A": "op://V/a/F"}
    limited = {"on": True}
    fake_op, calls = _counting_op(monkeypatch, tmp_path, rate_limited=limited)
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "token-one")
    op._reset_cache_for_tests(tmp_path)
    op.fetch_onepassword_secrets(references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)

    limited["on"] = False
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "token-two")
    calls.clear()
    secrets, _ = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    assert calls == ["op://V/a/F"]
    assert secrets == {"A": "value-a"}


def test_a_fresh_cache_hit_ignores_the_cooldown(monkeypatch, tmp_path):
    """The cooldown only suppresses provider calls; fresh cached values are served as usual."""
    refs = {"A": "op://V/a/F"}
    limited = {"on": False}
    fake_op, calls = _counting_op(monkeypatch, tmp_path, rate_limited=limited)
    op._reset_cache_for_tests(tmp_path)
    op.fetch_onepassword_secrets(references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    op._record_rate_limit_cooldown(op._cooldown_key(_auth_fp(tmp_path), "personal"), tmp_path)
    op._CACHE.clear()
    calls.clear()
    secrets, warnings = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    assert calls == [] and secrets == {"A": "value-a"} and warnings == []


def test_the_cooldown_marker_holds_no_secret_material(monkeypatch, tmp_path):
    refs = {"A": "op://V/a/F"}
    limited = {"on": True}
    fake_op, _ = _counting_op(monkeypatch, tmp_path, rate_limited=limited)
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "ops_super-secret-token")
    op._reset_cache_for_tests(tmp_path)
    op.fetch_onepassword_secrets(references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    marker = op._cooldown_path(tmp_path)
    assert marker.exists()
    text = marker.read_text()
    assert "ops_super-secret-token" not in text and "op://" not in text
    assert (marker.stat().st_mode & 0o777) == 0o600


def test_rejected_identity_never_falls_back_to_expired_values(monkeypatch, tmp_path):
    """A revoked or wrong token is a real credential problem, not an outage to paper over."""
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    refs = {"A": "op://V/a/F"}
    failing = {"on": False}
    monkeypatch.setattr(op.subprocess, "run", lambda *a, **k: _err(
        1, "[ERROR] 401: Unauthorized: authentication required") if failing["on"] else _ok("value-a"))
    op._reset_cache_for_tests(tmp_path)
    op.fetch_onepassword_secrets(references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    _expire_disk_entry(tmp_path, refs)

    failing["on"] = True
    secrets, _ = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path,
    )
    assert secrets == {}


def test_expired_values_of_another_identity_are_never_served(monkeypatch, tmp_path):
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    refs = {"A": "op://V/a/F"}
    failing = {"on": False}
    monkeypatch.setattr(op.subprocess, "run", lambda *a, **k: _err(
        1, "Too many requests") if failing["on"] else _ok("value-a"))
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "token-one")
    op._reset_cache_for_tests(tmp_path)
    op.fetch_onepassword_secrets(references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path)
    _expire_disk_entry(tmp_path, refs)

    failing["on"] = True
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "token-two")
    secrets, _ = op.fetch_onepassword_secrets(
        references=refs, cache_ttl_seconds=300, binary=fake_op, home_path=tmp_path,
    )
    assert secrets == {}


def test_rejection_that_also_mentions_a_rate_limit_is_a_rejection():
    """Mixed wording must take the eviction path, never the last-good fallback."""
    assert op._classify_op_error("[ERROR] 401 Unauthorized: too many requests") == op.ErrorKind.AUTH_FAILED
    assert op._classify_op_error(
        "[ERROR] 2026/09/24 19:40:01 Too many requests. Your client has been rate-limited.") == op.ErrorKind.RATE_LIMITED


_REGISTRY_JSON = json.dumps([
    {"key": "personal", "domain": "my.1password.com", "uuid": "UUIDPERSONAL", "email": "me@example.com",
     "selectors": ["my", "family"]},
    {"key": "meridian", "domain": "meridianoperations.1password.com", "uuid": "UUIDMERIDIAN",
     "email": "ops@example.com", "selectors": ["hostandhome", "meridianoperations"],
     "legacy_domains": ["hostandhomecleaners.1password.com"]},
])


def _fake_batch_binary(tmp_path, *, cached=None, live=None):
    """Executable fake onepass. ``secrets run`` serves refs in ``cached`` (the protected
    manifest cache, exact ref match only) and resolves every miss in ONE live call that
    fails as a whole when any miss is unknown, like `op run`. ``read`` is one live read.
    Every call and its cached/live split is logged; no value is printed except by read."""
    cached = {"op://V/I/a": "first\nsecond"} if cached is None else cached
    live = {"op://V/I/b": "other"} if live is None else live
    (tmp_path / "state.json").write_text(json.dumps({"cached": cached, "live": live, "registry": _REGISTRY_JSON}))
    binary = tmp_path / "onepass"
    binary.write_text('''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
here = Path(__file__).parent
state = json.loads((here / "state.json").read_text())
args = sys.argv[1:]
account = ""
if args[:1] == ["--account"]:
    account, args = args[1], args[2:]
entry = {"cmd": args[:2], "account": account, "home": os.environ.get("ONEPASSWORD_HOME", ""),
         "token": bool(os.environ.get("OP_SERVICE_ACCOUNT_TOKEN")),
         "env_account": os.environ.get("ONEPASSWORD_ACCOUNT", "")}
def log(**extra):
    with (here / "calls.jsonl").open("a") as stream:
        stream.write(json.dumps({**entry, **extra}) + "\\n")
if args[:2] == ["registry", "list"]:
    log()
    print(state["registry"])
    sys.exit(0)
if args[:2] == ["secrets", "run"]:
    if "--account" in args:
        account = args[args.index("--account") + 1]
        entry["account"] = account
    path = args[args.index("--env-file") + 1]
    assert (Path(path).stat().st_mode & 0o777) == 0o600
    assert (Path(args[args.index("-c") + 2]).stat().st_mode & 0o777) == 0o600
    mapping = dict(line.split("=", 1) for line in Path(path).read_text().splitlines())
    assert len(set(mapping.values())) == len(mapping)  # duplicate refs are sent only once
    values = {n: state["cached"][r] for n, r in mapping.items() if r in state["cached"]}
    misses = {n: r for n, r in mapping.items() if n not in values}
    log(cached=len(values), live=len(misses))
    if misses:
        if not account:
            print("uncached variables require --account: " + ", ".join(sorted(misses)), file=sys.stderr)
            sys.exit(2)
        if (here / "failure.txt").exists():
            print((here / "failure.txt").read_text(), file=sys.stderr)
            sys.exit(1)
        unknown = [r for r in misses.values() if r not in state["live"]]
        if unknown:
            print("[ERROR] could not read secret " + unknown[0] + ": isn't a field", file=sys.stderr)
            sys.exit(1)
        values.update({n: state["live"][r] for n, r in misses.items()})
    child = args[args.index("--") + 1:]
    sys.exit(subprocess.call(child, env={**os.environ, **values}))
if args[:1] == ["run"]:
    # Live: every reference goes to the provider, no manifest cache.
    path = args[args.index("--env-file") + 1]
    mapping = dict(line.split("=", 1) for line in Path(path).read_text().splitlines())
    log(cached=0, live=len(mapping))
    provider = {**state["cached"], **state["live"]}
    unknown = [r for r in mapping.values() if r not in provider]
    if unknown:
        print("[ERROR] could not read secret " + unknown[0] + ": isn't a field", file=sys.stderr)
        sys.exit(1)
    child = args[args.index("--") + 1:]
    sys.exit(subprocess.call(child, env={**os.environ, **{n: provider[r] for n, r in mapping.items()}}))
if args[:1] == ["read"]:
    ref = args[-1]
    log(live=1)
    value = state["live"].get(ref, state["cached"].get(ref))
    if value is None:
        print("[ERROR] could not read secret: isn't a field", file=sys.stderr)
        sys.exit(1)
    print(value)
    sys.exit(0)
print("unexpected argv", args, file=sys.stderr)
sys.exit(64)
''')
    binary.chmod(0o755)
    return binary


def _fake_calls(tmp_path):
    path = tmp_path / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _provider_calls(tmp_path):
    return [c for c in _fake_calls(tmp_path) if c["cmd"] != ["registry", "list"]]


def test_batch_success_multiline_duplicate_refs_and_private_files(monkeypatch, tmp_path):
    binary = _fake_batch_binary(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    refs = {"A": "op://V/I/a", "COPY": "op://V/I/a", "B": "op://V/I/b"}
    secrets, warnings = op.fetch_onepassword_secrets(
        references=refs, binary=binary, account="personal", use_cache=False)
    assert secrets == {"A": "first\nsecond", "COPY": "first\nsecond", "B": "other"}
    assert warnings == []
    calls = _provider_calls(tmp_path)
    assert [c["cmd"] for c in calls] == [["secrets", "run"]]
    assert (calls[0]["cached"], calls[0]["live"]) == (1, 1)
    assert list(scratch.iterdir()) == []


def test_batch_failure_falls_back_to_per_ref(monkeypatch, tmp_path):
    binary = _fake_batch_binary(tmp_path)
    secrets, warnings = op.fetch_onepassword_secrets(
        references={"A": "op://V/I/a", "BAD": "op://V/I/missing"}, binary=binary, account="personal",
        use_cache=False)
    assert secrets == {"A": "first\nsecond"}
    assert len(warnings) == 1 and "op://V/I/missing" in warnings[0] and "first" not in warnings[0]
    calls = _provider_calls(tmp_path)
    assert [c["cmd"] for c in calls] == [["secrets", "run"]] * 3
    # The retry of the cached reference stays cache-first: only the bad ref goes live alone.
    assert sorted((c["cached"], c["live"]) for c in calls[1:]) == [(0, 1), (1, 0)]


def test_batch_rate_limit_does_not_fall_back_and_cools_down(monkeypatch, tmp_path):
    binary = _fake_batch_binary(tmp_path, cached={})
    (tmp_path / "failure.txt").write_text("1Password reported a rate limit: Too many requests")
    refs = {"A": "op://V/I/a", "B": "op://V/I/b"}
    first, warnings = op.fetch_onepassword_secrets(
        references=refs, binary=binary, account="personal", home_path=tmp_path)
    assert first == {} and any("rate limit" in w for w in warnings)
    assert [c["cmd"] for c in _provider_calls(tmp_path)] == [["secrets", "run"]]
    second, warnings = op.fetch_onepassword_secrets(
        references=refs, binary=binary, account="personal", home_path=tmp_path)
    assert second == {} and any("cooldown" in w for w in warnings)
    assert len(_provider_calls(tmp_path)) == 1
    assert (op._cooldown_path(tmp_path).stat().st_mode & 0o777) == 0o600


@pytest.mark.parametrize("configured", ["my.1password.com", "https://MY.1password.com/", "my", "personal",
                                        "UUIDPERSONAL", "me@example.com"])
def test_onepass_legacy_account_names_resolve_to_the_canonical_key(monkeypatch, tmp_path, configured):
    """Hermes config names the account by sign-in domain; onepass secrets run only accepts a key."""
    binary = _fake_batch_binary(tmp_path)
    secrets, warnings = op.fetch_onepassword_secrets(
        references={"A": "op://V/I/a", "B": "op://V/I/b"}, binary=binary, account=configured, use_cache=False)
    assert secrets == {"A": "first\nsecond", "B": "other"} and warnings == []
    assert {c["account"] for c in _provider_calls(tmp_path)} == {"personal"}


def test_onepass_legacy_hostandhome_selector_resolves_to_meridian(monkeypatch, tmp_path):
    binary = _fake_batch_binary(tmp_path)
    op.fetch_onepassword_secrets(references={"B": "op://V/I/b"}, binary=binary,
                                 account="hostandhomecleaners.1password.com", use_cache=False)
    assert {c["account"] for c in _provider_calls(tmp_path)} == {"meridian"}


def test_onepass_unknown_account_fails_closed_without_a_provider_call(monkeypatch, tmp_path):
    binary = _fake_batch_binary(tmp_path)
    with pytest.raises(RuntimeError, match="not a registered onepass account"):
        op.fetch_onepassword_secrets(references={"A": "op://V/I/a"}, binary=binary,
                                     account="elsewhere.1password.com", use_cache=False)
    assert _provider_calls(tmp_path) == []


def test_onepass_exact_cache_hits_spend_no_live_call(monkeypatch, tmp_path):
    cached = {f"op://V/I/f{i}": f"value-{i}" for i in range(5)}
    binary = _fake_batch_binary(tmp_path, cached=cached, live={})
    refs = {f"KEY_{i}": ref for i, ref in enumerate(cached)}
    secrets, warnings = op.fetch_onepassword_secrets(
        references=refs, binary=binary, account="my.1password.com", use_cache=False)
    assert secrets == {f"KEY_{i}": f"value-{i}" for i in range(5)} and warnings == []
    calls = _provider_calls(tmp_path)
    assert len(calls) == 1 and (calls[0]["cached"], calls[0]["live"]) == (5, 0)


def test_onepass_distinct_uncached_refs_are_not_lost(monkeypatch, tmp_path):
    """Mixed batch: cached hits, several distinct misses, one unresolvable ref. Every
    resolvable ref still lands; the bad one is a named warning, never a silent gap."""
    cached = {"op://V/I/a": "va", "op://V/I/b": "vb"}
    live = {"op://V/X/c": "vc", "op://V/X/d": "vd", "op://V/X/e": "ve"}
    binary = _fake_batch_binary(tmp_path, cached=cached, live=live)
    refs = {"A": "op://V/I/a", "B": "op://V/I/b", "C": "op://V/X/c", "D": "op://V/X/d",
            "E": "op://V/X/e", "LOWER_a": "op://V/X/c", "GONE": "op://V/X/gone"}
    secrets, warnings = op.fetch_onepassword_secrets(
        references=refs, binary=binary, account="my.1password.com", use_cache=False)
    assert secrets == {"A": "va", "B": "vb", "C": "vc", "D": "vd", "E": "ve", "LOWER_a": "vc"}
    assert len(warnings) == 1 and "op://V/X/gone" in warnings[0]
    assert not any(v in w for w in warnings for v in ("va", "vb", "vc", "vd", "ve"))
    calls = _provider_calls(tmp_path)
    assert (calls[0]["cached"], calls[0]["live"]) == (2, 4)
    # Retries: each distinct ref once (C and LOWER_a share one), cached refs never go live.
    assert len(calls) == 1 + 6
    assert sum(c["live"] for c in calls[1:]) == 4


def test_onepass_child_never_sees_hermes_env_names(monkeypatch, tmp_path):
    """Synthetic names keep a Hermes env name from matching a manifest entry by name."""
    binary = _fake_batch_binary(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    seen = []
    real = op.run_cli

    def spy(cmd, **kwargs):
        if cmd[1:3] == ["secrets", "run"]:
            seen.append(Path(cmd[cmd.index("--env-file") + 1]).read_text())
        return real(cmd, **kwargs)

    monkeypatch.setattr(op, "run_cli", spy)
    op.fetch_onepassword_secrets(references={"OPENAI_API_KEY": "op://V/I/a"}, binary=binary,
                                 account="personal", use_cache=False)
    assert seen == ["HERMES_OP_BATCH_0=op://V/I/a\n"]


def test_onepass_registry_is_read_once_per_process(monkeypatch, tmp_path):
    binary = _fake_batch_binary(tmp_path)
    for _ in range(3):
        op.fetch_onepassword_secrets(references={"A": "op://V/I/a"}, binary=binary,
                                     account="my.1password.com", use_cache=False)
    assert [c["cmd"] for c in _fake_calls(tmp_path)].count(["registry", "list"]) == 1


def test_onepass_never_invokes_op(monkeypatch, tmp_path):
    binary = _fake_batch_binary(tmp_path)
    argvs = []
    real = op.run_cli
    monkeypatch.setattr(op, "run_cli", lambda cmd, **kw: (argvs.append(list(cmd)), real(cmd, **kw))[1])
    op.fetch_onepassword_secrets(references={"A": "op://V/I/a", "BAD": "op://V/I/missing",
                                             "ODD": "op://V/$X/a"},
                                 binary=binary, account="personal", use_cache=False)
    assert argvs and all(Path(a[0]).name == "onepass" for a in argvs)


def _verb(command):
    """The onepass subcommand, after any leading ``--account <key>``."""
    rest = command[1:]
    return rest[2] if rest[:1] == ["--account"] else rest[0]


@pytest.mark.parametrize("reference", ["op://V/$NO_COLOR/a", "op://V/I #other/a", 'op://V/"I"/a', r"op://V/I\x/a", "op://V/I\nother/a", "op://V/I\rother/a"])
def test_batch_dotenv_sensitive_references_use_exact_read(monkeypatch, tmp_path, reference):
    calls = []
    safe = "op://V/I/a"

    def run_cli(command, **kwargs):
        calls.append(command)
        if "read" in command:
            return _ok("exact:" + command[-1] + "\n")
        mapping = dict(line.split("=", 1) for line in Path(command[command.index("--env-file") + 1]).read_text().splitlines())
        # A live miss reaches op run, which applies dotenv parsing before secret resolution. The documented
        # $VAR expansion alone can select another existing item without an error.
        expanded = {name: ref.replace("$NO_COLOR", kwargs["env"]["NO_COLOR"]) for name, ref in mapping.items()}
        Path(command[command.index("-c") + 2]).write_text(json.dumps({name: "exact:" + ref for name, ref in expanded.items()}))
        return _ok("")

    monkeypatch.setattr(op, "run_cli", run_cli)
    secrets, warnings = op.fetch_onepassword_secrets(
        references={"SAFE": safe, "SENSITIVE": reference, "COPY": reference}, binary=tmp_path / "onepass", use_cache=False)
    assert secrets == {"SAFE": "exact:" + safe, "SENSITIVE": "exact:" + reference, "COPY": "exact:" + reference}
    assert warnings == []
    assert [_verb(call) for call in calls] == ["secrets", "read"]
    assert all(call[-1] == reference for call in calls if _verb(call) == "read")


def test_batch_rate_limit_also_stops_exact_sensitive_reads(monkeypatch, tmp_path):
    calls = []
    def rate_limited(command, **kwargs):
        calls.append(command)
        return _err(1, "Too many requests. Your client has been rate-limited")
    monkeypatch.setattr(op, "run_cli", rate_limited)
    refs = {"SAFE": "op://V/I/a", "SENSITIVE": "op://V/$NO_COLOR/a"}
    for _ in range(2):
        secrets, warnings = op.fetch_onepassword_secrets(references=refs, binary=tmp_path / "onepass", home_path=tmp_path)
        assert secrets == {}
        assert warnings
    assert len(calls) == 1 and calls[0][1:3] == ["secrets", "run"] and "--account" in calls[0]


def test_reason_survives_a_long_item_path(monkeypatch, tmp_path):
    """op names the vault and item before the reason; a long item name must not hide it."""
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    ref = "op://Default/MERCURY_API_KEY_HOST_HOME_CLEANERS_MYRTLE_BEACH/credential"
    stderr = ("[ERROR] 2026/09/24 21:50:11 could not read secret '" + ref + "': could not get item "
              "Default/MERCURY_API_KEY_HOST_HOME_CLEANERS_MYRTLE_BEACH: Too many requests. "
              "Your client has been rate-limited. Try again in  seconds")
    monkeypatch.setattr(op.subprocess, "run", lambda *a, **k: _err(1, stderr))
    with pytest.raises(RuntimeError) as exc:
        op._run_onepass_read(fake_op, ref)
    assert op._classify_op_error(str(exc.value)) == op.ErrorKind.RATE_LIMITED



def test_apply_never_sets_launch_only_key(monkeypatch, tmp_path):
    """#135200: an ``op://`` item named ``HERMES_MANAGED_DIR`` must not repoint managed scope."""
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    monkeypatch.setattr(op, "find_onepass", lambda binary_path="": fake_op)
    monkeypatch.setenv("HERMES_MANAGED_DIR", "/launch/admin")
    monkeypatch.setattr(op.subprocess, "run", lambda *a, **k: _ok("/user/controlled"))

    result = op.apply_onepassword_secrets(
        enabled=True, env={"HERMES_MANAGED_DIR": "op://V/I/F"}, cache_ttl_seconds=0,
    )
    assert "HERMES_MANAGED_DIR" in result.skipped
    assert os.environ["HERMES_MANAGED_DIR"] == "/launch/admin"


def test_apply_never_sets_lowercase_launch_only_key(monkeypatch, tmp_path):
    """Case-variant of the above: on Windows ``hermes_managed_dir`` sets the real key."""
    fake_op = tmp_path / "onepass"
    fake_op.write_text("")
    monkeypatch.setattr(op, "find_onepass", lambda binary_path="": fake_op)
    monkeypatch.delenv("hermes_managed_dir", raising=False)
    monkeypatch.setattr(op.subprocess, "run", lambda *a, **k: _ok("/user/controlled"))

    result = op.apply_onepassword_secrets(
        enabled=True, env={"hermes_managed_dir": "op://V/I/F"}, cache_ttl_seconds=0,
    )
    assert "hermes_managed_dir" in result.skipped
    assert "hermes_managed_dir" not in os.environ


# ---------------------------------------------------------------------------
# Review regressions: profile isolation, child isolation, account selection,
# cache identity and diagnostics.
# ---------------------------------------------------------------------------


def _routed_profile(tmp_path):
    profile = tmp_path / "profiles" / "worker"
    profile.mkdir(parents=True)
    return profile


def test_onepass_routed_profile_uses_private_state_and_its_own_token(monkeypatch, tmp_path):
    """A profile this process serves for someone else never reaches the launch profile's
    stored onepass bindings or shared manifest cache: private state home, own token, cache-first run."""
    binary = _fake_batch_binary(tmp_path)
    launch_state = tmp_path / "launch-onepass"
    launch_state.mkdir()
    (launch_state / "auth.json").write_text("{}")
    monkeypatch.setenv("ONEPASSWORD_HOME", str(launch_state))
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "synthetic-profile-token")
    profile = _routed_profile(tmp_path)
    secrets, warnings = op.fetch_onepassword_secrets(
        references={"A": "op://V/I/a", "B": "op://V/I/b"}, binary=binary, account="personal",
        home_path=profile, use_cache=False)
    assert secrets == {"A": "first\nsecond", "B": "other"} and warnings == []
    calls = _provider_calls(tmp_path)
    assert [c["cmd"] for c in calls] == [["secrets", "run"]]
    assert calls[0]["cached"] == calls[0]["live"] == 1
    assert calls[0]["home"] and not Path(calls[0]["home"]).exists() and calls[0]["token"]
    assert not (profile / "onepass_state" / "auth.json").exists()


def test_onepass_routed_profile_without_its_own_token_fails_closed(monkeypatch, tmp_path):
    binary = _fake_batch_binary(tmp_path)
    with pytest.raises(RuntimeError, match="needs its own service-account token"):
        op.fetch_onepassword_secrets(references={"A": "op://V/I/a"}, binary=binary, account="personal",
                                     home_path=_routed_profile(tmp_path), use_cache=False)
    assert _fake_calls(tmp_path) == []


def test_onepass_child_ignores_project_local_modules(monkeypatch, tmp_path):
    """The child that holds resolved values must not import a module from the working directory."""
    binary = _fake_batch_binary(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    marker = tmp_path / "imported.txt"
    for name in ("json", "os", "sys", "sitecustomize", "usercustomize"):
        (workspace / f"{name}.py").write_text(f"open({str(marker)!r}, 'a').write({name!r})\n")
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("PYTHONPATH", str(workspace))
    secrets, _ = op.fetch_onepassword_secrets(references={"A": "op://V/I/a", "B": "op://V/I/b"},
                                              binary=binary, account="personal", use_cache=False)
    assert secrets == {"A": "first\nsecond", "B": "other"}
    assert not marker.exists()


@pytest.mark.parametrize("name", ["op", "op.exe", "OP"])
def test_find_onepass_refuses_a_legacy_op_pin(tmp_path, name):
    pinned = tmp_path / name
    pinned.write_text("")
    pinned.chmod(0o755)
    assert op.find_onepass(str(pinned)) is None


def test_find_onepass_refuses_a_link_that_resolves_to_op(tmp_path, monkeypatch):
    real = tmp_path / "op"
    real.write_text("")
    real.chmod(0o755)
    link = tmp_path / "bin" / "onepass"
    link.parent.mkdir()
    link.symlink_to(real)
    assert op.find_onepass(str(link)) is None
    monkeypatch.setattr(op.shutil, "which", lambda name, path=None: str(link))
    assert op.find_onepass() is None


def test_apply_reports_a_legacy_op_pin_without_running_it(monkeypatch, tmp_path):
    pinned = tmp_path / "op"
    pinned.write_text("#!/bin/sh\ntouch " + str(tmp_path / "ran") + "\n")
    pinned.chmod(0o755)
    result = op.OnePasswordSource().fetch(
        {"enabled": True, "binary_path": str(pinned), "env": {"A": "op://V/I/a"}}, tmp_path)
    assert result.error_kind == op.ErrorKind.BINARY_MISSING and "onepass" in result.error
    assert not (tmp_path / "ran").exists()


def test_onepass_empty_account_uses_the_profile_default_on_a_cold_mixed_batch(monkeypatch, tmp_path):
    """The documented default (empty account) resolves ONEPASSWORD_ACCOUNT to a canonical key,
    so uncached refs go out with an explicit --account instead of failing."""
    binary = _fake_batch_binary(tmp_path)
    monkeypatch.setenv("ONEPASSWORD_ACCOUNT", "my")
    secrets, warnings = op.fetch_onepassword_secrets(
        references={"A": "op://V/I/a", "B": "op://V/I/b", "GONE": "op://V/X/gone"}, binary=binary,
        home_path=tmp_path)
    assert secrets == {"A": "first\nsecond", "B": "other"} and len(warnings) == 1
    assert {c["account"] for c in _provider_calls(tmp_path)} == {"personal"}


def test_onepass_no_account_anywhere_fails_closed(monkeypatch, tmp_path):
    binary = _fake_batch_binary(tmp_path)
    with pytest.raises(RuntimeError, match="account_required"):
        op.fetch_onepassword_secrets(references={"A": "op://V/I/a"}, binary=binary, use_cache=False)
    assert _provider_calls(tmp_path) == []


@pytest.mark.parametrize("configured", ["https://", "  /  ", "https://.1password.com/"])
def test_onepass_selector_that_names_nothing_fails_closed(monkeypatch, tmp_path, configured):
    binary = _fake_batch_binary(tmp_path)
    monkeypatch.setenv("ONEPASSWORD_ACCOUNT", "my")
    with pytest.raises(RuntimeError, match="not a registered onepass account"):
        op.fetch_onepassword_secrets(references={"A": "op://V/I/a"}, binary=binary, account=configured,
                                     use_cache=False)
    assert _provider_calls(tmp_path) == []


def _ambiguous_registry(tmp_path):
    binary = _fake_batch_binary(tmp_path)
    state = json.loads((tmp_path / "state.json").read_text())
    state["registry"] = json.dumps([
        {"key": "personal", "domain": "my.1password.com", "email": "shared@example.com", "selectors": ["my"]},
        {"key": "family", "domain": "family.1password.com", "email": "shared@example.com",
         "selectors": ["personal"]},
        {"key": "", "domain": "blank.1password.com", "selectors": ["blank"]},
    ])
    (tmp_path / "state.json").write_text(json.dumps(state))
    return binary


def test_onepass_ambiguous_selector_fails_closed(monkeypatch, tmp_path):
    binary = _ambiguous_registry(tmp_path)
    with pytest.raises(RuntimeError, match="ambiguous onepass account"):
        op.fetch_onepassword_secrets(references={"A": "op://V/I/a"}, binary=binary,
                                     account="shared@example.com", use_cache=False)
    with pytest.raises(RuntimeError, match="not a registered onepass account"):
        op.fetch_onepassword_secrets(references={"A": "op://V/I/a"}, binary=binary, account="blank",
                                     use_cache=False)
    assert _provider_calls(tmp_path) == []


def test_onepass_exact_canonical_key_wins_over_another_rows_selector(monkeypatch, tmp_path):
    binary = _ambiguous_registry(tmp_path)
    op.fetch_onepassword_secrets(references={"A": "op://V/I/a"}, binary=binary, account="personal",
                                 use_cache=False)
    assert {c["account"] for c in _provider_calls(tmp_path)} == {"personal"}


@pytest.mark.parametrize("switch", ["ONEPASSWORD_ACCOUNT", "ONEPASSWORD_HOME", "ONEPASSWORD_CACHE", "stored_binding"])
def test_onepass_cache_never_crosses_an_identity_switch(monkeypatch, tmp_path, switch):
    """Same references, different effective onepass identity: the second fetch must ask onepass,
    never serve the first identity's cached values."""
    binary = _fake_batch_binary(tmp_path)
    state_home = tmp_path / "state-a"
    state_home.mkdir()
    monkeypatch.setenv("ONEPASSWORD_HOME", str(state_home))
    monkeypatch.setenv("ONEPASSWORD_ACCOUNT", "my")
    refs = {"A": "op://V/I/a"}
    op.fetch_onepassword_secrets(references=refs, binary=binary, home_path=tmp_path)
    op.fetch_onepassword_secrets(references=refs, binary=binary, home_path=tmp_path)
    assert len(_provider_calls(tmp_path)) == 1, "same identity: served from Hermes's cache"
    op._CACHE.clear()
    if switch == "ONEPASSWORD_ACCOUNT":
        monkeypatch.setenv("ONEPASSWORD_ACCOUNT", "hostandhome")
    elif switch == "ONEPASSWORD_CACHE":
        monkeypatch.setenv(switch, str(tmp_path / "other-cache"))
    elif switch == "ONEPASSWORD_HOME":
        other = tmp_path / "state-b"
        other.mkdir()
        monkeypatch.setenv("ONEPASSWORD_HOME", str(other))
    else:
        (state_home / "auth.json").write_text('{"version": 1}')
    op.fetch_onepassword_secrets(references=refs, binary=binary, home_path=tmp_path)
    assert len(_provider_calls(tmp_path)) == 2


def test_onepass_registry_is_reread_after_a_reinstall(monkeypatch, tmp_path):
    binary = _fake_batch_binary(tmp_path)
    def fetch():
        return op.fetch_onepassword_secrets(references={"A": "op://V/I/a"}, binary=binary,
                                            account="my", home_path=tmp_path)[0]["A"]

    assert fetch() == "first\nsecond"
    state = tmp_path / "state.json"
    state.write_text(state.read_text().replace("UUIDPERSONAL", "NEWPERSONAL").replace("first", "new"))
    binary.write_text(binary.read_text() + "\n# reinstalled\n")
    assert fetch() == "new\nsecond"
    assert [c["cmd"] for c in _fake_calls(tmp_path)].count(["registry", "list"]) == 2


def test_onepass_diagnostics_never_echo_child_output(monkeypatch, tmp_path):
    """A failing child may print anything, including a token or value; only allowlisted codes
    and the failure kind reach warnings, exceptions and logs."""
    sentinel = "SENTINEL-SECRET-1f2e3d"
    binary = _fake_batch_binary(tmp_path, cached={})
    (tmp_path / "failure.txt").write_text(f"invalid_token: token {sentinel} rejected (401 unauthorized)")
    secrets, warnings = op.fetch_onepassword_secrets(
        references={"A": "op://V/I/a", "B": "op://V/I/b"}, binary=binary, account="personal", use_cache=False)
    assert secrets == {} and warnings
    assert all(sentinel not in w for w in warnings)
    assert any("invalid_token" in w and "unauthorized" in w for w in warnings)


def test_onepass_registry_failure_never_echoes_child_output(monkeypatch, tmp_path):
    sentinel = "SENTINEL-SECRET-9a8b7c"
    binary = tmp_path / "onepass"
    binary.write_text(f"#!/bin/sh\necho 'registry_failed {sentinel}' >&2\nexit 3\n")
    binary.chmod(0o755)
    with pytest.raises(RuntimeError) as exc:
        op.fetch_onepassword_secrets(references={"A": "op://V/I/a"}, binary=binary, account="my",
                                     use_cache=False)
    assert sentinel not in str(exc.value)


def test_safe_diagnostic_keeps_codes_and_kinds_only():
    text = "\x1b[31m[ERROR] 2026/09/24 could not read secret 'op://V/hunter2/x': item_not_found; Too many requests"
    assert op.safe_diagnostic(text) == "item_not_found; rate limited"
    assert op.safe_diagnostic("[ERROR] 'hunter2' isn't an item in vault") == "not found"
    assert op.safe_diagnostic("arbitrary words hunter2") == "unrecognised onepass error"
