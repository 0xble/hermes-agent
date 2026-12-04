"""process_manage(action='wait', until_pattern=...) returns once the expected output is there.

A wait for a server's "ready" line or a test runner's summary used to run to its full
timeout while the process kept going, so a waiting worker held its slot for nothing.
"""

import time

import pytest

import tools.process_registry as module
from tools.process_registry import ProcessRegistry, ProcessSession


def _running(registry: ProcessRegistry, sid: str, output: str = "") -> ProcessSession:
    session = ProcessSession(id=sid, command="cmd", task_id="task", started_at=time.time(), output_buffer=output)
    registry._running[session.id] = session
    return session


@pytest.fixture()
def registry(monkeypatch):
    registry = ProcessRegistry()
    monkeypatch.setattr(registry, "_write_checkpoint", lambda: None)
    monkeypatch.setattr(module, "save_completed_result", lambda _session: None)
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
    handler, _redact = module._SESSION_ACTIONS["wait"]

    assert handler("proc_x", {"timeout": 5, "until_pattern": "READY"}) == {"status": "matched"}
    assert seen == {"sid": "proc_x", "timeout": 5, "until_pattern": "READY"}
    assert "until_pattern" in module.PROCESS_SCHEMA["parameters"]["properties"]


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


def test_output_arriving_in_the_final_interval_still_matches(registry):
    from tools.process_registry_wait import pattern_watch, timeout_result

    session = _running(registry, "proc_late", output="booting\n")
    watch = pattern_watch("READY")
    assert not watch.seen(session)
    session.append_output("READY\n")

    result = timeout_result(session, "booting\nREADY\n", 1, "", None, watch)

    assert result["status"] == "matched", result
