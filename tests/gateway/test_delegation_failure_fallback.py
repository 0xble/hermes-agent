"""The fallback for a failed delegation is specific, collapsed per topic and cause, and silent when
Hermes will retry the work itself.

Six children of one topic failed on provider overload within hours and each wake posted the same
detail-free "the delegated work failed". The blocker still exists so a failure is never hidden.
"""
from types import SimpleNamespace

import pytest

from gateway import completion_failure_notice as notice
from gateway.config import Platform
from gateway.response_filters import completion_blocker_metadata, replace_completion_silence
from gateway.run_notifications import GatewayNotificationsMixin
from tests.gateway.test_background_process_notifications import _build_runner

GOAL = "Redesign the credential system storage layer so tokens rotate without downtime and audit stays intact"
TOPIC = "agent:main:telegram:group:-100:42"


@pytest.fixture(autouse=True)
def _fresh_throttle(monkeypatch):
    monkeypatch.setattr(notice, "_THROTTLE", notice.FallbackThrottle())


def _evt(n, *, reason="overloaded", status="error", retry_scheduled=None, topic=TOPIC):
    evt = {"type": "async_delegation", "delegation_id": f"deleg_{n}", "session_key": topic, "platform": "telegram",
           "chat_id": "-100", "thread_id": "42", "status": "failed", "goals": [GOAL], "is_batch": True,
           "results": [{"task_index": 0, "status": status, "failure_reason": reason,
                        "error": "HTTP 503: model overloaded (prose that must never pick the cause)"}]}
    if retry_scheduled is not None:
        evt["retry_scheduled"] = retry_scheduled
    return evt


def _wake(runner, evt):
    """What the user sees for one failed-delegation wake whose parent answered NO_REPLY."""
    source = SimpleNamespace(platform=Platform.TELEGRAM)
    metadata = {}
    runner._prepare_completion_message("text", evt, source, metadata)
    event = SimpleNamespace(internal=True, metadata=metadata)
    result = replace_completion_silence({"final_response": "NO_REPLY"}, completion_blocker_metadata(event))
    return None if result["final_response"] == "NO_REPLY" else result["final_response"]


def _shown(runner, evt) -> str:
    message = _wake(runner, evt)
    assert message is not None
    return message


@pytest.fixture
def runner(monkeypatch, tmp_path):
    return _build_runner(monkeypatch, tmp_path, "all")


def test_six_exhaustion_failures_with_retry_queued_post_nothing(runner):
    assert [_wake(runner, _evt(n, retry_scheduled=True)) for n in range(6)] == [None] * 6


def test_six_exhaustion_failures_without_retry_post_one_specific_message(runner):
    shown = [m for m in (_wake(runner, _evt(n, retry_scheduled=False)) for n in range(6)) if m]
    assert len(shown) == 1
    assert shown[0] == ('I couldn\'t finish the follow-up: delegated work "Redesign the credential system storage '
                        'layer so tokens…" failed because the provider was overloaded.')
    assert "503" not in shown[0] and "prose" not in shown[0]


def test_non_recoverable_failure_posts_one_specific_blocker(runner):
    msg = _shown(runner, _evt(1, reason="", status="error", retry_scheduled=False))
    assert msg.startswith('I couldn\'t finish the follow-up: delegated work "Redesign the credential')
    assert msg.endswith("crashed.")


def test_cause_comes_from_typed_fields_not_prose(runner):
    assert "rate limit" in _shown(runner, _evt(1, reason="rate_limit"))
    assert "timed out" in _shown(runner, _evt(2, reason="", status="timeout"))
    assert "content policy" in _shown(runner, _evt(3, reason="content_policy_blocked"))


def test_a_new_cause_in_the_same_topic_is_not_collapsed(runner):
    assert _wake(runner, _evt(1, reason="overloaded"))
    assert _wake(runner, _evt(2, reason="overloaded")) is None
    assert "crashed" in _shown(runner, _evt(3, reason="", status="error"))


def test_other_topics_are_not_collapsed(runner):
    assert _wake(runner, _evt(1))
    assert _wake(runner, _evt(2, topic="agent:main:telegram:group:-100:99"))


def test_the_next_report_after_the_window_counts_the_merged_failures():
    throttle, hour = notice.FallbackThrottle(window_s=3600), 3600.0
    assert throttle.decide("t", "c", "d1", now=0) == (True, 0)
    assert [throttle.decide("t", "c", f"d{n}", now=n * 600) for n in (2, 3, 4)] == [(False, 0)] * 3
    assert throttle.decide("t", "c", "d5", now=hour + 1) == (True, 3)


def test_a_redelivered_wake_for_the_same_delegation_decides_the_same(runner):
    first = _wake(runner, _evt(1))
    assert first and _wake(runner, _evt(1)) == first  # restart spool or delivery retry
    assert _wake(runner, _evt(2)) is None


def test_multi_child_failure_names_the_first_and_counts_the_rest(runner):
    evt = _evt(1)
    evt["goals"] = ["Alpha job", "Beta job"]
    evt["results"] = [{"task_index": 1, "status": "error", "failure_reason": "overloaded"},
                      {"task_index": 0, "status": "error", "failure_reason": "overloaded"}]
    assert _wake(runner, evt) == ('I couldn\'t finish the follow-up: delegated work "Beta job" (and 1 more) '
                                  'failed because the provider was overloaded.')


def test_a_real_reply_is_never_replaced(runner):
    source = SimpleNamespace(platform=Platform.TELEGRAM)
    metadata = {}
    runner._prepare_completion_message("text", _evt(1), source, metadata)
    reply = {"final_response": "Switched to another model and re-dispatched."}
    assert replace_completion_silence(reply, metadata) == reply
    assert isinstance(runner, GatewayNotificationsMixin)


@pytest.mark.parametrize("state,cut,expected", [
    ("scheduled", None, True), ("scheduled", "gateway_restart", False),
    ("terminal", None, False), ("none", None, False)])
def test_retry_will_run_only_for_a_plan_hermes_executes(state, cut, expected, monkeypatch):
    from tools import delegation_resume
    monkeypatch.setattr(delegation_resume, "is_trusted_restart_cut", lambda reason: reason == "gateway_restart")
    assert delegation_resume.retry_will_run({"retry_state": state, "cut_reason": cut}) is expected
    assert delegation_resume.retry_will_run(None) is False


def test_a_child_waiting_to_resume_is_not_a_failure(runner):
    evt = _evt(1)
    evt["goals"] = ["Alpha job", "Beta job"]
    evt["results"] = [{"task_index": 0, "status": "waiting_to_resume"},
                      {"task_index": 1, "status": "error", "failure_reason": "overloaded"}]
    assert _wake(runner, evt) == ('I couldn\'t finish the follow-up: delegated work "Beta job" '
                                  'failed because the provider was overloaded.')
    assert notice.delegation_failure({**evt, "status": "completed",
                                      "results": [{"task_index": 0, "status": "completed"},
                                                  {"task_index": 1, "status": "waiting_to_resume"}]}) is None


def test_a_scalar_completion_carries_its_typed_failure_reason():
    from agent.subagents.background import completion_event
    record = {"delegation_id": "deleg_s", "goal": GOAL, "dispatched_at": 1.0, "completed_at": 2.0}
    evt, _, _ = completion_event(record, {"status": "error", "error": "429", "failure_reason": "rate_limit"}, "failed")
    failure = notice.delegation_failure(evt)
    assert failure is not None and failure.cause == "hit a provider rate limit"
