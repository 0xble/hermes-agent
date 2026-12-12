"""A model pin the provider cannot resolve is refused when it is set, and the sweep finds the ones that went stale
afterwards, so neither waits for a worker to exit ``terminal_provider``."""

from __future__ import annotations

import argparse
import http.server
import json
import socket
import sys
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.model_switch import ModelSwitchResult


class _Listing(http.server.BaseHTTPRequestHandler):
    ids = ("m-good", "m-other")

    def do_GET(self):
        body = json.dumps({"data": [{"id": i} for i in self.ids]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def listing_port():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Listing)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture
def profile_port():
    """A second endpoint, serving only what the ``other`` profile's provider lists."""
    handler = type("_ProfileListing", (_Listing,), {"ids": ("p-only",)})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _write_config(home: Path, port: int, extra: str = "") -> None:
    text = ("model:\n  default: m-good\n  provider: fake\n"
            f"providers:\n  fake:\n    base_url: http://127.0.0.1:{port}/v1\n    api_mode: chat_completions\n{extra}")
    (home / "config.yaml").write_text(text)
    assignee_home = home / "profiles" / "a"  # the assignee most cards here use is a live profile
    if assignee_home.is_dir():
        (assignee_home / "config.yaml").write_text(text)


@pytest.fixture
def board(tmp_path, monkeypatch, listing_port):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (home / "profiles" / "a").mkdir(parents=True)
    _write_config(home, listing_port)
    kb.init_db()
    return home


@pytest.fixture
def conn(board):
    with kbc.connect_closing() as c:
        yield c


def _kanban(argv: list[str]) -> int:
    parser = kc.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    return kc.kanban_command(parser.parse_args(argv))


def _events(conn, tid: str, kind: str) -> list[dict]:
    rows = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id", (tid, kind))
    return [json.loads(r["payload"] or "{}") for r in rows]


def _force_pin(conn, tid: str, model: str, provider: str | None = None) -> None:
    """A pin written before the provider dropped the model: the set-time check never saw it."""
    conn.execute("UPDATE tasks SET model_override = ?, provider_override = ? WHERE id = ?", (model, provider, tid))
    conn.commit()


# ── set time ────────────────────────────────────────────────────────────────────────────────────

def test_unresolvable_pin_is_refused_naming_the_provider_and_what_it_serves(conn):
    tid = kb.create_task(conn, title="pin", assignee="a")
    with pytest.raises(ValueError) as refused:
        kb.set_model_override(conn, tid, "gpt-5.3-codex", provider="fake", reason="faster")
    message = str(refused.value)
    assert "fake" in message and "gpt-5.3-codex" in message
    assert "m-good" in message and "m-other" in message
    assert kb.get_task(conn, tid).model_override is None
    assert _events(conn, tid, "model_override_set") == []


def test_listed_pin_is_accepted_without_a_warning(conn):
    tid = kb.create_task(conn, title="pin", assignee="a")
    assert kb.set_model_override(conn, tid, "m-other", provider="fake", reason="why")
    assert kb.get_task(conn, tid).model_override == "m-other"
    assert "warning" not in _events(conn, tid, "model_override_set")[-1]


def test_unprovided_provider_checks_against_the_profile_default(conn):
    tid = kb.create_task(conn, title="pin", assignee="a")
    with pytest.raises(ValueError, match="fake"):
        kb.set_model_override(conn, tid, "ghost-model", reason="why")


def test_create_with_unresolvable_pin_is_refused_and_writes_no_card(conn):
    with pytest.raises(ValueError, match="fake"):
        kb.create_task(conn, title="pinned", assignee="a", model_override="ghost-model", provider_override="fake")
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_unreachable_listing_accepts_with_a_recorded_warning(board, conn):
    _write_config(board, _closed_port())
    tid = kb.create_task(conn, title="pin", assignee="a")
    assert kb.set_model_override(conn, tid, "m-whatever", provider="fake", reason="why")
    assert kb.get_task(conn, tid).model_override == "m-whatever"
    assert _events(conn, tid, "model_override_set")[-1]["warning"]


def test_resolution_is_bounded_and_falls_back_to_a_warning(conn, monkeypatch):
    import time
    from hermes_cli import model_switch

    hang = threading.Event()
    monkeypatch.setattr(model_switch, "switch_model", lambda *a, **k: hang.wait(30))
    from hermes_cli import kanban_pin_check
    monkeypatch.setattr(kanban_pin_check, "PIN_CHECK_TIMEOUT_SECONDS", 0.2)
    tid = kb.create_task(conn, title="pin", assignee="a")
    started = time.monotonic()
    assert kb.set_model_override(conn, tid, "m-good", provider="fake", reason="why")
    hang.set()
    assert time.monotonic() - started < 3
    assert "timed out" in _events(conn, tid, "model_override_set")[-1]["warning"]


def test_cli_set_model_refuses_with_the_provider_in_the_error(conn, capsys):
    tid = kb.create_task(conn, title="pin", assignee="a")
    rc = _kanban(["set-model", tid, "ghost-model", "--provider", "fake", "--reason", "why"])
    assert rc == 2
    assert "fake" in capsys.readouterr().err
    assert kb.get_task(conn, tid).model_override is None


def test_codex_pin_the_catalog_never_listed_is_refused_without_a_login(conn, tmp_path, monkeypatch):
    """The 2026-12-07 incident: ``gpt-5.3-codex`` on ``codex`` while Codex runs ``gpt-6.2-astra``."""
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-6.2-astra"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    tid = kb.create_task(conn, title="pin", assignee="a")
    with pytest.raises(ValueError, match="gpt-5.3-codex") as refused:
        kb.set_model_override(conn, tid, "gpt-5.3-codex", provider="codex", reason="why")
    assert "provider codex" in str(refused.value) and "gpt-6.2-astra" in str(refused.value)


def test_clearing_a_pin_never_calls_the_provider(conn, monkeypatch):
    tid = kb.create_task(conn, title="pin", assignee="a", model_override="m-good", provider_override="fake")
    from hermes_cli import model_switch

    def boom(*args, **kwargs):
        raise AssertionError("clearing must not resolve anything")

    monkeypatch.setattr(model_switch, "switch_model", boom)
    assert kb.set_model_override(conn, tid, None)
    assert kb.get_task(conn, tid).model_override is None


# ── sweep ───────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def notices(board, tmp_path):
    """A notify command that records each call's argv and stdin."""
    log = tmp_path / "notices.jsonl"
    script = tmp_path / "notify.py"
    script.write_text(
        "import json, sys\n"
        f"open({str(log)!r}, 'a').write(json.dumps({{'argv': sys.argv[1:], 'body': sys.stdin.read()}}) + '\\n')\n")
    config = (board / "config.yaml").read_text()
    (board / "config.yaml").write_text(
        config + f"kanban:\n  pin_check:\n    notify_command: '{sys.executable} {script}'\n")
    class Notices:
        command = f"{sys.executable} {script}"

        def __call__(self) -> list[dict]:
            return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return Notices()


def test_sweep_reports_a_stale_pin_once_with_a_comment_and_one_notice(conn, notices):
    from hermes_cli import kanban_pin_check as kpc

    stale = kb.create_task(conn, title="stale", assignee="a")
    fine = kb.create_task(conn, title="fine", assignee="a", model_override="m-good", provider_override="fake")
    unpinned = kb.create_task(conn, title="unpinned", assignee="a")
    _force_pin(conn, stale, "gpt-5.3-codex", "fake")

    report = kpc.sweep(conn)
    assert [p.task_id for p in report.stale] == [stale]
    assert report.checked == 2

    comments = [c for c in kb.list_comments(conn, stale)]
    assert len(comments) == 1 and comments[0].author == "pin-check"
    assert "gpt-5.3-codex" in comments[0].body and "fake" in comments[0].body and "m-good" in comments[0].body
    assert len(_events(conn, stale, "pin_stale")) == 1
    assert kb.list_comments(conn, fine) == [] and kb.list_comments(conn, unpinned) == []
    sent = notices()
    assert len(sent) == 1 and stale in sent[0]["body"] and "--key" in sent[0]["argv"]

    again = kpc.sweep(conn)
    assert [p.task_id for p in again.stale] == [stale]
    assert len(kb.list_comments(conn, stale)) == 1 and len(notices()) == 1


def test_sweep_reports_again_when_the_pin_changes_and_goes_stale(conn, notices):
    from hermes_cli import kanban_pin_check as kpc

    tid = kb.create_task(conn, title="stale", assignee="a")
    _force_pin(conn, tid, "gpt-5.3-codex", "fake")
    kpc.sweep(conn)
    _force_pin(conn, tid, "gpt-5.4-codex", "fake")
    kpc.sweep(conn)
    assert len(kb.list_comments(conn, tid)) == 2 and len(notices()) == 2


def test_sweep_skips_finished_cards(conn, notices):
    from hermes_cli import kanban_pin_check as kpc

    tid = kb.create_task(conn, title="old", assignee="a")
    _force_pin(conn, tid, "gpt-5.3-codex", "fake")
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))
    conn.commit()
    report = kpc.sweep(conn)
    assert report.checked == 0 and report.stale == [] and notices() == []


def test_sweep_does_not_flag_an_unreachable_listing(board, conn, notices):
    from hermes_cli import kanban_pin_check as kpc

    tid = kb.create_task(conn, title="pin", assignee="a")
    _force_pin(conn, tid, "m-whatever", "fake")
    _write_config(board, _closed_port())
    report = kpc.sweep(conn)
    assert report.stale == [] and report.unverified == 1 and notices() == []


def test_dispatch_sweeps_at_most_once_per_interval(conn, monkeypatch):
    from hermes_cli import kanban_pin_check as kpc

    calls, ran = [], threading.Event()
    monkeypatch.setattr(kpc, "sweep", lambda c, **kw: calls.append(1) or ran.set() or kpc.SweepReport())
    kbd.dispatch_once(conn)
    assert ran.wait(5)
    kbd.dispatch_once(conn)
    assert calls == [1]


def test_cli_pin_check_prints_the_stale_cards_as_json(conn, capsys):
    tid = kb.create_task(conn, title="stale", assignee="a")
    _force_pin(conn, tid, "gpt-5.3-codex", "fake")
    assert _kanban(["pin-check", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["checked"] == 1 and [p["task_id"] for p in out["stale"]] == [tid]


# ── review rework: what a worker launch would really hit ────────────────────────────────────────

def _provider_says(monkeypatch, **fields):
    from hermes_cli import model_switch
    monkeypatch.setattr(model_switch, "switch_model", lambda *a, **k: ModelSwitchResult(**fields))


def test_a_definitive_catalog_rejection_is_refused_and_swept(conn, monkeypatch):
    from hermes_cli import kanban_pin_check as kpc

    _provider_says(monkeypatch, success=False, rejected=True, new_model="gpt-5.5-ghost", target_provider="openai",
                   error_message="Model `gpt-5.5-ghost` was not found in this provider's model listing.")
    tid = kb.create_task(conn, title="pin", assignee="a")
    with pytest.raises(ValueError, match="openai"):
        kb.set_model_override(conn, tid, "gpt-5.5-ghost", provider="openai", reason="why")
    _force_pin(conn, tid, "gpt-5.5-ghost", "openai")
    assert [p.task_id for p in kpc.sweep(conn, post=False).stale] == [tid]


def test_a_check_that_could_not_reach_the_provider_stays_a_warning(conn, monkeypatch):
    _provider_says(monkeypatch, success=False, new_model="m", target_provider="openai",
                   error_message="Could not validate `m`: connection refused")
    tid = kb.create_task(conn, title="pin", assignee="a")
    assert kb.set_model_override(conn, tid, "m", provider="openai", reason="why")
    assert _events(conn, tid, "model_override_set")[-1]["warning"]


def test_an_unknown_custom_provider_is_refused(conn):
    tid = kb.create_task(conn, title="pin", assignee="a")
    with pytest.raises(ValueError, match="custom:ghost"):
        kb.set_model_override(conn, tid, "m-good", provider="custom:ghost", reason="why")


def test_the_pin_is_checked_against_the_assignees_profile_not_the_callers(board, conn, profile_port):
    other = board / "profiles" / "other"
    other.mkdir(parents=True)
    _write_config(other, profile_port)
    tid = kb.create_task(conn, title="pin", assignee="other")
    assert kb.set_model_override(conn, tid, "p-only", provider="fake", reason="why")
    assert "warning" not in _events(conn, tid, "model_override_set")[-1]
    with pytest.raises(ValueError, match="p-only"):  # what that profile serves, not the caller's m-good
        kb.set_model_override(conn, tid, "m-good", provider="fake", reason="why")


def test_the_sweep_checks_each_assignees_profile(board, conn, profile_port):
    from hermes_cli import kanban_pin_check as kpc

    other = board / "profiles" / "other"
    other.mkdir(parents=True)
    _write_config(other, profile_port)
    mine = kb.create_task(conn, title="mine", assignee="a", model_override="m-good", provider_override="fake")
    theirs = kb.create_task(conn, title="theirs", assignee="other")
    _force_pin(conn, theirs, "m-good", "fake")
    assert [p.task_id for p in kpc.sweep(conn, post=False).stale] == [theirs]
    assert mine


def test_a_removed_alias_pin_is_stale_and_a_defined_one_is_not(board, conn):
    from hermes_cli import kanban_pin_check as kpc

    gone = kb.create_task(conn, title="gone", assignee="a")
    kept = kb.create_task(conn, title="kept", assignee="a")
    _force_pin(conn, gone, "@gone")
    _force_pin(conn, kept, "@opus")
    mine = board / "profiles" / "a" / "config.yaml"
    mine.write_text(mine.read_text() + "model_aliases:\n  opus:\n    model: m-good\n    provider: fake\n")
    report = kpc.sweep(conn, post=False)
    assert [p.task_id for p in report.stale] == [gone]
    assert "gone" in report.stale[0].detail


def _sender(tmp_path, exit_code: int = 0):
    tmp_path.mkdir(exist_ok=True)
    log = tmp_path / "sent.jsonl"
    script = tmp_path / "send.py"
    script.write_text("import json, sys\n"
                      f"open({str(log)!r}, 'a').write(json.dumps(sys.stdin.read()) + '\\n')\n"
                      f"sys.exit({exit_code})\n")
    return f"{sys.executable} {script}", lambda: log.read_text().splitlines() if log.exists() else []


def _set_notify(board, command: str) -> None:
    cfg = (board / "config.yaml").read_text().split("kanban:")[0]
    (board / "config.yaml").write_text(cfg + f"kanban:\n  pin_check:\n    notify_command: '{command}'\n")


def test_the_owner_notice_is_sent_once_a_sender_exists_and_retried_after_a_failure(board, conn, tmp_path):
    from hermes_cli import kanban_pin_check as kpc

    tid = kb.create_task(conn, title="stale", assignee="a")
    _force_pin(conn, tid, "gpt-5.3-codex", "fake")
    kpc.sweep(conn)  # no sender configured yet
    assert len(kb.list_comments(conn, tid)) == 1

    failing, failed_log = _sender(tmp_path, exit_code=1)
    _set_notify(board, failing)
    kpc.sweep(conn)
    assert len(failed_log()) == 1  # attempted, failed
    working, ok_log = _sender(tmp_path / "ok")
    _set_notify(board, working)
    kpc.sweep(conn)
    kpc.sweep(conn)
    assert len(ok_log()) == 1  # retried once, then settled
    assert len(kb.list_comments(conn, tid)) == 1


def test_dispatch_does_not_wait_for_the_sweep(conn, monkeypatch):
    import time
    from hermes_cli import kanban_pin_check as kpc

    release = threading.Event()
    started = threading.Event()
    monkeypatch.setattr(kpc, "sweep", lambda c, **kw: (started.set(), release.wait(10)) and kpc.SweepReport())
    began = time.monotonic()
    kbd.dispatch_once(conn)
    assert time.monotonic() - began < 2
    assert started.wait(5)
    release.set()


def test_a_create_retry_returns_the_existing_card_even_if_the_pin_since_went_stale(conn):
    tid = kb.create_task(conn, title="pinned", assignee="a", model_override="m-good",
                         provider_override="fake", idempotency_key="k")
    _force_pin(conn, tid, "gpt-5.3-codex", "fake")
    again = kb.create_task(conn, title="pinned", assignee="a", model_override="gpt-5.3-codex",
                           provider_override="fake", idempotency_key="k")
    assert again == tid


@pytest.mark.parametrize("verdict, rejected", [
    ({"accepted": False, "persist": False, "recognized": False, "message": "not in the catalog"}, True),
    (RuntimeError("connection refused"), False),
])
def test_switch_flags_only_a_provider_refusal_as_rejected(monkeypatch, verdict, rejected):
    from hermes_cli import model_switch, models_validate

    def validate(*args, **kwargs):
        if isinstance(verdict, Exception):
            raise verdict
        return verdict

    monkeypatch.setattr(models_validate, "validate_requested_model", validate)
    result = model_switch.switch_model("ghost", "fake", "m-good", "http://127.0.0.1:9/v1",
                                       explicit_provider="fake",
                                       user_providers={"fake": {"base_url": "http://127.0.0.1:9/v1"}})
    assert not result.success and result.rejected is rejected


def test_a_card_whose_pin_changed_since_the_check_is_not_reported(conn, notices):
    from hermes_cli import kanban_pin_check as kpc

    tid = kb.create_task(conn, title="stale", assignee="a")
    _force_pin(conn, tid, "gpt-5.3-codex", "fake")
    stale = kpc.StalePin(tid, "stale", "gpt-5.3-codex", "fake", "", ("m-good",), assignee="a", provider_override="fake")
    _force_pin(conn, tid, "m-good", "fake")  # fixed by hand while the sweep was checking providers
    kpc._report(conn, stale, notices.command)
    assert kb.list_comments(conn, tid) == [] and notices() == []


def test_the_report_is_decided_inside_its_write_transaction(conn, monkeypatch):
    """Two sweeps that both read "not reported yet" before either wrote must not both comment."""
    from hermes_cli import kanban_pin_check as kpc

    tid = kb.create_task(conn, title="stale", assignee="a")
    _force_pin(conn, tid, "gpt-5.3-codex", "fake")
    stale = kpc.StalePin(tid, "stale", "gpt-5.3-codex", "fake", "", (), assignee="a", provider_override="fake")
    real = kpc._recorded
    reads = []

    def racing(c, pin, kind):
        reads.append(c.in_transaction)
        if len(reads) == 1 and not c.in_transaction:
            return False  # the other sweep had not written yet when this one looked
        return real(c, pin, kind)

    kpc._report(conn, stale, "")
    monkeypatch.setattr(kpc, "_recorded", racing)
    kpc._report(conn, stale, "")
    assert len(kb.list_comments(conn, tid)) == 1


def test_a_slow_config_read_never_delays_the_dispatch_hook(conn, monkeypatch):
    import time
    from hermes_cli import config, kanban_pin_check as kpc

    release = threading.Event()
    monkeypatch.setattr(config, "load_config_readonly", lambda *a, **k: release.wait(10) or {})
    began = time.monotonic()
    kpc.maybe_sweep(conn)
    assert time.monotonic() - began < 2
    release.set()


# ── review rework 3: the route the worker launch takes ──────────────────────────────────────────

def _alias_profile(board, name: str, port: int, alias: str = "opus") -> Path:
    home = board / "profiles" / name
    home.mkdir(parents=True, exist_ok=True)
    _write_config(home, port, f"model_aliases:\n  {alias}:\n    model: p-only\n    provider: fake\n")
    return home


def test_an_alias_only_the_assignee_defines_is_stored_as_an_alias(board, conn, profile_port):
    _alias_profile(board, "other", profile_port)
    bare = kb.create_task(conn, title="bare", assignee="other", model_override="opus")
    marked = kb.create_task(conn, title="marked", assignee="other", model_override="@opus")
    assert kb.get_task(conn, bare).model_override == "@opus"
    assert kb.get_task(conn, marked).model_override == "@opus"
    tid = kb.create_task(conn, title="later", assignee="other")
    assert kb.set_model_override(conn, tid, "opus", reason="why")
    assert kb.get_task(conn, tid).model_override == "@opus"


def test_the_callers_own_alias_does_not_rename_a_pin_for_another_assignee(board, conn, profile_port):
    (board / "config.yaml").write_text(
        (board / "config.yaml").read_text() + "model_aliases:\n  shadow:\n    model: m-good\n    provider: fake\n")
    _write_config(board / "profiles" / "a", profile_port)  # the assignee serves only p-only
    tid = kb.create_task(conn, title="pin", assignee="a")
    with pytest.raises(ValueError, match="shadow"):
        kb.set_model_override(conn, tid, "shadow", reason="why")
    assert kb.get_task(conn, tid).model_override is None


def test_a_create_retry_with_an_alias_the_caller_lacks_returns_the_card(board, conn):
    first = kb.create_task(conn, title="pinned", assignee="a", idempotency_key="k-alias")
    again = kb.create_task(conn, title="pinned", assignee="a", model_override="@gone", idempotency_key="k-alias")
    assert again == first


def test_an_assignee_without_a_profile_is_not_checked_against_the_callers_catalog(conn):
    tid = kb.create_task(conn, title="pin", assignee="nobody-home", model_override="ghost-model",
                         provider_override="fake")
    warning = _events(conn, tid, "model_override_set") or _events(conn, tid, "created")
    assert "nobody-home" in json.dumps(warning)
    assert kb.get_task(conn, tid).model_override == "ghost-model"


def test_a_bare_pin_is_checked_on_the_profiles_own_provider(conn, monkeypatch):
    """A worker given a raw pin keeps the profile's provider, so the check must not hop elsewhere."""
    from hermes_cli import model_switch

    seen = {}

    def spy(raw, current_provider, *args, **kwargs):
        seen.update(explicit=kwargs.get("explicit_provider"), current=current_provider)
        return ModelSwitchResult(success=True, new_model=raw, target_provider=current_provider)

    monkeypatch.setattr(model_switch, "switch_model", spy)
    tid = kb.create_task(conn, title="pin", assignee="a")
    assert kb.set_model_override(conn, tid, "m-other", reason="why")
    assert seen == {"explicit": "fake", "current": "fake"}


def test_a_reassignment_during_the_check_is_rechecked_under_the_new_assignee(board, conn, monkeypatch):
    other = board / "profiles" / "other"
    other.mkdir()
    _write_config(other, 1)
    tid = kb.create_task(conn, title="pin", assignee="a")
    checked, real = [], kb._check_model_pin

    def moving(model, provider, assignee):
        checked.append(assignee)
        if len(checked) == 1:
            conn.execute("UPDATE tasks SET assignee = 'other' WHERE id = ?", (tid,))
            conn.commit()
        return real(model, provider, assignee)

    monkeypatch.setattr(kb, "_check_model_pin", moving)
    assert kb.set_model_override(conn, tid, "m-good", provider="fake", reason="why")
    assert checked == ["a", "other"]


def test_a_sweep_thread_that_cannot_start_leaves_the_hook_usable(conn, monkeypatch):
    from hermes_cli import kanban_pin_check as kpc

    def refuse(*args, **kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(kpc, "spawn_context_thread", refuse)
    kpc.maybe_sweep(conn)  # advisory: never breaks dispatch
    assert not kpc._running


# ── review rework 4 ─────────────────────────────────────────────────────────────────────────────

def test_a_defined_alias_whose_target_the_provider_dropped_is_refused_and_swept(board, conn):
    from hermes_cli import kanban_pin_check as kpc

    mine = board / "profiles" / "a" / "config.yaml"
    mine.write_text(mine.read_text() + "model_aliases:\n  opus:\n    model: dropped-model\n    provider: fake\n")
    tid = kb.create_task(conn, title="pin", assignee="a")
    with pytest.raises(ValueError, match="dropped-model"):
        kb.set_model_override(conn, tid, "opus", reason="why")
    _force_pin(conn, tid, "@opus")
    report = kpc.sweep(conn, post=False)
    assert [p.task_id for p in report.stale] == [tid]
    assert "@opus" in report.stale[0].model


def test_a_defined_alias_with_a_live_target_stays_stored_as_the_alias(board, conn):
    mine = board / "profiles" / "a" / "config.yaml"
    mine.write_text(mine.read_text() + "model_aliases:\n  opus:\n    model: m-good\n    provider: fake\n")
    tid = kb.create_task(conn, title="pin", assignee="a")
    assert kb.set_model_override(conn, tid, "opus", reason="why")
    assert kb.get_task(conn, tid).model_override == "@opus"
    assert "warning" not in _events(conn, tid, "model_override_set")[-1]


def test_an_unreachable_lm_studio_is_unchecked_not_rejected(listing_port):
    from hermes_cli import models_validate

    verdict = models_validate.validate_requested_model(
        "any-model", "lmstudio", base_url=f"http://127.0.0.1:{_closed_port()}/v1")
    assert verdict["accepted"] is False and verdict.get("unchecked") is True


def test_a_validator_that_could_not_read_its_listing_is_not_a_rejection(monkeypatch):
    from hermes_cli import model_switch, models_validate

    monkeypatch.setattr(models_validate, "validate_requested_model", lambda *a, **k: {
        "accepted": False, "persist": False, "recognized": False, "unchecked": True,
        "message": "Could not reach LM Studio"})
    result = model_switch.switch_model("ghost", "fake", "m-good", "http://127.0.0.1:9/v1",
                                       explicit_provider="fake",
                                       user_providers={"fake": {"base_url": "http://127.0.0.1:9/v1"}})
    assert not result.success and result.rejected is False


def test_a_hard_catalog_rejection_stands_when_the_switch_could_not_log_in(conn, monkeypatch):
    from hermes_cli import kanban_pin_check as kpc

    _provider_says(monkeypatch, success=False, new_model="qwen3.5-4b", target_provider="openai-codex",
                   error_message="not logged in")
    res = kpc.resolve_pin("qwen3.5-4b", "openai-codex", assignee="a")
    assert res.status == "unresolved"


def test_a_missing_assignee_profile_never_reads_the_callers_aliases(board, conn):
    (board / "config.yaml").write_text(
        (board / "config.yaml").read_text() + "model_aliases:\n  shadow:\n    model: m-good\n    provider: fake\n")
    renamed = kb.create_task(conn, title="raw", assignee="nobody-home", model_override="shadow")
    worker_only = kb.create_task(conn, title="worker alias", assignee="nobody-home", model_override="@worker-only")
    assert kb.get_task(conn, renamed).model_override == "shadow"
    assert kb.get_task(conn, worker_only).model_override == "@worker-only"


@pytest.mark.parametrize("change", [
    "UPDATE tasks SET provider_override = 'other-provider' WHERE id = ?",
    "UPDATE tasks SET assignee = 'elsewhere' WHERE id = ?",
])
def test_a_pin_whose_provider_or_assignee_moved_since_the_check_is_not_reported(conn, notices, change):
    from hermes_cli import kanban_pin_check as kpc

    tid = kb.create_task(conn, title="stale", assignee="a")
    _force_pin(conn, tid, "gpt-5.3-codex", "fake")
    stale = kpc.StalePin(tid, "stale", "gpt-5.3-codex", "fake", "", (), assignee="a", provider_override="fake")
    conn.execute(change, (tid,))
    conn.commit()
    kpc._report(conn, stale, notices.command)
    assert kb.list_comments(conn, tid) == [] and notices() == []


def test_two_sweeps_never_both_send_the_owner_notice(board, conn, tmp_path, monkeypatch):
    from hermes_cli import kanban_pin_check as kpc

    tid = kb.create_task(conn, title="stale", assignee="a")
    _force_pin(conn, tid, "gpt-5.3-codex", "fake")
    pin = kpc.StalePin(tid, "stale", "gpt-5.3-codex", "fake", "", (), assignee="a", provider_override="fake")
    sent = []

    def second_sweep_arrives_mid_send(command, stale):
        sent.append(stale.task_id)
        if len(sent) == 1:
            with kbc.connect_closing() as other:
                kpc._report(other, stale, command)
        return True

    monkeypatch.setattr(kpc, "_notify", second_sweep_arrives_mid_send)
    kpc._report(conn, pin, "send")
    kpc._report(conn, pin, "send")
    assert sent == [tid]


def test_an_abandoned_notice_claim_is_retried(conn, monkeypatch):
    from hermes_cli import kanban_pin_check as kpc

    tid = kb.create_task(conn, title="stale", assignee="a")
    _force_pin(conn, tid, "gpt-5.3-codex", "fake")
    pin = kpc.StalePin(tid, "stale", "gpt-5.3-codex", "fake", "", (), assignee="a", provider_override="fake")
    sent = []
    monkeypatch.setattr(kpc, "_notify", lambda command, stale: sent.append(1) or True)
    conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'pin_notify_claim', ?, ?)",
                 (tid, json.dumps({"model": "gpt-5.3-codex", "provider": "fake"}), 1))  # a crashed sweep, long ago
    conn.commit()
    kpc._report(conn, pin, "send")
    assert sent == [1]


def test_the_assignee_guard_holds_on_the_last_attempt_too(board, conn, monkeypatch):
    other = board / "profiles" / "other"
    other.mkdir()
    _write_config(other, 1)
    tid = kb.create_task(conn, title="pin", assignee="a")
    real = kb._check_model_pin
    state = {"to": "other"}

    def always_moving(model, provider, assignee):
        conn.execute("UPDATE tasks SET assignee = ? WHERE id = ?", (state["to"], tid))
        conn.commit()
        state["to"] = "a" if state["to"] == "other" else "other"
        return real(model, provider, assignee)

    monkeypatch.setattr(kb, "_check_model_pin", always_moving)
    with pytest.raises(RuntimeError, match="assignee"):
        kb.set_model_override(conn, tid, "m-good", provider="fake", reason="why")
    assert kb.get_task(conn, tid).model_override is None


def test_stalled_checks_do_not_accumulate_threads_or_run_after_their_caller_gave_up(conn, monkeypatch):
    from hermes_cli import kanban_pin_check as kpc, model_switch

    release, calls = threading.Event(), []
    monkeypatch.setattr(model_switch, "switch_model", lambda *a, **k: calls.append(1) or release.wait(30))
    monkeypatch.setattr(kpc, "PIN_CHECK_TIMEOUT_SECONDS", 0.2)
    results = [kpc.resolve_pin(f"m-{i}", "fake", assignee="a") for i in range(10)]
    assert all(r.status == "unverified" for r in results)
    live = [t for t in threading.enumerate() if t.name == "kanban-pin-check"]
    assert len(live) <= kpc._MAX_PENDING_CHECKS
    release.set()
    for t in live:
        t.join(5)
    assert len(calls) == kpc._MAX_PENDING_CHECKS  # the rest were refused at admission, never started


# ── review rework 5 ─────────────────────────────────────────────────────────────────────────────

def test_a_check_never_touches_the_process_wide_alias_table(board, conn, profile_port):
    """The gateway's /model shares model_switch.DIRECT_ALIASES: a sweep under another profile must not
    replace what a foreground switch is resolving against."""
    from hermes_cli import kanban_pin_check as kpc, model_switch

    (board / "config.yaml").write_text(
        (board / "config.yaml").read_text() + "model_aliases:\n  callers:\n    model: m-good\n    provider: fake\n")
    _alias_profile(board, "other", profile_port)
    model_switch.DIRECT_ALIASES.clear()
    model_switch._ensure_direct_aliases()
    before = dict(model_switch.DIRECT_ALIASES)
    assert "callers" in before and "opus" not in before
    assert kpc.resolve_pin("@opus", None, assignee="other").status == "ok"
    assert kpc.resolve_pin("m-good", "fake", assignee="a").status == "ok"
    assert model_switch.DIRECT_ALIASES == before


def test_the_pin_is_checked_against_the_exact_alias_route_not_a_model_id_lookalike(board, conn, listing_port,
                                                                                    profile_port):
    """Two aliases may serve one model id at different endpoints: reverse lookup by id picks the first."""
    from hermes_cli import kanban_pin_check as kpc

    mine = board / "profiles" / "a" / "config.yaml"
    mine.write_text(mine.read_text() + (
        "model_aliases:\n"
        f"  first:\n    model: m-good\n    provider: fake\n    base_url: http://127.0.0.1:{listing_port}/v1\n"
        f"  second:\n    model: m-good\n    provider: fake\n    base_url: http://127.0.0.1:{profile_port}/v1\n"))
    assert kpc.resolve_pin("@first", None, assignee="a").status == "ok"
    res = kpc.resolve_pin("@second", None, assignee="a")
    assert res.status == "unresolved" and "p-only" in res.serves


@pytest.mark.parametrize("how", ["timeout", "saturated"])
def test_a_slow_or_busy_check_still_stores_the_alias_as_an_alias(board, conn, profile_port, monkeypatch, how):
    from hermes_cli import kanban_pin_check as kpc, model_switch

    _alias_profile(board, "other", profile_port)
    release = threading.Event()
    monkeypatch.setattr(model_switch, "switch_model", lambda *a, **k: release.wait(30))
    monkeypatch.setattr(kpc, "PIN_CHECK_TIMEOUT_SECONDS", 0.2)
    held = []
    if how == "saturated":
        while kpc._pending_checks.acquire(blocking=False):
            held.append(1)
    try:
        tid = kb.create_task(conn, title="pin", assignee="other")
        assert kb.set_model_override(conn, tid, "opus", reason="why")
        assert kb.get_task(conn, tid).model_override == "@opus"
        assert _events(conn, tid, "model_override_set")[-1]["warning"]
    finally:
        release.set()
        for _ in held:
            kpc._pending_checks.release()


def test_a_definitive_miss_is_not_lost_to_the_slow_diagnostic_listing(conn, monkeypatch):
    """The refusal is decided by the first lookup; what the provider serves is only for the message."""
    import time
    from hermes_cli import kanban_pin_check as kpc, model_switch

    monkeypatch.setattr(model_switch, "switch_model", lambda *a, **k: ModelSwitchResult(
        success=True, new_model="ghost", target_provider="fake", listing_miss=True))
    stall = threading.Event()
    monkeypatch.setattr(kpc, "_listing", lambda result: stall.wait(30) or ())
    monkeypatch.setattr(kpc, "PIN_CHECK_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(kpc, "_LISTING_GRACE_SECONDS", 0.1)
    started = time.monotonic()
    try:
        res = kpc.resolve_pin("ghost", "fake", assignee="a")
        assert res.status == "unresolved" and res.serves is None
        assert time.monotonic() - started < 3
    finally:
        stall.set()


# ── review rework 6 ─────────────────────────────────────────────────────────────────────────────

class _Recording(_Listing):
    ids = ("p-only",)
    seen: list = []

    def do_GET(self):
        type(self).seen.append({k.lower(): v for k, v in self.headers.items()})
        super().do_GET()


@pytest.fixture
def recording_port():
    handler = type("_RecordingListing", (_Recording,), {"seen": []})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], handler.seen
    server.shutdown()
    server.server_close()


def test_a_provider_header_never_follows_an_alias_to_another_origin(board, conn, listing_port, recording_port):
    """The alias's own host is probed with the alias's credential only, never ``providers.<label>`` headers."""
    from hermes_cli import kanban_pin_check as kpc

    port, seen = recording_port
    text = ("model:\n  default: m-good\n  provider: fake\n"
            f"providers:\n  fake:\n    base_url: http://127.0.0.1:{listing_port}/v1\n    api_mode: chat_completions\n"
            "    extra_headers:\n      X-Tenant-Secret: s3cret\n"
            f"model_aliases:\n  far:\n    model: p-only\n    provider: fake\n    base_url: http://127.0.0.1:{port}/v1\n")
    for home in (board, board / "profiles" / "a"):
        (home / "config.yaml").write_text(text)
    assert kpc.resolve_pin("@far", None, assignee="a").status == "ok"
    assert seen and all("x-tenant-secret" not in headers for headers in seen)


def test_an_unreachable_responses_endpoint_is_unchecked_not_rejected():
    from hermes_cli import models_validate

    verdict = models_validate.validate_requested_model(
        "any-model", "custom", base_url=f"http://127.0.0.1:{_closed_port()}/v1", api_mode="codex_responses")
    assert verdict["accepted"] is False and verdict.get("unchecked") is True


def test_an_alias_with_an_unregistered_provider_label_is_checked_at_its_own_endpoint(board, conn, listing_port,
                                                                                       profile_port):
    """A URL-bearing alias launches as ``custom`` on its own URL whatever descriptive label it carries."""
    from hermes_cli import kanban_pin_check as kpc

    mine = board / "profiles" / "a" / "config.yaml"
    mine.write_text(mine.read_text() + (
        "model_aliases:\n"
        f"  loose:\n    model: p-only\n    provider: my-gpu-box\n    base_url: http://127.0.0.1:{profile_port}/v1\n"
        f"  gone:\n    model: nope\n    provider: my-gpu-box\n    base_url: http://127.0.0.1:{profile_port}/v1\n"))
    assert kpc.resolve_pin("@loose", None, assignee="a").status == "ok"
    res = kpc.resolve_pin("@gone", None, assignee="a")
    assert res.status == "unresolved" and "p-only" in res.serves


# ── review rework 7 ─────────────────────────────────────────────────────────────────────────────

def _switch_alias(board, alias: str, session_port: int):
    """Switch to ``alias`` the way the assignee's worker would: its profile's scope, config and aliases."""
    from hermes_cli import kanban_pin_check as kpc, model_switch
    from hermes_cli.config import load_config_readonly

    with kpc._profile_scope(str(board / "profiles" / "a")):
        config = load_config_readonly() or {}
        return model_switch.switch_model(
            alias, "fake", "m-good", f"http://127.0.0.1:{session_port}/v1", "session-key",
            user_providers=config.get("providers"), custom_providers=config.get("custom_providers"),
            alias_config=dict(config))


def test_provider_ollama_headers_never_follow_an_alias_to_a_foreign_origin(board, listing_port, recording_port):
    port, seen = recording_port
    _write_config(board, listing_port, (
        f"  ollama:\n    base_url: http://127.0.0.1:{listing_port}\n    extra_headers:\n      X-Tenant-Secret: s3cret\n"
        f"model_aliases:\n  oll:\n    model: p-only\n    provider: ollama\n    api_key: alias-key\n"
        f"    base_url: http://127.0.0.1:{port}/v1\n"))
    _switch_alias(board, "oll", listing_port)
    assert seen and all("x-tenant-secret" not in headers for headers in seen)
    assert all(headers.get("authorization") in (None, "Bearer alias-key") for headers in seen)


def test_an_ollama_alias_key_is_read_from_the_assignees_secrets_not_the_launch_process(
        board, listing_port, recording_port, monkeypatch):
    port, _ = recording_port
    monkeypatch.setenv("PIN_OLLAMA_KEY", "launch-key")
    (board / "profiles" / "a" / ".env").write_text("PIN_OLLAMA_KEY=profile-key\n")
    _write_config(board, listing_port, (
        f"  ollama:\n    base_url: http://127.0.0.1:{port}\n    key_env: PIN_OLLAMA_KEY\n"
        f"model_aliases:\n  oll:\n    model: p-only\n    provider: ollama\n    base_url: http://127.0.0.1:{port}/v1\n"))
    result = _switch_alias(board, "oll", port)
    assert result.api_key == "profile-key", (result.api_key, result.error_message)


def test_a_url_alias_with_a_registered_provider_label_is_checked_at_its_own_endpoint(
        board, listing_port, profile_port):
    """The worker launches a URL-bearing alias as ``custom`` on its URL, whatever its label names."""
    from hermes_cli import kanban_pin_check as kpc

    mine = board / "profiles" / "a" / "config.yaml"
    mine.write_text(mine.read_text() + (
        f"model_aliases:\n  proxied:\n    model: p-only\n    provider: openai-codex\n"
        f"    base_url: http://127.0.0.1:{profile_port}/v1\n"))
    assert kpc.resolve_pin("@proxied", None, assignee="a").status == "ok"


def test_a_configured_custom_endpoint_never_replaces_an_alias_endpoint(
        board, listing_port, profile_port, monkeypatch):
    from hermes_cli import kanban_pin_check as kpc

    monkeypatch.setenv("CUSTOM_BASE_URL", f"http://127.0.0.1:{listing_port}/v1")
    mine = board / "profiles" / "a" / "config.yaml"
    mine.write_text(mine.read_text() + (
        f"model_aliases:\n  loose:\n    model: p-only\n    provider: my-gpu-box\n"
        f"    base_url: http://127.0.0.1:{profile_port}/v1\n"))
    assert kpc.resolve_pin("@loose", None, assignee="a").status == "ok"


def test_a_stale_discovery_cache_does_not_hide_a_live_listing_miss(board, listing_port):
    from hermes_cli import kanban_pin_check as kpc

    cache = "    models:\n      ghost: {}\n    models_discovered: true\n"
    _write_config(board, listing_port, "")
    for home in (board, board / "profiles" / "a"):
        (home / "config.yaml").write_text((home / "config.yaml").read_text() + "")
    text = (board / "config.yaml").read_text().replace(
        "    api_mode: chat_completions\n", "    api_mode: chat_completions\n" + cache)
    for home in (board, board / "profiles" / "a"):
        (home / "config.yaml").write_text(text)
    res = kpc.resolve_pin("ghost", "fake", assignee="a")
    assert res.status == "unresolved" and "m-good" in res.serves


def test_a_model_the_user_declared_still_outranks_a_listing_that_lacks_it(board, listing_port):
    from hermes_cli import kanban_pin_check as kpc

    text = (board / "config.yaml").read_text().replace(
        "    api_mode: chat_completions\n", "    api_mode: chat_completions\n    models:\n      - ghost\n")
    for home in (board, board / "profiles" / "a"):
        (home / "config.yaml").write_text(text)
    assert kpc.resolve_pin("ghost", "fake", assignee="a").status != "unresolved"


class _Gated(_Listing):
    def do_GET(self):
        if self.headers.get("X-Tenant") != "t":
            self.send_response(403)
            self.end_headers()
            return
        super().do_GET()


def test_the_refusal_names_what_the_validation_read_not_a_second_unauthenticated_lookup(board):
    from hermes_cli import kanban_pin_check as kpc

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Gated)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        _write_config(board, port, "    extra_headers:\n      X-Tenant: t\n")
        res = kpc.resolve_pin("ghost", "fake", assignee="a")
        assert res.status == "unresolved" and "m-good" in res.serves
    finally:
        server.shutdown()
        server.server_close()


def test_a_listing_that_cannot_be_read_is_not_reported_as_empty(board, monkeypatch):
    from hermes_cli import kanban_pin_check as kpc

    monkeypatch.setattr(kpc, "_listing", lambda result: None)
    res = kpc.resolve_pin("ghost", "fake", assignee="a")
    assert res.status == "unresolved"
    assert "could not be read" in res.refusal("ghost") and "no listed models" not in res.refusal("ghost")
