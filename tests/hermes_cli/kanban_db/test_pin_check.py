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


class _Listing(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"data": [{"id": "m-good"}, {"id": "m-other"}]}).encode()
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


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _write_config(home: Path, port: int, extra: str = "") -> None:
    (home / "config.yaml").write_text(
        "model:\n  default: m-good\n  provider: fake\n"
        f"providers:\n  fake:\n    base_url: http://127.0.0.1:{port}/v1\n    api_mode: chat_completions\n{extra}")


@pytest.fixture
def board(tmp_path, monkeypatch, listing_port):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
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
    return lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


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

    calls = []
    monkeypatch.setattr(kpc, "sweep", lambda c, **kw: calls.append(1) or kpc.SweepReport())
    kbd.dispatch_once(conn)
    kbd.dispatch_once(conn)
    assert calls == [1]


def test_cli_pin_check_prints_the_stale_cards_as_json(conn, capsys):
    tid = kb.create_task(conn, title="stale", assignee="a")
    _force_pin(conn, tid, "gpt-5.3-codex", "fake")
    assert _kanban(["pin-check", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["checked"] == 1 and [p["task_id"] for p in out["stale"]] == [tid]
