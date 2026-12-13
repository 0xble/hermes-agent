"""1Password secret source, resolved through the ``onepass`` CLI.

Users map env-var names to ``op://vault/item/field`` references in
``secrets.onepassword.env``. Hermes never runs ``op`` itself: refs are resolved in
one ``onepass secrets run`` batch, which serves exact manifest references from
onepass's protected cache and sends only the misses to 1Password in one live
call. A failed batch falls back to one ``onepass secrets run`` per reference, so
a single bad reference neither hides the others nor turns every cached value
into a live read. ``secrets.onepassword.account`` may be any name the onepass
registry knows (key, sign-in domain, email, UUID, selector); it is mapped to the
canonical key before the call. Failures never block startup. Complete pulls are
also cached in-process and under ``<hermes_home>/op_cache.json`` (values only;
auth material is fingerprinted, never stored).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess  # tests monkeypatch ``op.subprocess.run``; production goes through run_cli
import sys
import threading
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from agent.secret_sources._cache import (
    CachedFetch, SecretCache, atomic_write_json, fingerprint as _fingerprint, resolve_cache_home,
)
from agent.secret_sources.base import (
    ErrorKind, FetchResult, SecretSource, classify_cli_error, coerce_float,
    build_minimal_provider_env, get_source_environment, is_valid_env_name, run_cli,
)
from hermes_constants import hermes_home_key, is_launch_only_env_key

logger = logging.getLogger(__name__)

_OP_RUN_TIMEOUT = 30
_REGISTRY_TIMEOUT = 10

# onepass (and `op` beneath it) reads OP_SERVICE_ACCOUNT_TOKEN; `service_account_token_env`
# lets the user source it from another name, and _onepass_child_env normalizes it back.
_DEFAULT_TOKEN_ENV = "OP_SERVICE_ACCOUNT_TOKEN"
_DEFAULT_MAX_STALE_SECONDS = 86400.0

# Minimal allowlisted child env (never the full post-dotenv os.environ, which
# holds every provider credential). OP_SESSION_* and the token are added
# dynamically in _onepass_child_env(). The ONEPASSWORD_* and XDG_STATE_HOME names
# locate onepass's own state (manifest, protected cache, metadata catalog).
_OP_ENV_ALLOWLIST = (
    "PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SystemRoot",
    "TMPDIR", "TMP", "TEMP", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "OP_CONFIG_DIR",
    "OP_ACCOUNT", "OP_CONNECT_HOST", "OP_CONNECT_TOKEN",
    # ONEPASSWORD_ACCOUNT is deliberately absent: Hermes always passes an explicit --account.
    "ONEPASSWORD_HOME", "ONEPASSWORD_CACHE", "ONEPASSWORD_OP_BIN",
    # Lets a user skip op's desktop-app integration probe (which can hang with
    # no timeout on a wedged desktop container) and go straight to token auth.
    "OP_LOAD_DESKTOP_APP_SETTINGS",
)

# L1 key folds in str(home_path) so a HERMES_HOME switch inside one long-lived
# process (the gateway) can't return another profile's secrets. The disk key
# omits home because the file already lives in that home.
_CacheKey = tuple[str, str, str, str]  # (auth_fp, account, home, refs_fp)
_DISK_CACHE_BASENAME = "op_cache.json"


def _disk_key_str(cache_key: _CacheKey) -> str:
    auth_fp, account, _home, refs_fp = cache_key
    return f"{auth_fp}|{account}|{refs_fp}"


_STORE: SecretCache[_CacheKey] = SecretCache(_DISK_CACHE_BASENAME, key_serializer=_disk_key_str)
_CACHE = _STORE.memory  # tests flush L1 directly

_MISSING_BINARY_HINT = (
    "Install onepass (github.com/0xble/onepass) on PATH, "
    "or set secrets.onepassword.binary_path to its absolute location."
)

# First matching rule wins.
_OP_ERROR_RULES = (
    (ErrorKind.TIMEOUT, ("timed out",)),
    (ErrorKind.BINARY_MISSING, ("not found on path", "not an executable", "failed to invoke")),
    (ErrorKind.NOT_CONFIGURED, ("not a registered onepass account", "not a declared account key",
                                "account_required", "uncached variables require --account",
                                "ambiguous onepass account", "needs its own service-account token")),
    (ErrorKind.AUTH_FAILED, ("unauthorized", "not signed in", "session expired",
                             "authentication", "401", "403", "decodesacredentials")),
    # After AUTH_FAILED: a message naming both is a rejection, which must evict rather than
    # fall back to the last good values (_STALE_OK_KINDS).
    (ErrorKind.RATE_LIMITED, ("too many requests", "rate-limited", "rate limited", "rate limit")),
    (ErrorKind.EMPTY_VALUE, ("empty value",)),
    (ErrorKind.NETWORK, ("network", "connection", "resolve host", "dns", "no such host", "dial tcp")),
)


def _classify_op_error(message: str) -> ErrorKind:
    return classify_cli_error(message, _OP_ERROR_RULES)


# Kinds that mean the credential itself was refused. Whether that refusal is about the
# IDENTITY or about one ITEM is decided by scope at the call site, not by the kind: `op`
# reports a revoked token and an item the token may not read with the same wording.
# Slow or unreachable backends are a different class and invalidate nothing entirely
# (see the ErrorKind docstring in ``base``).
_AUTH_ERROR_KINDS = frozenset({ErrorKind.AUTH_FAILED, ErrorKind.AUTH_EXPIRED})
# Failures that say nothing about the values already resolved: serving the last good value
# for them keeps startup working through an outage or an exhausted account quota.
_STALE_OK_KINDS = frozenset({ErrorKind.NETWORK, ErrorKind.TIMEOUT, ErrorKind.RATE_LIMITED})


def _validate_references(references: Optional[dict[str, str]]) -> tuple[dict[str, str], list[str]]:
    """``(valid_refs, warnings)``: keep valid env names bound to stripped ``op://`` strings."""
    valid: dict[str, str] = {}
    warnings: list[str] = []
    for name, ref in (references or {}).items():
        if not is_valid_env_name(name):
            warnings.append(f"Skipping {name!r}: not a valid env-var name")
        elif not isinstance(ref, str):
            warnings.append(f"Skipping {name!r}: reference is not a string")
        elif not ref.strip().startswith("op://"):
            warnings.append(f"Skipping {name!r}: {ref!r} is not an op:// secret reference")
        else:
            valid[name] = ref.strip()
    return valid, warnings


def _auth_fingerprint(token_env: str, *, onepass_identity: str = "") -> str:
    """SHA-256 prefix over everything that decides which identity answers: the token,
    ``OP_*`` auth variables and the onepass identity (binary, canonical account, state
    home and its stored bindings), so a new identity never sees old cached values."""
    source_env = get_source_environment()
    parts: list[str] = ["scheme=onepass-v1", f"onepass={onepass_identity}"]
    parts += [f"{label}={source_env.get(var, '')}" for label, var in (
        ("token", token_env), ("account", "OP_ACCOUNT"),
        ("connect_host", "OP_CONNECT_HOST"), ("connect_token", "OP_CONNECT_TOKEN"))]
    parts += [f"{key}={source_env[key]}" for key in sorted(source_env) if key.startswith("OP_SESSION_")]
    return _fingerprint("\n".join(parts))


def _refs_fingerprint(references: dict[str, str]) -> str:
    return _fingerprint("\n".join(f"{name}={references[name]}" for name in sorted(references)))


# A 429 from a service account means the identity's hourly budget or the account's shared
# daily budget is spent. Neither refills in seconds, and 1Password does not document whether
# refused requests are counted, so later processes hold off instead of re-probing on every start.
_RATE_LIMIT_COOLDOWN_SECONDS = 15 * 60
_COOLDOWN_BASENAME = "op_rate_limit.json"


def _cooldown_key(auth_fp: str, account: str) -> str:
    # Scoped to the identity (token fingerprint + account), not the reference set: the quota
    # belongs to the token, so a different env map under the same token is equally refused.
    return _fingerprint(f"{auth_fp}|{account}")


def _cooldown_path(home_path: Optional[Path] = None) -> Path:
    return resolve_cache_home(home_path) / "cache" / _COOLDOWN_BASENAME


def _read_cooldowns(home_path: Optional[Path]) -> dict[str, float]:
    try:
        payload = json.loads(_cooldown_path(home_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {k: float(v) for k, v in payload.items() if isinstance(k, str) and isinstance(v, (int, float))}


def _rate_limit_cooldown_active(key: str, home_path: Optional[Path]) -> bool:
    until = _read_cooldowns(home_path).get(key)
    return until is not None and time.time() < until


def _record_rate_limit_cooldown(key: str, home_path: Optional[Path]) -> None:
    now = time.time()
    # Keep other identities' live cooldowns; drop expired ones so the file stays small.
    cooldowns = {k: v for k, v in _read_cooldowns(home_path).items() if v > now}
    cooldowns[key] = now + _RATE_LIMIT_COOLDOWN_SECONDS
    try:
        atomic_write_json(_cooldown_path(home_path), cooldowns)
    except OSError:
        pass  # best-effort: without the marker the next start just probes once and stops


LEGACY_OP_PIN_ERROR = ("points at the 1Password CLI `op`; Hermes now runs only onepass — "
                       "set binary_path to the onepass executable or clear it")


def is_legacy_op_binary(path: str | Path) -> bool:
    """True when ``path`` is (or resolves to) the 1Password CLI ``op`` rather than onepass:
    a binary_path pinned before the migration must never be executed."""
    names = {Path(path).name, Path(os.path.realpath(path)).name}
    return any(name.lower().removesuffix(".exe") == "op" for name in names)


def find_onepass(binary_path: str = "", *, search_path: Optional[str] = None) -> Optional[Path]:
    """Resolve a usable ``onepass`` binary, or None. A pinned ``binary_path`` is used
    verbatim — pinned-but-missing returns None rather than falling back to PATH.
    ``search_path`` resolves against another process's PATH (a service definition).
    A path that is or resolves to ``op`` is refused (see :func:`is_legacy_op_binary`)."""
    found = binary_path or shutil.which("onepass", path=search_path)
    if not found or (binary_path and not os.access(binary_path, os.X_OK)) or is_legacy_op_binary(found):
        return None
    return Path(found)


def _scrub(text: str) -> str:
    """Full ECMA-48 ANSI strip (so a control sequence can't hide text after a redaction marker) + trim."""
    from tools.ansi_strip import strip_ansi

    return strip_ansi(text).replace("\x1b", "").strip()


# onepass error codes that may appear in a diagnostic. Anything else a child prints (provider
# text, a token, a resolved value) never leaves this module: see safe_diagnostic().
_ONEPASS_ERROR_CODES = frozenset({
    "account_mismatch", "account_required", "ambiguous_otp_field", "cache_corrupt", "cache_insecure",
    "cache_locked", "cache_needs_repair", "credential_unavailable", "env_file_failed", "env_file_invalid",
    "identity_mismatch", "invalid_account", "invalid_categories", "invalid_input", "invalid_limit",
    "invalid_token", "item_ambiguous", "item_metadata_failed", "item_metadata_mismatch", "item_not_found",
    "login_required", "manifest_invalid", "manifest_missing", "manifest_unreadable", "not_signed_in",
    "onepass_unavailable", "op_missing", "provider_rate_limited", "provider_unavailable", "read_failed",
    "reference_resolution_provider_error", "run_failed", "token_invalid", "unknown_account",
    "unknown_alias", "unknown_op_flag", "unsupported_output", "vault_ambiguous", "vault_not_found",
})
# Canonical phrase per kind; each re-classifies to the same kind through _OP_ERROR_RULES.
_KIND_PHRASES = {
    ErrorKind.TIMEOUT: "timed out", ErrorKind.BINARY_MISSING: "failed to invoke",
    ErrorKind.NOT_CONFIGURED: "account_required", ErrorKind.AUTH_FAILED: "unauthorized",
    ErrorKind.RATE_LIMITED: "rate limited", ErrorKind.EMPTY_VALUE: "empty value",
    ErrorKind.NETWORK: "network error",
}
_NOT_FOUND_MARKERS = ("not found", "isn't an item", "isn't a field", "isn't in vault", "no item",
                      "could not find", "does not exist")


def safe_diagnostic(stderr: str) -> str:
    """Describe a onepass failure without echoing its output: recognised onepass error codes,
    the failure kind's canonical phrase and a not-found marker. Child stderr can carry provider
    text, and a misbehaving child could print a token or value, so none of it is copied."""
    text = _scrub(stderr or "").lower()
    if "rate_limited" in text:
        text += " rate limited"
    parts = sorted(set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", text)) & _ONEPASS_ERROR_CODES)
    kind = _classify_op_error(text)
    if kind in _KIND_PHRASES:
        parts.append(_KIND_PHRASES[kind])
    if any(marker in text for marker in _NOT_FOUND_MARKERS):
        parts.append("not found")
    return "; ".join(dict.fromkeys(parts)) or "unrecognised onepass error"


@contextmanager
def onepass_environment(env: dict[str, str], *, isolated: bool):
    """A stored binding outranks the supplied token. Never reuse an auth directory,
    even between calls for the same profile. The secrets cache is separate."""
    if not isolated:
        yield env
        return
    clean = {k: v for k, v in env.items() if not k.startswith(("OP_", "ONEPASSWORD_"))
             or k in ("OP_SERVICE_ACCOUNT_TOKEN", "ONEPASSWORD_OP_BIN")}
    with tempfile.TemporaryDirectory(prefix="hermes-onepass-") as home:
        clean.update(ONEPASSWORD_HOME=home, OP_CONFIG_DIR=home, OP_LOAD_DESKTOP_APP_SETTINGS="false")
        yield clean


def _profile_store(home: Path, account: str, token: str) -> Path:
    # onepass secrets uses the platform config/state dirs, NOT ONEPASSWORD_HOME.
    # Pin both files, even if missing. An absent manifest is a cache miss, not
    # permission to use the machine user's manifest. Never follow a shared link.
    base = home.resolve() / "onepass-secrets"
    store = base / _fingerprint(json.dumps([account, token]))
    for path in (base, store, store / "manifest.yaml", store / "cache.v1.json"):
        if path.is_symlink():
            raise RuntimeError("linked onepass profile state is not allowed")
    return store


def _onepass_child_env(token_value: str) -> dict[str, str]:
    """Allowlisted env before any additional token-only isolation."""
    # Shared base keeps proxy / CA-bundle vars so onepass works behind a corporate proxy.
    source_env = get_source_environment()
    extra = {k: v for k, v in source_env.items() if k.startswith("OP_SESSION_")}
    if token_value:
        extra["OP_SERVICE_ACCOUNT_TOKEN"] = token_value
    return build_minimal_provider_env(source_env, allow_env=_OP_ENV_ALLOWLIST, extra_env=extra)


def onepass_identity(onepass: Path, account_key: str, onepass_home: Optional[str], *,
                     env=None, store: Optional[Path] = None) -> str:
    """What decides which identity onepass answers as, without reading any secret: the
    binary, the canonical account and the state home's stored-binding file (by stat)."""
    home = Path(onepass_home) if onepass_home else Path.home() / ".config" / "onepass"
    try:
        st = (home / "auth.json").stat()
        bindings = f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        bindings = "absent"
    env = get_source_environment() if env is None else env
    stamp = _binary_stamp(onepass)
    with _REGISTRY_LOCK:
        rows = _REGISTRY.get((str(onepass), stamp), ())
    account = [row for row in rows if row["key"] == account_key]
    locations = ([str(store)] if store is not None else
                 [env.get(k, "") for k in ("ONEPASSWORD_CACHE", "HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME",
                                            "APPDATA", "LOCALAPPDATA", "USERPROFILE")])
    return _fingerprint(json.dumps([str(onepass), stamp, account_key, account, locations,
                                    None if store else (str(home), bindings)], sort_keys=True))


def _batch_safe_reference(reference: str) -> bool:
    # A live miss goes through `op run`, which parses dotenv before resolving refs.
    # Keep parser-sensitive paths on `onepass read`'s exact argv contract instead of
    # inventing another quoting parser.
    return reference == reference.strip() and not any(c in reference for c in "\n\r$#\"'\\")


def _normalise_account(name: str) -> str:
    # Mirrors onepass's registry matching: case-insensitive, scheme and trailing slash ignored.
    raw = name.strip().lower()
    if "://" in raw:
        raw = raw.split("://", 1)[1].split("/", 1)[0]
    return raw.rstrip("/")


_REGISTRY: dict[tuple[str, str], list[dict]] = {}
_REGISTRY_LOCK = threading.Lock()


def _binary_stamp(onepass: Path) -> str:
    # The registry is compiled into the binary, so a reinstall must re-read it.
    try:
        st = os.stat(onepass)
        return f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return "missing"


def _registry_rows(onepass: Path) -> list[dict]:
    """``onepass registry list --json`` (local data, no provider call), once per installed binary."""
    key = (str(onepass), _binary_stamp(onepass))
    with _REGISTRY_LOCK:
        if key in _REGISTRY:
            return _REGISTRY[key]
    proc = run_cli([key[0], "registry", "list", "--json"], env=_onepass_child_env(""), timeout=_REGISTRY_TIMEOUT,
                   label="onepass", timeout_message=f"onepass registry list timed out after {_REGISTRY_TIMEOUT}s",
                   stdin=None)
    if proc.returncode != 0:
        raise RuntimeError(f"onepass registry list failed: {safe_diagnostic(proc.stderr or '')}")
    try:
        rows = json.loads(proc.stdout or "")
    except ValueError as exc:
        raise RuntimeError("onepass registry list returned invalid JSON") from exc
    if not isinstance(rows, list):
        raise RuntimeError("onepass registry list returned an unexpected shape")
    rows = [row for row in rows if isinstance(row, dict) and isinstance(row.get("key"), str) and row["key"].strip()]
    with _REGISTRY_LOCK:
        _REGISTRY[key] = rows
    return rows


def canonical_account(onepass: Path, account: str, *, default: str = "") -> str:
    """Map any registered account name (key, domain, legacy domain, email, UUID, selector)
    to its canonical onepass key. An omitted ``account`` uses ``default`` (the profile's
    ``ONEPASSWORD_ACCOUNT``). Everything fails closed before any provider call: no account
    at all, a name that normalises to nothing, an unknown name, or a name that matches
    more than one registry row (an exact canonical key always wins)."""
    selected = (account or "").strip() or (default or "").strip()
    if not selected:
        raise RuntimeError("no 1Password account selected (account_required): set "
                           "secrets.onepassword.account / vault.onepassword.account or ONEPASSWORD_ACCOUNT")
    want = _normalise_account(selected)
    if not want:
        raise RuntimeError(f"{selected!r} is not a registered onepass account (it names no account)")
    rows = _registry_rows(onepass)
    exact = [row for row in rows if _normalise_account(row["key"]) == want]
    if len(exact) == 1:
        return exact[0]["key"]
    matches = {row["key"] for row in rows if want in {
        _normalise_account(n) for n in (row.get("key"), row.get("domain"), row.get("uuid"), row.get("email"),
                                        *(row.get("selectors") or []), *(row.get("legacy_domains") or []))
        if isinstance(n, str)}}
    if len(matches) == 1:
        return matches.pop()
    keys = ", ".join(row["key"] for row in rows)
    if matches:
        raise RuntimeError(f"{selected!r} is an ambiguous onepass account name (matches {', '.join(sorted(matches))})")
    raise RuntimeError(f"{selected!r} is not a registered onepass account (registered keys: {keys})")


def _run_onepass_batch(onepass: Path, references: dict[str, str], *, account: str = "",
                       token_value: str = "", live: bool = False, state_home: Optional[Path] = None,
                       child_env: Optional[dict[str, str]] = None, allow_blank: bool = False) -> dict[str, str]:
    """Resolve unique refs in one onepass call, never putting values on stdout.

    By default ``onepass secrets run`` serves exact manifest references from its
    cache and resolves the rest in one live call. ``live=True`` uses ``onepass run``
    instead, which never consults any cache: vault fills and one-time codes must be
    current; ``allow_blank`` then hands whitespace-only values to the caller to judge.
    ``account`` is a canonical onepass key. Synthetic variable names keep a
    Hermes env name from ever selecting a manifest entry by name. The temporary
    directory is private; both files are 0600 and removed on every path. The child
    receives only synthetic env keys, not Hermes's other secrets.
    """
    if any(not _batch_safe_reference(ref) for ref in references.values()):
        raise RuntimeError("secret reference requires exact onepass read resolution")
    unique = list(dict.fromkeys(references.values()))
    names = [f"HERMES_OP_BATCH_{i}" for i in range(len(unique))]
    scratch = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="op_batch_", dir=scratch) as directory:
        env_file = Path(directory) / "refs.env"
        output = Path(directory) / "resolved.json"
        for path in (env_file, output):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                if path == env_file:
                    stream.write("".join(f"{name}={ref}\n" for name, ref in zip(names, unique)))
        # No stdout/stderr values: op run masks those streams, but a JSON file
        # preserves multiline and arbitrary printable secret content unchanged.
        child = (
            "import json, os, sys; "
            "names = sys.argv[2:]; "
            "values = {n: os.environ[n] for n in names}; "
            "f = open(sys.argv[1], 'w', encoding='utf-8'); "
            "json.dump(values, f); f.close()"
        )
        label = "onepass run" if live else "onepass secrets run"
        if live:
            cmd = [str(onepass), *(["--account", account] if account else []), "run"]
        else:
            cmd = [str(onepass), "secrets", "run", "--no-input", *(["--account", account] if account else [])]
        # -I -S: the child holds resolved secrets in its environment, so it must not import from
        # the working directory, user site-packages or PYTHON* variables before writing them.
        cmd += ["--env-file", str(env_file), "--", sys.executable, "-I", "-S", "-c", child, str(output), *names]
        env = child_env if child_env is not None else _onepass_child_env(token_value)
        if state_home is not None:
            cmd[3:3] = ["--config", str(state_home / "manifest.yaml"), "--cache", str(state_home / "cache.v1.json")]
        with onepass_environment(env, isolated=state_home is not None) as scoped:
            proc = run_cli(cmd, env=scoped, timeout=_OP_RUN_TIMEOUT, label="onepass",
                           timeout_message=f"{label} timed out after {_OP_RUN_TIMEOUT}s", stdin=None)
        if proc.returncode != 0:
            raise RuntimeError(f"{label} failed: {safe_diagnostic(proc.stderr or '')} (exit {proc.returncode})")
        try:
            payload = json.loads(output.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"{label} did not produce a valid result") from exc
        if not isinstance(payload, dict) or any(
            not isinstance(payload.get(name), str) or not (payload[name] if allow_blank else payload[name].strip())
            for name in names
        ):
            raise RuntimeError(f"{label} returned an empty or incomplete result")
        values = dict(zip(unique, (payload[name] for name in names)))
        return {name: values[ref] for name, ref in references.items()}


def _run_onepass_read(onepass: Path, reference: str, *, account: str = "", token_value: str = "",
                      state_home: Optional[Path] = None, child_env: Optional[dict[str, str]] = None) -> str:
    """Resolve one parser-sensitive ``op://`` reference live with ``onepass read``; raises
    ``RuntimeError`` on any failure, including an exit-0 empty value (applying it would
    clobber a good credential with ``""``)."""
    cmd: list[str] = [str(onepass)]
    if account:
        cmd += ["--account", account]
    cmd += ["read", "--", reference]  # `--` so a reference can never parse as a flag

    env = child_env if child_env is not None else _onepass_child_env(token_value)
    with onepass_environment(env, isolated=state_home is not None) as scoped:
        proc = run_cli(cmd, env=scoped, timeout=_OP_RUN_TIMEOUT, label="onepass",
                       timeout_message=f"onepass read timed out after {_OP_RUN_TIMEOUT}s for {reference!r}", stdin=None)

    if proc.returncode != 0:
        raise RuntimeError(_reference_failure("onepass read", reference, proc))

    # Strip only the trailing newline so intentional edge spaces survive.
    value = (proc.stdout or "").rstrip("\r\n")
    if not value.strip():
        raise RuntimeError(f"onepass read returned an empty value for {reference!r}")
    return value


def _reference_failure(label: str, reference: str, proc: subprocess.CompletedProcess) -> str:
    # The reason is classified from the whole stderr (a long item path cannot push it out of
    # view), but only allowlisted codes and phrases are reported.
    if (proc.stderr or "").strip():
        return f"{label} failed for {reference!r}: {safe_diagnostic(proc.stderr)}"
    return f"{label} exited {proc.returncode} for {reference!r}"


def read_live(onepass: Path, references: dict[str, str], *, account: str,
              child_env: dict[str, str], allow_blank: bool = False) -> dict[str, str]:
    """Current values for ``references`` (name -> ``op://`` ref), never from a cache.

    Dotenv-safe refs share one ``onepass run``; parser-sensitive refs each take an
    exact ``onepass read``. Any failure raises, so a caller never sees a partial set."""
    safe = {name: ref for name, ref in references.items() if _batch_safe_reference(ref)}
    out = _run_onepass_batch(onepass, safe, account=account, live=True, child_env=child_env,
                             allow_blank=allow_blank) if safe else {}
    for name, ref in references.items():
        if name not in safe:
            out[name] = _run_onepass_read(onepass, ref, account=account, child_env=child_env)
    return out


def _resolve_one(onepass: Path, reference: str, *, account: str, token_value: str,
                 state_home: Optional[Path] = None) -> str:
    """Cache-first even on a single retry, except for parser-sensitive references."""
    if not _batch_safe_reference(reference):
        return _run_onepass_read(onepass, reference, account=account, token_value=token_value,
                                 state_home=state_home)
    label = "onepass secrets run"
    try:
        return _run_onepass_batch(onepass, {"V": reference}, account=account, token_value=token_value,
                                  state_home=state_home)["V"]
    except RuntimeError as exc:
        reason = str(exc).removeprefix(f"{label} failed: ")
        raise RuntimeError(f"{label} failed for {reference!r}: {reason}") from exc


def _is_routed_home(home_path: Optional[Path]) -> bool:
    """True when resolving for a profile other than the one this process serves as its own."""
    from agent.secret_scope import is_routed_worker
    from hermes_constants import get_hermes_home, get_routing_process_hermes_home, profile_name_for_home
    owner = home_path or get_hermes_home()
    return (is_routed_worker() or profile_name_for_home(owner) not in (None, "default")
            or hermes_home_key(owner) != hermes_home_key(get_routing_process_hermes_home()))


def _resolution_identity(*, binary: Optional[Path], binary_path: str, account: str, token_env: str,
                         home_path: Optional[Path]) -> tuple[Path, str, Optional[Path], str, str]:
    """Who answers a fetch: ``(onepass, token, private state home or None, account key, identity)``.
    Raises before any provider call when nothing can answer safely."""
    source_env = get_source_environment()
    token_value = source_env.get(token_env, "").strip()
    onepass = binary or find_onepass(binary_path)
    if onepass is None:
        raise RuntimeError("onepass not found on PATH.  " + _MISSING_BINARY_HINT)
    from hermes_constants import get_hermes_home
    routed = _is_routed_home(home_path)
    if routed and not token_value:
        raise RuntimeError(f"this profile needs its own service-account token in {token_env}: "
                           "stored onepass bindings are not shared across profiles")
    # Fails closed: a name the registry does not know must not silently fall back to
    # onepass's default account, which could resolve the same reference elsewhere.
    account_key = canonical_account(onepass, account, default=source_env.get("ONEPASSWORD_ACCOUNT", ""))
    state_home = _profile_store(home_path or get_hermes_home(), account_key, token_value) if routed else None
    identity = onepass_identity(onepass, account_key, source_env.get("ONEPASSWORD_HOME", ""), store=state_home)
    return onepass, token_value, state_home, account_key, identity


def fetch_onepassword_secrets(
    *, references: dict[str, str], account: str = "", token_env: str = _DEFAULT_TOKEN_ENV,
    binary: Optional[Path] = None, binary_path: str = "", use_cache: bool = True,
    cache_ttl_seconds: float = 300, home_path: Optional[Path] = None,
    cache_max_stale_seconds: float = _DEFAULT_MAX_STALE_SECONDS,
) -> tuple[dict[str, str], list[str]]:
    """Resolve ``references`` (name → ``op://…``) to ``(secrets, warnings)``.

    Raises ``RuntimeError`` only when no ``onepass`` binary is available, the account is
    not registered (or not selected), or a routed profile has no token of its own;
    per-ref failures become warnings. Only *resolved* values are cached: a reference that
    failed is simply absent from the entry, so it is retried on the next call
    rather than frozen in for the whole TTL window. A partial entry is still
    reused for the references it does cover, so one flaky reference cannot force
    a full cold pull of every reference on each startup.
    """
    valid, warnings = _validate_references(references)
    if not valid:
        return {}, warnings

    onepass, token_value, state_home, account_key, identity = _resolution_identity(
        binary=binary, binary_path=binary_path, account=account, token_env=token_env, home_path=home_path)
    cache_key: _CacheKey = (_auth_fingerprint(token_env, onepass_identity=identity), account_key,
                            str(home_path) if home_path is not None else "", _refs_fingerprint(valid))

    # Values carried over from a fresh-but-incomplete cache entry, and the fetch time
    # they were recorded under (reused so carried-over values never get a fresh lease).
    prefetched: dict[str, str] = {}
    prefetched_at: Optional[float] = None
    if use_cache:
        cached = _STORE.lookup(cache_key, cache_ttl_seconds, home_path)
        if cached is not None:
            if all(name in cached.secrets for name in valid):
                return dict(cached.secrets), warnings
            prefetched = {n: v for n, v in cached.secrets.items() if n in valid}
            prefetched_at = cached.fetched_at

    secrets: dict[str, str] = dict(prefetched)
    failure_kinds: list[ErrorKind] = []
    cooldown_key = _cooldown_key(cache_key[0], cache_key[1])
    if use_cache and _rate_limit_cooldown_active(cooldown_key, home_path):
        # Another process was refused within the cooldown: every read now would be refused
        # too, and may still count against the quota. Go straight to the last-good path.
        failure_kinds.append(ErrorKind.RATE_LIMITED)
        warnings.append("1Password rate-limit cooldown active; skipping live reads")
    else:
        pending = {name: valid[name] for name in sorted(valid) if name not in secrets}
        if pending:
            batch = {name: ref for name, ref in pending.items() if _batch_safe_reference(ref)}
            try:
                if batch:
                    secrets.update(_run_onepass_batch(onepass, batch, account=account_key,
                                                      token_value=token_value,
                                                      state_home=state_home))
            except (RuntimeError, OSError) as exc:
                kind = _classify_op_error(str(exc))
                if kind is ErrorKind.RATE_LIMITED:
                    # A 429 is identity-wide. Do not spend another request on fallback.
                    warnings.append(str(exc))
                    failure_kinds.append(kind)
                    if use_cache:
                        _record_rate_limit_cooldown(cooldown_key, home_path)
            if ErrorKind.RATE_LIMITED not in failure_kinds:
                # Isolate failed batches and parser-sensitive refs one reference at a
                # time. Each retry stays cache-first, so only genuine misses go live.
                resolved_refs: dict[str, str] = {}
                for name, ref in pending.items():
                    if name in secrets:
                        continue
                    try:
                        if ref not in resolved_refs:
                            resolved_refs[ref] = _resolve_one(onepass, ref, account=account_key,
                                                              token_value=token_value, state_home=state_home)
                        secrets[name] = resolved_refs[ref]
                    except RuntimeError as read_exc:
                        warnings.append(str(read_exc))
                        read_kind = _classify_op_error(str(read_exc))
                        failure_kinds.append(read_kind)
                        if read_kind is ErrorKind.RATE_LIMITED:
                            if use_cache:
                                _record_rate_limit_cooldown(cooldown_key, home_path)
                            break

    # An IDENTITY rejection fails every read it is asked to make; a single item the
    # identity may not read is a permission on that item, and `op` reports both as
    # "unauthorized"/403. Distinguish them by scope, because the two demand opposite
    # handling: an identity we no longer trust must invalidate everything it ever
    # resolved, while one forbidden item must not stop the other 91 being cached.
    # Requires that NOTHING resolved: no value carried over from cache, no successful read.
    # Scoping this to the re-attempted refs alone inverted it — with 91 refs cached and one
    # forbidden item, the single retry was "every attempted read", so one unreadable item
    # was judged a revoked identity and took all 91 good credentials with it.
    identity_rejected = (
        bool(failure_kinds)
        and all(k in _AUTH_ERROR_KINDS for k in failure_kinds)
        and not secrets
    )

    if identity_rejected:
        # The rejection was observed in THIS call, so continuing to hand back values the
        # rejected identity resolved would be knowingly serving them. Drop the carried-over
        # values and evict the entry rather than letting it age out on its own TTL.
        for name in prefetched:
            secrets.pop(name, None)
        if use_cache:
            # Evict THIS identity's entry only. `_STORE.clear()` would also drop every
            # other home's L1 entry, which a multiplexing gateway holds alongside ours.
            _STORE.memory.pop(cache_key, None)
            _STORE.disk.clear(home_path)
        return secrets, warnings

    stale_used: list[str] = []
    if use_cache and cache_ttl_seconds > 0 and failure_kinds and all(k in _STALE_OK_KINDS for k in failure_kinds):
        # Every failure was transient, so the last good value for a ref is still the
        # best answer. Served for this process only: the stale entry is never re-stored
        # under a fresh timestamp, so the next start retries the backend.
        max_age = coerce_float(cache_max_stale_seconds, _DEFAULT_MAX_STALE_SECONDS)
        if not math.isfinite(max_age):
            max_age = _DEFAULT_MAX_STALE_SECONDS
        stale = _STORE.disk.read(cache_key, max(0.0, max_age), home_path)
        if stale is not None:
            stale_used = [n for n in valid if n not in secrets and n in stale.secrets]
            for name in stale_used:
                secrets[name] = stale.secrets[name]
            if stale_used:
                age = int(max(0.0, time.time() - stale.fetched_at))
                warnings.append(f"1Password unavailable ({failure_kinds[0].value}); served {len(stale_used)} "
                                f"value(s) from the last good cache ({age}s old)")

    if use_cache and secrets and not stale_used:
        # Age the entry from the oldest value it carries, so reusing a partial entry
        # cannot extend a carried-over value past the configured TTL.
        fetched_at = prefetched_at if prefetched and prefetched_at is not None else time.time()
        _STORE.store(cache_key, CachedFetch(secrets=dict(secrets), fetched_at=fetched_at),
                     cache_ttl_seconds, home_path)

    return secrets, warnings


def _missing_binary_error(binary_path: str) -> str:
    if binary_path and is_legacy_op_binary(binary_path):
        return f"secrets.onepassword.binary_path ({binary_path!r}) {LEGACY_OP_PIN_ERROR}."
    if binary_path:
        return f"secrets.onepassword.binary_path ({binary_path!r}) is not an executable onepass binary."
    return "secrets.onepassword.enabled is true but onepass was not found on PATH.  " + _MISSING_BINARY_HINT


def apply_onepassword_secrets(
    *, enabled: bool, env: Optional[dict[str, str]] = None, account: str = "",
    service_account_token_env: str = _DEFAULT_TOKEN_ENV, binary_path: str = "",
    override_existing: bool = True, cache_ttl_seconds: float = 300, home_path: Optional[Path] = None,
) -> FetchResult:
    """Resolve configured ``op://`` references and set them on ``os.environ``
    (``hermes secrets onepassword sync --apply``). Never raises. Refs already
    satisfied by the env (when ``override_existing`` is false) and the token var
    are skipped *before* fetching, so onepass never runs for a discarded value."""
    result = FetchResult()
    if not enabled:
        return result

    valid, warnings = _validate_references(env)
    result.warnings.extend(warnings)

    def _guarded(name: str) -> bool:
        """True when ``name`` must not be applied (token var, launch-only key, or env already set)."""
        return (name == service_account_token_env or is_launch_only_env_key(name)
                or (not override_existing and bool(os.environ.get(name))))

    result.skipped.extend(n for n in valid if _guarded(n))
    refs_to_fetch = {n: ref for n, ref in valid.items() if not _guarded(n)}
    if not refs_to_fetch:
        return result

    binary = find_onepass(binary_path)
    result.binary_path = binary
    if binary is None:
        result.error = _missing_binary_error(binary_path)
        return result

    try:
        secrets, fetch_warnings = fetch_onepassword_secrets(
            references=refs_to_fetch, account=account, token_env=service_account_token_env,
            binary=binary, cache_ttl_seconds=cache_ttl_seconds, home_path=home_path)
    except RuntimeError as exc:
        result.error = str(exc)
        return result

    result.secrets = secrets
    result.warnings.extend(fetch_warnings)
    for name, value in secrets.items():
        if _guarded(name):  # defensive re-check: keys should already be ⊆ refs_to_fetch
            if name not in result.skipped:
                result.skipped.append(name)
            continue
        os.environ[name] = value
        result.applied.append(name)
    return result


class OnePasswordSource(SecretSource):
    """1Password as a registered **mapped** source (explicit per-var bindings, so
    its claims outrank bulk sources on contested vars)."""

    name = "onepassword"
    label = "1Password"
    shape = "mapped"
    scheme = "op"
    token_env_key = "service_account_token_env"
    default_token_env = _DEFAULT_TOKEN_ENV
    # override_existing defaults True: an explicit VAR→op:// binding is the
    # strongest user intent; a stale .env line must not silently defeat it.
    override_existing_default = True
    _AUTH_HINT = ("Run `hermes secrets onepassword token` to paste a fresh service-account token "
                  "({token_env}), or check `onepass auth check`.")
    remediation_hints = {ErrorKind.AUTH_FAILED: _AUTH_HINT, ErrorKind.AUTH_EXPIRED: _AUTH_HINT,
                         ErrorKind.BINARY_MISSING: _MISSING_BINARY_HINT}

    def config_schema(self) -> dict:
        return {
            "enabled": {"description": "Master switch", "default": False},
            "env": {"description": "Map of ENV_VAR -> op://vault/item/field reference", "default": {}},
            "account": {"description": "onepass account: canonical key or any registered name "
                                   "(sign-in domain, email, UUID, selector); empty = ONEPASSWORD_ACCOUNT",
                        "default": ""},
            "service_account_token_env": {"description": "Env var holding the service-account token "
                                                         "(unset = desktop/interactive session)",
                                          "default": _DEFAULT_TOKEN_ENV},
            "binary_path": {"description": "Pin the onepass binary (empty = resolve via PATH)", "default": ""},
            "cache_ttl_seconds": {"description": "Disk+memory cache TTL; 0 disables", "default": 300},
            "cache_max_stale_seconds": {"description": "Maximum total age of last-good values during transient outages; 0 disables fallback", "default": 86400},
            "override_existing": {"description": "Resolved values overwrite .env/shell values", "default": True},
        }

    def fetch(self, cfg: dict, home_path: Path) -> FetchResult:
        cfg = cfg if isinstance(cfg, dict) else {}
        result = FetchResult()

        env_map = cfg.get("env")
        valid, warnings = _validate_references(env_map if isinstance(env_map, dict) else None)
        result.warnings.extend(warnings)
        if not valid:
            if not warnings:
                result.fail("secrets.onepassword.enabled is true but the env: map is "
                            "empty.  Add ENV_VAR: op://vault/item/field entries.", ErrorKind.NOT_CONFIGURED)
            return result

        binary_path = str(cfg.get("binary_path") or "")
        binary = find_onepass(binary_path)
        result.binary_path = binary
        if binary is None:
            return result.fail(_missing_binary_error(binary_path), ErrorKind.BINARY_MISSING)

        try:
            secrets, fetch_warnings = fetch_onepassword_secrets(
                references=valid, account=str(cfg.get("account") or ""), token_env=self.token_env(cfg),
                binary=binary, cache_ttl_seconds=coerce_float(cfg.get("cache_ttl_seconds", 300), 300.0),
                cache_max_stale_seconds=cfg.get("cache_max_stale_seconds", _DEFAULT_MAX_STALE_SECONDS),
                home_path=home_path)
        except RuntimeError as exc:
            return result.fail(str(exc), _classify_op_error(str(exc)))

        result.secrets = secrets
        result.warnings.extend(fetch_warnings)
        # Per-reference failures are warnings, not a source error, so the resolved values
        # still apply. Surface the worst kind among them: without this a reference that
        # timed out is indistinguishable from one the user never configured.
        missing = [n for n in valid if n not in secrets]
        if missing:
            # EVERY kind, not the worst one. Collapsing to a single kind loses the answer
            # the orchestrator actually needs: a run that times out on the bot token and
            # returns an empty value elsewhere must still count as retryable.
            result.degraded_kinds = frozenset(_classify_op_error(m) for m in fetch_warnings)
        return result


def clear_caches(home_path: Optional[Path] = None) -> None:
    """Drop in-process AND disk caches (after a token rotation, so the next
    startup resolves fresh instead of serving values cached under the old token)."""
    _STORE.clear(home_path)
    with _REGISTRY_LOCK:
        _REGISTRY.clear()
    try:
        _cooldown_path(home_path).unlink()
    except OSError:
        pass


_reset_cache_for_tests = clear_caches
