"""Host-wide retry budget: a spent endpoint bucket refuses retries (Kanban t_3c9df2ce, gRPC A6).

During the 2026-12-04/05 proxy outages every gateway session and kanban worker retried the same
overloaded endpoint 2-3 times per turn, multiplying load. The budget is one token bucket per
endpoint shared by every process on the host: failed retries drain it, successes refill it, and
once it is at or under half full no turn retries that endpoint. It fails over or stops instead.
"""
import json
import multiprocessing
from types import SimpleNamespace

import pytest

from agent import retry_budget
from agent.error_classifier import FailoverReason
from agent.retry_budget import MAX_TOKENS, THRESHOLD, TOKEN_RATIO, record_outcome, retry_allowed

_KEY = "http://127.0.0.1:8317/v1"


def _drain(key=_KEY, count=None):
    for _ in range(count if count is not None else int(MAX_TOKENS - THRESHOLD)):
        record_outcome(key, failed=True)


def test_a_fresh_endpoint_allows_retries():
    assert retry_allowed(_KEY)


def test_retries_are_refused_once_the_budget_is_exhausted():
    _drain(count=int(MAX_TOKENS - THRESHOLD) - 1)
    assert retry_allowed(_KEY)
    record_outcome(_KEY, failed=True)
    assert not retry_allowed(_KEY)
    # Another endpoint keeps its own budget.
    assert retry_allowed("http://127.0.0.1:8318/v1")


def test_successes_refill_the_budget_until_retries_resume():
    _drain()
    assert not retry_allowed(_KEY)
    for _ in range(int(1 / TOKEN_RATIO)):
        record_outcome(_KEY, failed=False)
    assert retry_allowed(_KEY)


def test_an_idle_record_reads_as_full(monkeypatch):
    _drain()
    later = retry_budget.time.time() + retry_budget.IDLE_RESET_S + 1
    monkeypatch.setattr(retry_budget.time, "time", lambda: later)
    assert retry_allowed(_KEY)


def test_an_unreadable_state_file_fails_open():
    _drain()
    retry_budget._state_path().write_text("{not json", encoding="utf-8")
    assert retry_allowed(_KEY)


def test_a_non_finite_record_fails_open():
    _drain()
    retry_budget._state_path().write_text(
        json.dumps({_KEY: {"tokens": float("nan"), "updated_at": retry_budget.time.time()}}), encoding="utf-8",
    )
    assert retry_allowed(_KEY)
    assert record_outcome(_KEY, failed=True) == pytest.approx(MAX_TOKENS - 1)


def test_the_endpoint_key_never_carries_credentials():
    agent = SimpleNamespace(base_url="https://user:s3cret@api.example.com/v1/?api_key=s3cret#frag", provider="custom")
    assert retry_budget.endpoint_key(agent) == "https://api.example.com/v1"


def _drain_in_child(home, count):
    import os
    os.environ["HERMES_HOME"] = home
    from agent.retry_budget import record_outcome as record
    for _ in range(count):
        record(_KEY, failed=True)


def test_the_budget_is_shared_across_processes(tmp_path):
    """Gateway sessions and kanban workers run in separate processes on one host."""
    import os
    home = os.environ["HERMES_HOME"]
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_drain_in_child, args=(home, 25)) for _ in range(2)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(60)
        assert proc.exitcode == 0
    state = json.loads(retry_budget._state_path().read_text(encoding="utf-8"))
    assert state[_KEY]["tokens"] == pytest.approx(MAX_TOKENS - 50)
    assert not retry_allowed(_KEY)


def test_one_unattended_window_cannot_spend_the_budget_alone():
    """A single cron/subagent turn's same-provider window (~10 failed retries) leaves room."""
    _drain(count=12)
    assert retry_allowed(_KEY)


@pytest.mark.parametrize("reason", [
    FailoverReason.billing, FailoverReason.auth, FailoverReason.format_error, FailoverReason.context_overflow,
])
def test_client_auth_and_quota_errors_never_touch_the_budget(reason):
    agent = SimpleNamespace(base_url=_KEY, provider="custom")
    for retry_count in range(2, 30):
        retry_budget.record_failed_attempt(agent, SimpleNamespace(reason=reason), retry_count=retry_count)
    assert retry_allowed(_KEY)
    assert not retry_budget._state_path().exists()


def test_a_failed_first_attempt_is_free():
    agent = SimpleNamespace(base_url=_KEY, provider="custom")
    for _ in range(30):
        retry_budget.record_failed_attempt(agent, SimpleNamespace(reason=FailoverReason.overloaded), retry_count=1)
    assert retry_allowed(_KEY)


# --- the real retry loop ------------------------------------------------------------------------

def _overloaded_turn(*, budget_spent):
    from tests.agent.test_error_class_retry_waits import _drive_overloaded_primary, _gateway_agent

    if budget_spent:
        _drain("http://127.0.0.1:8317/v1")
    agent = _gateway_agent(model_pinned=True)
    assert agent._fallback_chain == []
    return _drive_overloaded_primary(agent)


def test_a_spent_budget_refuses_the_turns_retries():
    """With the endpoint's budget spent by other sessions, an overloaded turn makes its one first
    attempt and stops instead of retrying; with budget left the same turn retries."""
    _result, routes, sleeps = _overloaded_turn(budget_spent=False)
    assert len(routes) > 1 and sleeps

    _result, routes, sleeps = _overloaded_turn(budget_spent=True)
    assert routes == ["gpt-6.2-sol"]
    assert sleeps == []


def test_a_spent_budget_keeps_the_fallback_order():
    """The budget only stops same-route retries: the configured fallback still serves the turn."""
    from tests.agent.test_error_class_retry_waits import _drive_overloaded_primary, _gateway_agent

    _drain("http://127.0.0.1:8317/v1")
    result, routes, sleeps = _drive_overloaded_primary(_gateway_agent(model_pinned=False))
    assert result["final_response"] == "served by fallback"
    assert routes == ["gpt-6.2-sol", "claude-opus-5-5"]
    assert sleeps == []


def test_a_spent_budget_ends_an_unattended_window_early():
    """Cron and subagent turns normally hold a failing provider for a 180 s window before the
    fallback. When the host-wide budget is already spent, that hold is exactly the storm the
    budget exists to stop: the turn moves to its fallback after one attempt."""
    from tests.agent.test_noninteractive_fallback_retry import (
        FALLBACK, PRIMARY, _BASE, _agent, _drive, _primary_down_fallback_up, _unavailable,
    )

    _drain(_BASE.rstrip("/"))
    result, calls, sleeps = _drive(_agent("subagent"), _primary_down_fallback_up(_unavailable))
    assert result["final_response"] == "served by fallback"
    assert [route for route, _ in calls] == [PRIMARY, FALLBACK]
    assert sleeps == []
