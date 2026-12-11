"""No turn waits for a permit before its model call (Kanban t_a34359e3, decided 2026-12-10).

Overload is handled by the shared retry budget, retry and failover. A Kanban worker, a subagent and a
cron turn each call the model once, at once, with no admission wait.
"""
import pytest

from tests.agent.test_noninteractive_fallback_retry import _agent, _drive, _ok


@pytest.mark.parametrize("platform", ["cron", "subagent", "batch", "telegram"])
def test_a_turn_calls_its_model_at_once(platform):
    result, calls, sleeps = _drive(_agent(platform), lambda route, _now: _ok("done"))
    assert result["final_response"] == "done"
    assert len(calls) == 1 and sleeps == []


def test_a_kanban_worker_calls_its_model_at_once(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_example")
    result, calls, sleeps = _drive(_agent("cron"), lambda route, _now: _ok("done"))
    assert result["final_response"] == "done"
    assert calls and sleeps == []  # a worker's stop-loop nudge adds calls, never a wait
