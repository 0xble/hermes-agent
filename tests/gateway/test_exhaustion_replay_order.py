"""A request whose turn exhausted the context is not re-run behind follow-ups the reset re-homed onto
the fresh session: it would answer out of order (#137565 review). Real GatewayRunner, DiscordAdapter
and SessionAuthority over SQLite; the turn is a stand-in."""
import pytest

from gateway.session_results import execution_result
from session_rules.turns import STEER_DISPLAY_KIND
from tests.gateway import test_native_fifo_context_exhaustion as fifo

_admit = fifo._admit
native_fifo = fifo.native  # the shared real-authority fixture, registered here under its own name


@pytest.mark.asyncio
async def test_exhausted_request_is_not_rerun_behind_rehomed_follow_ups(native_fifo, monkeypatch):
    native = native_fifo
    runner, authority, adapter = native.runner, native.authority, native.adapter
    admitted = [await _admit(native, text) for text in ("A", "B")]
    authority.native_waiters.add(admitted[0][1].admission_id)  # an adapter task awaits A's reply
    executed, queued_after_reset = [], []

    async def turn(event, source, session_key, run_generation):
        entry = runner.session_store.lookup_by_session_key(session_key)
        executed.append(event.text)
        captured = execution_result.get()
        if event.text == "A" and executed.count("A") == 1:
            result = {"failed": True, "compression_exhausted": True, "messages": []}
            captured["result"] = result
            await runner._hmwa_compression_exhaustion_reset(result, "copy", entry, session_key, source, event=event)
            queued_after_reset.append(adapter._pending_messages.get(session_key))
        else:
            captured["result"] = {"final_response": "reply", "messages": []}
        return "reply"

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    await authority._drain(admitted[0][1].ref)
    # B was re-homed onto the fresh session; A going back in the head slot would run behind it.
    assert queued_after_reset == [None], "the exhausted request was queued behind a re-homed follow-up"
    # Keep-context exhaustion does not rotate the session or park the exhausted request.
    assert executed == ["A", "B"], executed


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["tool", "function"], ids=["tool-result", "legacy-function"])
@pytest.mark.parametrize("offset,shape", [
    (10, "plain"), (10, "anchored"), (2, "anchored"), (10, "rewritten"), (2, "rewritten"),
    (3, "timeout"), (0, "followup"),
])
async def test_compacted_tool_evidence_blocks_exhaustion_replay(native_fifo, monkeypatch, role, offset, shape):
    """A stale pre-compression history_offset must not hide a completed tool from the replay guard.

    Compression can leave fewer messages than the original history_offset. A calendar tool may
    already have booked the appointment, so replaying this request would book it twice.
    """
    native = native_fifo
    runner, authority, adapter = native.runner, native.authority, native.adapter
    _event, admission = await _admit(native, "book the appointment")
    authority.native_waiters.add(admission.admission_id)  # an adapter task awaits the reply
    queued_after_reset = []

    async def turn(event, source, session_key, run_generation):
        entry = runner.session_store.lookup_by_session_key(session_key)
        # A stale offset can overshoot the transcript or land on a correction after the tool.
        result = {
            "failed": True, "compression_exhausted": True, "history_offset": offset,
            "messages": [
                {"role": "user", "content": event.text},
                {"role": role, "name": "calendar_create", "content": "appointment booked"},
            ],
        }
        if shape == "followup":
            result["messages"].append({"role": "user", "content": "next task"})
            result["current_turn_user_idx"] = 2
        elif shape != "plain":
            result["messages"].append({"role": "user", "display_kind": STEER_DISPLAY_KIND, "content": "notify me"})
            if shape == "anchored":
                result["current_turn_user_idx"] = 0
            else:
                result["messages"][0]["content"] = "summary with rewritten request"
            if shape == "timeout":
                result.update(turn_exit_reason="context_compression_timeout", api_calls=1)
        execution_result.get()["result"] = result
        await runner._hmwa_compression_exhaustion_reset(
            result, "copy", entry, session_key, source, event=event,
        )
        queued_after_reset.append(adapter._pending_messages.get(session_key))
        return "copy"

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    await authority._drain(admission.ref)
    assert queued_after_reset == [None], "a finished calendar action must not be replayed"


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_user", [True, False], ids=["user-kept", "user-compacted-away"])
async def test_compacted_assistant_tool_call_blocks_exhaustion_replay(native_fifo, monkeypatch, keep_user):
    """The review's shape: [user, assistant(tool_calls), tool] after compression, history_offset=12.
    With the user row compacted away the turn cannot be bounded, so it is not replayed either."""
    native = native_fifo
    runner, authority, adapter = native.runner, native.authority, native.adapter
    _event, admission = await _admit(native, "book the appointment")
    authority.native_waiters.add(admission.admission_id)  # an adapter task awaits the reply
    queued_after_reset = []

    async def turn(event, source, session_key, run_generation):
        entry = runner.session_store.lookup_by_session_key(session_key)
        call = {"id": "c1", "type": "function", "function": {"name": "calendar_create", "arguments": "{}"}}
        result = {
            "failed": True, "compression_exhausted": True, "history_offset": 12,
            "messages": [
                *([{"role": "user", "content": event.text}] if keep_user else []),
                {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "c1", "content": "appointment booked"},
            ],
        }
        execution_result.get()["result"] = result
        await runner._hmwa_compression_exhaustion_reset(result, "copy", entry, session_key, source, event=event)
        queued_after_reset.append(adapter._pending_messages.get(session_key))
        return "copy"

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    await authority._drain(admission.ref)
    assert queued_after_reset == [None], "a finished calendar action must not be replayed"


@pytest.mark.asyncio
@pytest.mark.parametrize("live_waiter,terminal", [
    (True, {}), (False, {}), (True, {"queued_terminal_inbound_id": "next"}), (True, {"queued_terminal_inbound_id": None}),
], ids=["adapter-task-awaits", "relay-or-recovered", "queued", "queued-without-id"])
@pytest.mark.parametrize("preflight", [False, True])
async def test_exhausted_request_is_parked_only_where_an_adapter_task_drains_it(
    native_fifo, monkeypatch, live_waiter, terminal, preflight,
):
    """The retry goes in the adapter's pending slot, which only the adapter task awaiting the native
    waiter drains after the turn. A relay or restart-recovered row has no such task: a retry parked
    there would sit until some unrelated later turn. A queued follow-up cannot use the opening event."""
    native = native_fifo
    runner, authority, adapter = native.runner, native.authority, native.adapter
    _event, admission = await _admit(native, "plan my week")
    if live_waiter:
        authority.native_waiters.add(admission.admission_id)
    queued_after_reset = []

    async def turn(event, source, session_key, run_generation):
        entry = runner.session_store.lookup_by_session_key(session_key)
        result = {"failed": True, "compression_exhausted": True, "messages": [], **terminal}
        if preflight:
            # Compression failed before this request was appended. Only the prior turn acted.
            result.update(turn_exit_reason="context_compression_timeout", api_calls=0, history_offset=2,
                          messages=[{"role": "tool", "content": "old result"}, {"role": "assistant", "content": "done"}])
        execution_result.get()["result"] = result
        await runner._hmwa_compression_exhaustion_reset(result, "copy", entry, session_key, source, event=event)
        queued_after_reset.append(adapter._pending_messages.get(session_key))
        return "copy"

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    await authority._drain(admission.ref)
    parked = queued_after_reset[0]
    # Keep-context exhaustion leaves no adapter-owned retry parked for a later drain.
    assert parked is None, parked


@pytest.mark.asyncio
@pytest.mark.parametrize(("messages", "offset", "drains", "expected_replays"), [
    ([{"role": "user"}, {"role": "tool", "content": "done"}], 12, True, 0),
    ([{"role": "user"}, {"role": "assistant", "tool_calls": [{"id": "c1"}]}], 10, True, 0),
    ([{"role": "function", "content": "done"}], 7, True, 0),
    ([], 12, True, 0),
    ([], 0, False, 0),
    # A stale offset can hide a tool. Only a proven current-turn anchor excludes it.
    ([{"role": "tool"}, {"role": "user"}], 1, True, 0),
    ([{"role": "tool"}, {"role": "user", "content": "book the appointment"}], 1, True, 1),
])
async def test_telegram_replay_needs_a_safe_turn_and_a_waiting_adapter(messages, offset, drains, expected_replays):
    """Exercise Telegram's reset branch. Other transports keep the exhausted conversation."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run_turn_persistence import GatewayTurnPersistenceMixin
    from gateway.session import SessionSource
    from gateway.session_ingress import executing_admission

    runner = GatewayTurnPersistenceMixin()
    fresh = SimpleNamespace(session_id="fresh")
    runner._hmwa_rotate_exhausted_session = AsyncMock(return_value=fresh)
    runner._pending_event_audio_paths = Mock(return_value=[])
    runner._hmwa_fresh_session_has_pending_input = Mock(return_value=False)
    runner._delivery_adapter_for = Mock(return_value=SimpleNamespace(_pending_messages={}))
    runner._session_state = Mock(return_value=SimpleNamespace(persistent=SimpleNamespace(exhaustion_replayed=None)))
    runner._requeue_event_at_front = Mock()
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", user_id="42")
    event = MessageEvent(text="book the appointment", source=source, message_id="7")
    event._adapter_drains_after = drains
    result = {"compression_exhausted": True, "history_offset": offset, "messages": messages}
    if messages and messages[-1].get("content") == event.text:
        result["current_turn_user_idx"] = len(messages) - 1
    token = executing_admission.set(("old", "admission"))
    try:
        _, entry = await runner._hmwa_compression_exhaustion_reset(
            result, "failed", SimpleNamespace(session_id="old"), "route", source, event=event)
        assert entry is fresh
        assert runner._requeue_event_at_front.call_count == expected_replays
        runner._hmwa_replay_exhausted_request(event, result, fresh, "route", source)
        assert runner._requeue_event_at_front.call_count == expected_replays
    finally:
        executing_admission.reset(token)
