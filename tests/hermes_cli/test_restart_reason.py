"""`hermes gateway restart` / `hermes update` say why, and the gateway records it (2026-11-29)."""

import json
import time
from types import SimpleNamespace

import pytest

from hermes_cli import restart_reason as rr


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in (*rr.AGENT_ENV, rr.ENV_REASON, rr.ENV_BY, "HERMES_RESTART_EMERGENCY"):
        monkeypatch.setenv(name, "")  # recorded, so the teardown restores whatever was there
        monkeypatch.delenv(name)
    rr._NOTED[0] = rr._WRITTEN[0] = None
    yield tmp_path
    rr._NOTED[0] = rr._WRITTEN[0] = None


def test_reason_file_lives_in_the_host_home(home):
    assert rr.reason_path() == home / "state" / "gateway.restart-reason.json"


def test_an_agent_without_a_reason_is_refused(home, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_SESSION_KEY", "agent:main:telegram:dm:1:2")
    with pytest.raises(SystemExit) as refused:
        rr.resolve("gateway restart", None, interactive=False)
    assert refused.value.code == 2
    assert '--reason "why"' in capsys.readouterr().err


def test_a_terminal_is_asked_and_a_script_is_recorded_without_one(home, monkeypatch):
    answers = iter(["", "  new  provider\nkeys "])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    assert rr.resolve("update", None, interactive=True) == "new provider keys"
    assert rr.resolve("update", None, interactive=False) == rr.NO_REASON
    assert rr.resolve("update", "x" * 500, interactive=False) == "x" * rr.MAX_REASON_CHARS


def test_requester_names_the_agent_topic_first(home, monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_KEY", "agent:main:telegram:dm:1:2")
    assert rr.requester() == "agent:main:telegram:dm:1:2"


def test_record_read_consume_and_freshness(home):
    rr.record("Kanban crash retry fix", "update", by="claude-code")
    found = rr.read()
    assert rr.card_line(found) == "Kanban crash retry fix (requested by claude-code)"
    assert rr.read(consume=True) is not None and rr.read() is None
    rr.record("old", "update", by="x")
    data = json.loads(rr.reason_path().read_text())
    data["at"] = time.time() - rr.FRESH_SECONDS - 1
    rr.reason_path().write_text(json.dumps(data))
    assert rr.read() is None
    assert rr.card_line(None) == rr.UNPLANNED


def test_no_reason_never_replaces_a_fresh_real_reason(home):
    # The detached /restart helper runs the CLI after request-restart already recorded why.
    rr.record("apply new MCP config", "gateway restart", by="agent:topic")
    rr.record(rr.NO_REASON, "gateway restart", by="python3 (pid 1)")
    assert rr.read()["reason"] == "apply new MCP config"


def test_gateway_restart_records_before_it_restarts(home):
    seen = []
    handler = rr.for_gateway_restart(lambda args: seen.append(rr.read()))
    handler(SimpleNamespace(reason="rotate the Telegram token"))
    assert seen[0]["reason"] == "rotate the Telegram token" and seen[0]["verb"] == "gateway restart"


def test_update_records_its_reason_before_any_pause_or_restart(home, monkeypatch):
    seen = []
    rr.for_update(lambda args: seen.append(rr.read()))(SimpleNamespace(reason="ship #1465", gateway=False))
    assert seen[0]["reason"] == "ship #1465" and seen[0]["verb"] == "update"
    assert __import__("os").environ[rr.ENV_REASON] == "ship #1465"  # the post-swap child inherits it


@pytest.mark.parametrize("mode", ["check", "plan", "list_venv_holders", "post_swap", "no_gateway_restart",
                                  "install_id", "set_channel"])
def test_update_modes_that_never_restart_need_no_reason(home, monkeypatch, mode):
    monkeypatch.setenv("CLAUDECODE", "1")
    rr.for_update(lambda args: None)(SimpleNamespace(reason=None, gateway=False, **{mode: True}))
    assert rr.ENV_REASON not in __import__("os").environ


def test_gateway_mode_update_never_refuses(home, monkeypatch):
    # /update and the desktop or installer updaters run `update --gateway` without a terminal.
    monkeypatch.setenv("HERMES_SESSION_KEY", "agent:x")
    rr.for_update(lambda args: None)(SimpleNamespace(reason=None, gateway=True))
    assert __import__("os").environ[rr.ENV_REASON] == rr.NO_REASON


def test_post_swap_child_argv_drops_the_reason():
    # Lives in update_handoff: an old release's updater runs that module without restart_reason.
    from hermes_cli.update_handoff import without_reason
    argv = ["--yes", "--reason", "ship it", "--branch", "main", "--reason=again"]
    assert without_reason(argv) == ["--yes", "--branch", "main"]


def test_parser_accepts_reason_and_wraps_the_handler(home):
    import argparse
    from hermes_cli.subcommands.gateway import build_gateway_parser
    from hermes_cli.subcommands.update import build_update_parser
    parser = argparse.ArgumentParser(prog="hermes")
    subparsers = parser.add_subparsers(dest="command")
    build_gateway_parser(subparsers, cmd_gateway=lambda a: "gateway", cmd_proxy=None, cmd_gateway_enroll=None)
    build_update_parser(subparsers, cmd_update=lambda a: "update")
    parsed = parser.parse_args(["gateway", "restart", "--reason", "new skin"])
    assert parsed.reason == "new skin" and parsed.func(parsed) == "gateway"
    assert rr.read()["reason"] == "new skin"
    parsed = parser.parse_args(["update", "--reason", "nightly"])
    assert parsed.reason == "nightly" and parsed.func(parsed) == "update"


def test_exit_record_and_next_boot_carry_the_reason(home):
    from gateway import lifecycle_ledger
    lifecycle_ledger.record_startup(home)
    rr.note("Kanban crash retry fix (requested by claude-code)")
    lifecycle_ledger.mark_exited(0, home=home)
    exited = json.loads(lifecycle_ledger.get_lifecycle_sentinel_path(home).read_text())
    assert exited["restart_reason"] == "Kanban crash retry fix (requested by claude-code)"
    rr.record("Kanban crash retry fix", "update", by="claude-code")
    lifecycle_ledger.record_startup(home)
    running = json.loads(lifecycle_ledger.get_lifecycle_sentinel_path(home).read_text())
    assert running["prior_restart_reason"] == "Kanban crash retry fix (requested by claude-code)"
    assert rr.read() is None


def test_the_environment_carries_a_reason_and_requester(home, monkeypatch):
    # The nightly runner sets these; a CLI from before --reason ignores them instead of failing.
    monkeypatch.setenv(rr.ENV_REASON, "nightly window: update to main")
    monkeypatch.setenv(rr.ENV_BY, "nightly-runner")
    monkeypatch.setenv("CLAUDECODE", "1")
    rr.for_gateway_restart(lambda args: None)(SimpleNamespace(reason=None))
    assert rr.card_line(rr.read()) == "nightly window: update to main (requested by nightly-runner)"


def test_a_daytime_emergency_override_is_its_own_reason(home, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("HERMES_RESTART_EMERGENCY", "outage: Telegram loops not firing")
    assert rr.resolve("gateway restart", None, interactive=False) == "outage: Telegram loops not firing"


def test_rollback_restarts_the_fleet_so_it_needs_a_reason(home, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    with pytest.raises(SystemExit):
        rr.for_update(lambda args: None)(SimpleNamespace(reason=None, gateway=False, rollback=True))


def test_programmatic_restart_records_the_cli_reason_or_none_given(home, monkeypatch):
    # /restart, an update pause and an idle restart call request_restart without a reason.
    from gateway import drain_control, restart_when_idle
    from gateway.run_shutdown import GatewayShutdownMixin
    monkeypatch.setattr(drain_control, "open_restart_wait", lambda runner: None)
    monkeypatch.setattr(restart_when_idle.asyncio, "create_task", lambda coro: coro.close())

    def runner():
        return SimpleNamespace(_client_owned=False, _restart_task_started=False, config=None,
                               _mark_api_runs_shutdown_requested=lambda: None)

    first = runner()
    assert GatewayShutdownMixin.request_restart(first) is True
    assert first._restart_reason == rr.NO_REASON == rr.noted()
    rr.record("rotate keys", "gateway restart", by="claude-code")
    second = runner()
    GatewayShutdownMixin.request_restart(second)
    assert second._restart_reason == "rotate keys (requested by claude-code)" == rr.noted()


def test_an_explicit_reason_beats_an_inherited_one(home, monkeypatch):
    monkeypatch.setenv(rr.ENV_REASON, "stale parent reason")
    rr.for_update(lambda args: None)(SimpleNamespace(reason="ship #1473", gateway=False))
    assert rr.read()["reason"] == "ship #1473" and __import__("os").environ[rr.ENV_REASON] == "ship #1473"


@pytest.mark.parametrize("outcome", ["raise", "exit1", "return1"])
def test_a_failed_or_refused_command_takes_its_reason_back(home, outcome):
    def handler(args):
        if outcome == "raise":
            raise RuntimeError("no service")
        if outcome == "exit1":
            raise SystemExit(1)
        return 1

    with pytest.raises((RuntimeError, SystemExit)) if outcome != "return1" else __import__("contextlib").nullcontext():
        rr.for_gateway_restart(handler)(SimpleNamespace(reason="try a restart"))
    assert rr.read() is None


def test_a_successful_restart_keeps_its_reason_for_the_gateway(home):
    rr.for_gateway_restart(lambda args: 0)(SimpleNamespace(reason="new skin"))
    assert rr.read()["reason"] == "new skin"


def test_a_failed_command_never_removes_someone_elses_reason(home):
    written = rr.record("mine", "gateway restart", by="a")
    rr.record("theirs", "update", by="b")
    rr.forget(written)
    assert rr.read()["reason"] == "theirs"


def test_a_named_profile_hot_restart_leaves_no_reason_behind(home, monkeypatch):
    # `-p work gateway restart` unserves and re-serves the profile in the host gateway: no gateway
    # process restarts, so the reason must not wait around for a later, unrelated host restart.
    from hermes_cli import gateway_profile_lifecycle as lifecycle
    monkeypatch.setattr(lifecycle, "_profile_lifecycle", lambda command, args: True)
    rr.record("reload work profile", "gateway restart", by="me")
    assert lifecycle.profile_lifecycle("restart", SimpleNamespace()) is True
    assert rr.read() is None
    # A record this process did not just write survives, even with the same pid (pid reuse).
    rr.reason_path().write_text(json.dumps({"reason": "theirs", "requested_by": "other", "verb": "update",
                                            "at": time.time(), "pid": __import__("os").getpid()}))
    lifecycle.profile_lifecycle("restart", SimpleNamespace())
    assert rr.read()["reason"] == "theirs"


def test_the_windows_lock_seeds_its_byte_range(tmp_path, monkeypatch):
    # msvcrt.locking needs an existing byte; an empty sidecar used to fail and run unlocked.
    import sys, types
    calls = []
    fake = types.SimpleNamespace(LK_LOCK=1, locking=lambda fd, mode, n: calls.append(__import__("os").fstat(fd).st_size))
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setitem(sys.modules, "fcntl", None)  # import fcntl raises ImportError
    with open(tmp_path / "x.lock", "a+", encoding="utf-8") as handle:
        rr._lock_exclusive(handle)
    assert calls == [1]
