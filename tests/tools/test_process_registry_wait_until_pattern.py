"""process_manage(action='wait', until_pattern=...) returns once the expected output is there.

A wait for a server's "ready" line or a test runner's summary used to run to its full
timeout while the process kept going, so a waiting worker held its slot for nothing.
"""

import time

import pytest

import terminal_backends.process_registry as module
from tools import process_manage_tool
from terminal_backends.process_registry import ProcessRegistry, ProcessSession


def _running(registry: ProcessRegistry, sid: str, output: str = "") -> ProcessSession:
    session = ProcessSession(id=sid, command="cmd", task_id="task", started_at=time.time(), output_buffer=output)
    registry._running[session.id] = session
    return session


@pytest.fixture()
def registry(monkeypatch):
    registry = ProcessRegistry()
    monkeypatch.setattr(registry, "_write_checkpoint", lambda: None)
    monkeypatch.setattr(module, "save_completed_result", lambda _session: None)
    # The gateway has the output-transform hook loaded; a cold first import is not wait latency.
    module.transform_process_output("", command="", returncode=None)
    return registry


def test_wait_returns_at_once_when_pattern_already_printed(registry):
    _running(registry, "proc_ready", output="booting\n\x1b[32mSERVER_READY\x1b[0m on :8080\n")

    started = time.monotonic()
    result = registry.wait("proc_ready", timeout=10, until_pattern="SERVER_READY on :8080")

    assert time.monotonic() - started < 1.0
    assert result["status"] == "matched", result
    assert result["process_running"] is True
    assert result["matched_pattern"] == "SERVER_READY on :8080"
    assert "SERVER_READY" in result["output"]


def test_wait_returns_when_pattern_appears_mid_wait_not_at_timeout(registry):
    session = _running(registry, "proc_later", output="collecting\n")
    idle = session._completion_event.wait
    idle_calls = []

    def output_arrives_while_idle(timeout=None):
        # The first idle tick is where the runner prints its summary mid-wait.
        idle_calls.append(timeout)
        if len(idle_calls) == 1:
            session.output_buffer += "91 passed in 3.2s\n"
        return idle(timeout=0)

    session._completion_event.wait = output_arrives_while_idle
    started = time.monotonic()
    result = registry.wait("proc_later", timeout=10, until_pattern=" passed in ")

    elapsed = time.monotonic() - started
    assert result["status"] == "matched", result
    assert elapsed < 3.0, f"wait should return when the output appears, took {elapsed:.1f}s"


def test_wait_without_match_still_times_out(registry):
    _running(registry, "proc_quiet", output="still working\n")

    result = registry.wait("proc_quiet", timeout=1, until_pattern="NEVER_PRINTED")

    assert result["status"] == "timeout", result
    assert result["process_running"] is True


def test_exit_wins_over_pattern(registry):
    session = _running(registry, "proc_done", output="READY\n")
    session.exited = True
    session.exit_code = 0
    registry._move_to_finished(session)

    result = registry.wait("proc_done", timeout=5, until_pattern="READY")

    assert result["status"] == "exited", result
    assert result["exit_code"] == 0


@pytest.mark.parametrize("pattern", ["", 7])
def test_invalid_pattern_is_an_error(registry, pattern):
    _running(registry, "proc_bad")

    result = registry.wait("proc_bad", timeout=1, until_pattern=pattern)

    assert result["status"] == "error"
    assert "until_pattern" in result["error"]


def test_tool_dispatch_passes_until_pattern(monkeypatch):
    seen = {}

    def fake_wait(sid, timeout=None, until_pattern=None):
        seen.update(sid=sid, timeout=timeout, until_pattern=until_pattern)
        return {"status": "matched"}

    monkeypatch.setattr(module.process_registry, "wait", fake_wait)
    handler, _redact = process_manage_tool._SESSION_ACTIONS["wait"]

    assert handler("proc_x", {"timeout": 5, "until_pattern": "READY"}) == {"status": "matched"}
    assert seen == {"sid": "proc_x", "timeout": 5, "until_pattern": "READY"}
    assert "until_pattern" in process_manage_tool.PROCESS_SCHEMA["parameters"]["properties"]


def test_pattern_never_confirms_a_redacted_secret(registry, monkeypatch):
    from agent import redact

    monkeypatch.setattr(redact, "_REDACT_ENABLED", True)
    secret = "sk-proj-" + "G" * 40
    _running(registry, "proc_secret", output=f"key {secret}\n")

    result = registry.wait("proc_secret", timeout=1, until_pattern=secret[:24])

    assert result["status"] == "timeout", result


def test_exited_session_on_final_drain_never_matches(registry):
    class _Draining:
        @staticmethod
        def is_alive():
            return True

    session = _running(registry, "proc_drain", output="READY\n")
    session.exited, session.exit_code = True, 0
    session._reader_finish_requested.set()
    session._reader_thread = _Draining()

    result = registry.wait("proc_drain", timeout=1, until_pattern="READY")

    assert result["status"] != "matched", result


def test_output_arriving_shortly_after_wait_starts_matches_within_short_timeout(registry):
    import threading

    session = _running(registry, "proc_server", output="booting\n")
    timer = threading.Timer(0.1, session.append_output, args=("READY\n",))
    timer.start()
    try:
        result = registry.wait("proc_server", timeout=1, until_pattern="READY")
    finally:
        timer.cancel()

    assert result["status"] == "matched", result


def _deadline_after_first_idle(monkeypatch, session, on_idle):
    """Make the first idle tick run past the deadline after ``on_idle`` changes the session."""
    import time as _time
    clock = [0.0]
    monkeypatch.setattr(module, "_monotonic", lambda: clock[0])

    def idle(timeout=None):
        on_idle(session)
        clock[0] += 100.0
        return False

    session._completion_event.wait = idle


def test_output_arriving_in_the_final_interval_still_matches(registry, monkeypatch):
    session = _running(registry, "proc_late", output="booting\n")
    _deadline_after_first_idle(monkeypatch, session, lambda s: s.append_output("READY\n"))

    result = registry.wait("proc_late", timeout=1, until_pattern="READY")

    assert result["status"] == "matched", result
    assert "READY" in result["output"]


def test_exit_in_the_final_interval_reports_exited_not_running(registry, monkeypatch):
    def prints_and_exits(s):
        s.append_output("READY\n")
        s.exited, s.exit_code = True, 0

    session = _running(registry, "proc_finish", output="booting\n")
    _deadline_after_first_idle(monkeypatch, session, prints_and_exits)

    result = registry.wait("proc_finish", timeout=1, until_pattern="READY")

    assert result["status"] == "exited", result
    assert result.get("process_running") is not True


def test_matched_output_is_the_snapshot_that_matched(registry, monkeypatch):
    session = _running(registry, "proc_snap", output="READY\n")
    real_lock = session._lock

    class _AppendAfterSnapshot:
        def __enter__(self):
            return real_lock.__enter__()

        def __exit__(self, *exc):
            out = real_lock.__exit__(*exc)
            session.output_buffer += "SHUTDOWN\n"  # printed after the matching snapshot
            return out

    monkeypatch.setattr(session, "_lock", _AppendAfterSnapshot())
    result = registry.wait("proc_snap", timeout=1, until_pattern="READY")
    monkeypatch.setattr(session, "_lock", real_lock)

    assert result["status"] == "matched", result
    assert "SHUTDOWN" not in result["output"]


def _hook(monkeypatch, transform):
    """Install a transform_terminal_output hook; *transform* gets (output, task_id)."""
    from hermes_cli import lifecycle

    monkeypatch.setattr(lifecycle, "invoke_hook", lambda name, **kw: [transform(kw["output"], kw["task_id"])]
                        if name == "transform_terminal_output" else [])


def _public_wait(registry, monkeypatch, sid, **args):
    """process_manage(action='wait') exactly as the caller receives it."""
    monkeypatch.setattr(module, "process_registry", registry)
    monkeypatch.setattr(process_manage_tool, "process_registry", registry)
    import json
    raw = process_manage_tool.registry.dispatch("process_manage", {"action": "wait", "session_id": sid, **args})
    return json.loads(raw) if isinstance(raw, str) else raw


def test_pattern_never_confirms_text_the_output_hook_hides(registry, monkeypatch):
    _hook(monkeypatch, lambda out, _task: out.replace("acct-77731", "[hidden]"))
    _running(registry, "proc_hook", output="user acct-77731 ready\n")

    assert registry.wait("proc_hook", timeout=1, until_pattern="acct-77731")["status"] == "timeout"
    assert registry.wait("proc_hook", timeout=1, until_pattern="user [hidden] ready")["status"] == "matched"


def test_pattern_never_confirms_an_ansi_formatted_identifier_the_hook_hides(registry, monkeypatch):
    # The public path strips ANSI before the hook, so the hook sees and masks the whole identifier.
    _hook(monkeypatch, lambda out, _task: out.replace("acct-77731", "[hidden]"))
    _running(registry, "proc_ansi", output="user acct-\x1b[1m77731\x1b[0m ready\n")

    assert _public_wait(registry, monkeypatch, "proc_ansi", timeout=1, until_pattern="acct-77731")["status"] == "timeout"


def test_public_matched_output_is_the_owners_masked_view(registry, monkeypatch):
    # The hook masks only for the process owner's task; the public result must keep that mask.
    _hook(monkeypatch, lambda out, task: out.replace("acct-77731", "[hidden]") if task == "task" else out)
    _running(registry, "proc_owner", output="user acct-77731\nSERVER_READY\n")

    result = _public_wait(registry, monkeypatch, "proc_owner", timeout=1, until_pattern="SERVER_READY")

    assert result["status"] == "matched", result
    assert "acct-77731" not in result["output"]
    assert "user [hidden]" in result["output"]
    assert not any(key.startswith("_") for key in result)


def test_public_timeout_output_is_the_owners_masked_view(registry, monkeypatch):
    # A wait that never matches must still return the owner's view, not the raw tail.
    _hook(monkeypatch, lambda out, task: out.replace("acct-77731", "[hidden]") if task == "task" else out)
    _running(registry, "proc_timeout", output="user acct-77731\nbooting\n")

    result = _public_wait(registry, monkeypatch, "proc_timeout", timeout=1, until_pattern="SERVER_READY")

    assert result["status"] == "timeout", result
    assert "acct-77731" not in result["output"]
    assert "user [hidden]" in result["output"]


@pytest.mark.parametrize("outcome", ["exited", "interrupt", "yield"])
def test_public_wait_uses_owner_view_on_exit_or_release(registry, monkeypatch, outcome):
    import tools.context as interrupt

    _hook(monkeypatch, lambda out, task: out.replace("acct-77731", "[hidden]") if task == "task" else out)
    session = _running(registry, "proc_owner_outcome", output="user acct-77731\n")
    if outcome == "exited":
        session.exited, session.exit_code = True, 0
    monkeypatch.setattr(interrupt, "is_interrupted", lambda: outcome == "interrupt")
    monkeypatch.setattr(interrupt, "consume_yield", lambda _: outcome == "yield")

    result = _public_wait(registry, monkeypatch, session.id, timeout=1, until_pattern="READY")
    assert result["status"] == ("exited" if outcome == "exited" else "interrupted")
    assert "user [hidden]" in result["output"]
    assert "acct-77731" not in result["output"]


def test_final_check_after_deadline_does_not_refresh_ssh(registry, monkeypatch):
    from tools import process_registry_wait_policy

    session = _running(registry, "proc_ssh", output="booting\n")
    session.pid_scope = "ssh"
    clock = [0.0]
    calls = []

    def idle(timeout=None):
        # The idle tick outlasts the window, so the final checks run past the deadline.
        clock[0] = 1000.0
        return False

    def refresh(s):
        calls.append("late" if clock[0] >= 1000.0 else "in_window")
        return s

    monkeypatch.setattr(registry, "_refresh_detached_session", refresh)
    monkeypatch.setattr(module, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(process_registry_wait_policy, "_enabled", lambda: True)
    session._completion_event.wait = idle

    result = _public_wait(registry, monkeypatch, "proc_ssh", timeout=1, until_pattern="READY")

    assert result["status"] == "timeout", result
    # Lookup and the first pass refresh inside the window; the final pass, past the deadline, does not.
    assert calls and "late" not in calls, calls


def test_match_outside_the_output_tail_is_shown_to_the_caller(registry):
    _running(registry, "proc_scrolled", output="SERVER_READY on :8080\n" + "log line\n" * 300)

    result = registry.wait("proc_scrolled", timeout=1, until_pattern="SERVER_READY")

    assert result["status"] == "matched", result
    assert "SERVER_READY" not in result["output"]
    assert "SERVER_READY on :8080" in result["match_context"]


def test_public_timeout_never_splits_a_credential_from_its_label(registry, monkeypatch):
    # The 1000-char tail must be cut from the redacted view, not cut first: a raw cut that
    # drops "Authorization: Bearer " leaves a bare value the redactor no longer recognises.
    value = "Zq8xLmN3pR7tVw2YbK9cHf4JqQ"
    prefix = "Authorization: Bearer "
    session = _running(registry, "proc_cut", output=prefix + value + "\n" + "." * (999 - len(value)))
    assert session.output_buffer[-1000:].startswith(value)

    result = _public_wait(registry, monkeypatch, "proc_cut", timeout=1, until_pattern="SERVER_READY")

    assert result["status"] == "timeout", result
    assert value not in result["output"]
