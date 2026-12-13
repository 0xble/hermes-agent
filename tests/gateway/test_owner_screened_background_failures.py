"""A failed background completion goes to its owning agent, which decides whether the user hears of it.

The gateway used to stamp a canned blocker on every failed completion and rewrite the owner's
deliberate ``NO_REPLY`` into it, so a stale exit 1 from an attempt the owner had already retried
reached the user as "I couldn't finish the follow-up because the background process exited with
code 1." These run the real turn (model stream, response shaping, stream delivery) on the wake the
producer builds, and assert what reaches the adapter.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.response_filters import display_kind_for_event, persisted_user_metadata_for_event
from gateway.run_notifications import _mark_internal_notification
from gateway.run_turn import _apply_failed_turn_response, _unexpected_silence_reply
from tests.agent.test_run_agent import _mock_response
from tests.gateway import test_folded_steer_silence_reprompt as folded

SESSION_KEY, _payloads = folded.SESSION_KEY, folded._payloads
harness = folded.harness  # the real turn: model stream, response shaping, stream delivery

ESCALATION = "The nightly sync is still failing after the retry. It needs a new API token from you."
STALE_FAILURE = "I couldn't finish the follow-up"


def _process(session_id, exit_code, *, reason="exited", output="synthetic output\n"):
    return {"type": "completion", "session_id": session_id, "session_key": SESSION_KEY,
            "platform": "telegram", "chat_type": "group", "chat_id": "-1001", "thread_id": "212659",
            "command": "synthetic-job", "exit_code": exit_code, "completion_reason": reason, "output": output}


def _delegation(retry_note=None):
    evt = {"type": "async_delegation", "delegation_id": "deleg_synthetic", "session_key": SESSION_KEY,
           "goal": "Synthetic delegated job", "status": "error",
           "results": [{"task_index": 0, "status": "error", "failure_reason": "overloaded"}]}
    if retry_note:
        evt["retry_note"] = retry_note
    return evt


def _wake(h, text, carrier):
    """The internal event the producer hands the session for ``carrier``."""
    metadata = {"notification_origin": "process_registry_synthetic"}
    text = h.runner._prepare_completion_message(_mark_internal_notification(text), carrier, h.event.source, metadata)
    return MessageEvent(text=text, source=h.event.source, message_id=None, internal=True, metadata=metadata)


async def _owner_turn(h, event, finals):
    """Run the owner's turn on ``event``; ``finals`` are its model replies in order."""
    h.event = event
    h.state.turn.event = event
    stages = iter(finals)

    def model(*args, **kwargs):
        response = _mock_response(content=next(stages), finish_reason="stop")
        if not kwargs.get("stream"):
            return response
        content = response.choices[0].message.content
        return iter([
            SimpleNamespace(choices=[SimpleNamespace(
                delta=SimpleNamespace(content=content, tool_calls=None), finish_reason=None)]),
            SimpleNamespace(choices=[SimpleNamespace(
                delta=SimpleNamespace(content=None, tool_calls=None), finish_reason="stop")]),
        ])

    h.agent.client.chat.completions.create.side_effect = model
    h.agent._interruptible_api_call = lambda kw: h.agent.client.chat.completions.create(**kw)
    kind = display_kind_for_event(event)
    result = await h.runner._run_agent(
        message=event.text, context_prompt="", history=[], source=event.source, session_id="silence-test",
        session_key=SESSION_KEY, run_generation=1, reply_expected=event.reply_expected, internal=event.internal,
        event_metadata=event.metadata, persist_user_display_metadata=persisted_user_metadata_for_event(event),
        persist_user_display_kind=kind, event_message_id=None, inbound_message_id=None)
    shaped = await h.runner._hmwa_shape_agent_response(
        result, event.source, history=[],
        session_entry=SimpleNamespace(session_id=result.get("session_id"), incognito=False), session_key=None,
        _quick_key=SESSION_KEY, run_generation=1, _run_start_session_id=result.get("session_id"),
        _platform_name="telegram", _msg_start_time=0.0, reply_expected=event.reply_expected,
        persist_user_display_kind=kind)
    return result, shaped


def _screened_wakes(h):
    """Every failed-completion wake shape the owner screens."""
    failed = _process("proc_synthetic_failed", 1)
    succeeded = _process("proc_synthetic_ok", 0)
    batch = [("t1", succeeded, None), ("t2", failed, None)]
    coalesced = h.runner._format_coalesced_process_completions(batch)
    return {
        "exit_1": _wake(h, "Background process proc_synthetic_failed exited with code 1.", failed),
        # The 2026-12-12 10:10 PM PT shape: a successful command and a delayed exit 1 from an earlier
        # attempt, coalesced into one wake after the owner's retry had already succeeded.
        "mixed_batch_failed_carrier": _wake(h, coalesced, failed),
        "mixed_batch_ok_carrier": _wake(h, coalesced, succeeded),
        "missing_result": _wake(h, "Background process proc_synthetic_gone stopped.",
                                _process("proc_synthetic_gone", None, reason="killed", output="")),
        "delegation_no_retry": _wake(h, "Delegated work failed.",
                                     _delegation("Hermes will not retry this (overloaded).")),
        "delegation_retry_scheduled": _wake(h, "Delegated work failed.", _delegation(
            "Hermes will retry this automatically at 22:40 (retry 1/3, overloaded).")),
        "delegation_unclassified": _wake(h, "Delegated work failed.", _delegation()),
    }


WAKES = ["exit_1", "mixed_batch_failed_carrier", "mixed_batch_ok_carrier", "missing_result",
         "delegation_no_retry", "delegation_retry_scheduled", "delegation_unclassified"]


@pytest.mark.asyncio
@pytest.mark.parametrize("wake", WAKES)
@pytest.mark.parametrize("marker", ["NO_REPLY", "[SILENT]"])
async def test_owner_silence_on_a_failed_completion_reaches_no_human(harness, wake, marker):
    h = harness
    event = _screened_wakes(h)[wake]
    result, shaped = await _owner_turn(h, event, [marker])
    assert h.agent.client.chat.completions.create.call_count == 1  # the owner saw the wake once
    owner_input = str(h.agent.client.chat.completions.create.call_args_list[0])
    assert event.text.split("\n", 1)[0][:40] in owner_input
    assert result["final_response"] == marker
    assert shaped[1] is True  # intentional silence: nothing is delivered
    assert not _payloads(h)
    assert "not NO_REPLY" not in event.text  # the owner is not told to override its own judgement


@pytest.mark.asyncio
@pytest.mark.parametrize("wake", ["exit_1", "mixed_batch_failed_carrier", "delegation_no_retry"])
async def test_owner_escalation_is_delivered_once_as_written(harness, wake):
    h = harness
    event = _screened_wakes(h)[wake]
    result, shaped = await _owner_turn(h, event, [ESCALATION])
    assert result["final_response"] == ESCALATION
    assert shaped[1] is False
    # One message: the streamed preview is sent once and finalized in place with the owner's words.
    assert len(h.adapter.sent) == 1
    final = (h.adapter.edits or h.adapter.sent)[-1]["content"]
    assert final == ESCALATION
    assert all(STALE_FAILURE not in p for p in _payloads(h))


@pytest.mark.parametrize("wake", WAKES)
def test_failed_screening_turn_shows_no_failed_turn_copy(harness, wake):
    """The owner's own turn failing (provider error) is retried internally, never shown."""
    event = _screened_wakes(harness)[wake]
    assert _apply_failed_turn_response(
        "", event, display_kind_for_event(event), agent_failed_early=True,
        is_context_overflow_failure=False, automatic_notice_allowed=True, notice="resend notice") == ""


@pytest.mark.asyncio
async def test_attended_turn_silence_still_gets_the_human_fallback(harness):
    """Control: a human message answered with a silence marker is not swallowed."""
    h = harness
    human = MessageEvent(text="did the sync finish?", source=h.event.source, message_id="human-1")
    _result, shaped = await _owner_turn(h, human, ["NO_REPLY", "NO_REPLY"])
    assert shaped[:2] == (_unexpected_silence_reply(), False)


def test_failed_completion_is_admitted_with_no_forced_reply_metadata(harness):
    for event in _screened_wakes(harness).values():
        assert not {"background_completion_blocker", "background_completion_blocker_key"} & set(event.metadata)
        assert not {"background_completion_blocker"} & set(persisted_user_metadata_for_event(event))


def _formatted_failed_wakes(h):
    """Failed wakes built by the real formatters, framed by PROCESS_NOTIFICATION_END."""
    from tools.process_registry_notifications import format_process_notification
    failed = _process("proc_synthetic_failed", 1)
    coalesced = h.runner._format_coalesced_process_completions(
        [("t1", _process("proc_synthetic_ok", 0), None), ("t2", failed, None)])
    return [_wake(h, format_process_notification(failed), failed), _wake(h, coalesced, failed)]


def test_screening_note_stays_inside_the_generated_boundary(harness):
    """Without structured provenance the wake is still all generated, and a human steer folded after
    it is the only human text."""
    from agent.prompt_builder import STEER_MARKER_CLOSE, STEER_MARKER_OPEN
    from agent.synthetic_prompt import human_prompt_text
    from gateway.run_notifications_completion import OWNER_SCREEN_NOTE

    steer = "also, how long did it take?"
    for event in _formatted_failed_wakes(harness):
        assert OWNER_SCREEN_NOTE in event.text
        assert human_prompt_text(event.text) is None
        merged = f"{event.text}\n\n{STEER_MARKER_OPEN}\n{steer}\n{STEER_MARKER_CLOSE}"
        assert human_prompt_text(merged) == steer


def test_busy_fold_keeps_one_footer_and_both_failures(harness):
    """Two failed wakes folded while busy keep each screening note and a single provenance footer."""
    from gateway.run_notifications import INTERNAL_NOTIFICATION_FOOTER
    from gateway.run_notifications_completion import OWNER_SCREEN_NOTE
    from gateway.session_automation import _fold_completion

    first, second = _formatted_failed_wakes(harness)
    waiting = {"request_id": "first", "payload": {"text": first.text}}
    _fold_completion(second, waiting, "second")
    assert second.text.count(INTERNAL_NOTIFICATION_FOOTER) == 1
    assert second.text.count(OWNER_SCREEN_NOTE) == 2
