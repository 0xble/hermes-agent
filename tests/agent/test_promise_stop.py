"""A messaging reply that promises a later update must leave something that will wake the agent."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent import turn_stop_gates
from gateway.session_context import clear_session_vars, set_session_vars

# Verbatim Everguide Slack reply that lapsed on 2026-12-03: the turn ended, nothing was scheduled.
IO_DEC3_PROMISE = (
    "I'm checking what the No-Show workflow would send Joe and the other link-less contacts, and why "
    "the 6 'success' contacts aren't in Demio. I'll post both answers here."
)


def _agent():
    return SimpleNamespace(
        platform="slack", session_id="s", _emit_interim_assistant_message=MagicMock(),
        _flush_messages_to_session_db=MagicMock(), _emit_diagnostic_status=MagicMock(),
        _interim_content_was_streamed=lambda text: False, _turn_file_mutation_paths=set(),
    )


def _turn(*tool_rounds):
    messages: list[dict] = [{"role": "user", "content": "can you check the no-show workflow for Joe?"}]
    for i, (name, args, result) in enumerate(tool_rounds):
        messages.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
        messages.append({"role": "tool", "name": name, "tool_call_id": f"c{i}", "content": json.dumps(result)})
    return messages


def _gate(agent, messages, text):
    return turn_stop_gates.apply_stop_gates(
        agent, {"role": "assistant", "content": text}, final_response=text, messages=messages,
        conversation_history=[], pending_verification_response=None,
        pending_verification_response_previewed=False,
    )


@pytest.fixture(autouse=True)
def _slack_session(monkeypatch):
    monkeypatch.setattr(turn_stop_gates, "_late_lsp_verdicts", lambda agent: None)
    monkeypatch.setattr(turn_stop_gates, "_verify_on_stop_nudge", lambda agent: None)
    monkeypatch.setattr(turn_stop_gates, "_kanban_stop_nudge", lambda agent, messages: None)
    monkeypatch.delenv("HERMES_PLATFORM", raising=False)
    tokens = set_session_vars(platform="slack", chat_id="C0BN2V5734G", thread_id="1796344660.411659")
    yield
    clear_session_vars(tokens)


def test_unbacked_followup_promise_is_held_once_then_released():
    agent, messages = _agent(), _turn(("terminal", {"command": "ghl workflows"}, {"output": "ok", "exit_code": 0}))
    held = _gate(agent, messages, IO_DEC3_PROMISE)
    assert held.continue_turn and held.final_response is None
    assert held.pending_verification_response == IO_DEC3_PROMISE
    assert messages[-1]["_promise_stop_synthetic"] and "NOT sent" in messages[-1]["content"]
    agent._emit_interim_assistant_message.assert_not_called()  # the promise never reaches the thread
    # Bounded: a second identical stop is let through rather than looping.
    assert not _gate(agent, messages, IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("handle", [
    ("delegate_task", {"goal": "check no-show"}, {"status": "dispatched", "mode": "background", "count": 1}),
    ("tool_call", {"name": "cronjob_manage", "arguments": {"action": "create", "schedule": "15m"}},
     {"success": True, "job_id": "j1"}),
    ("terminal", {"command": "sleep 60", "background": True}, {"session_id": "p1", "notify_on_complete": True}),
])
def test_promise_backed_by_a_wake_handle_or_without_a_promise_passes(handle):
    assert not _gate(_agent(), _turn(handle), IO_DEC3_PROMISE).continue_turn
    # Ordinary replies are untouched even when the turn did nothing in the background.
    assert not _gate(_agent(), _turn(), "Joe's link is missing because the form never fired.").continue_turn
    # A failed scheduling call is not a handle.
    failed = ("tool_call", {"name": "cronjob_manage", "arguments": {"action": "create"}}, {"error": "denied"})
    assert _gate(_agent(), _turn(failed), IO_DEC3_PROMISE).continue_turn
