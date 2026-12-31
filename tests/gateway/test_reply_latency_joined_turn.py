"""A human message steered or redirected into a running turn is paired with that turn's reply.

Before, a typed message folded into a loop wake or other machine turn logged ``received`` and
nothing else: the turn's deliveries carried the opener's receipt (none for a machine opener), so
reply-latency cohorts silently dropped the case instead of counting its real wait.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from gateway.platforms.event import MessageEvent
from gateway.reply_latency import (
    bind_agent_start, join_running_turn, record_final_reply, record_first_reply, record_received,
)
from tests.gateway import test_folded_steer_silence_reprompt as folded
from tests.gateway.test_folded_steer_silence_reprompt import ANSWER, SESSION_KEY, TYPED_TEXT, _run
from tests.gateway.test_reply_latency_logs import sink_records


harness = folded.harness


def _rows(message_id):
    return [row for row in sink_records() if row.get("message_id") == message_id]


def _events(message_id):
    return [row["event"] for row in _rows(message_id)]


def _stamp(message_id, event):
    return [row["timestamp"] for row in _rows(message_id) if row["event"] == event]


def _confirmed(stamp=None):
    raw = {"reply_latency_confirmed_at": stamp} if stamp is not None else None
    return SimpleNamespace(success=True, deferred=False, raw_response=raw)


def _bind(h, event):
    # Mirrors the inbound admission boundary, which keeps the bound receipt on the turn.
    h.state.turn.reply_receipt = bind_agent_start(event)
    return h.state.turn.reply_receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["steer", "redirect"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_human_folded_into_machine_turn_gets_its_reply_recorded(harness, mode, streaming):
    h = harness
    h.runner.config.streaming.enabled = streaming
    h.event.internal = True  # a loop wake or other machine opener has no receipt of its own
    h.event.text = "Loop wake: check the outstanding work."
    incoming = MessageEvent(text=TYPED_TEXT, source=h.event.source, message_id="462", user_id="12345")
    record_received(incoming)
    carrier = _bind(h, h.event)
    assert carrier.carrier
    folded_in = False

    def fold_during_tool():
        nonlocal folded_in
        if folded_in:
            return
        folded_in = True
        if mode == "redirect":
            assert h.runner._redirect_active_turn(h.agent, incoming.text, SESSION_KEY, incoming)
        else:
            assert h.runner._steer_running_agent(h.agent, incoming.text)
            assert h.runner._fold_into_running_turn(h.agent, SESSION_KEY, incoming) is h.state.turn

    h.tool_hook = fold_during_tool
    result = await _run(h, [ANSWER], typed=False)
    assert folded_in and result["final_response"] == ANSWER
    if not streaming:
        # Without streaming, the outer handler's final send (bracketed against the opener) is the reply.
        await h.adapter.send_final_ledgered(h.event, SESSION_KEY, ANSWER, {}, reply_to=None)

    events = _events("462")
    assert events[:2] == ["received", "agent_start"], events
    assert [row.get("start_kind") for row in _rows("462") if row["event"] == "agent_start"] == ["joined_turn"]
    assert events.count("first_reply") == 1, events
    assert _stamp("462", "final_delivery"), events
    assert min(_stamp("462", "final_delivery")) >= _stamp("462", "first_reply")[0] >= _stamp("462", "agent_start")[0]
    assert not _rows("relay-1")  # the machine opener itself is never logged


@pytest.mark.asyncio
async def test_human_folded_into_human_turn_pairs_both_without_repeats(harness):
    h = harness
    h.runner.config.streaming.enabled = False
    h.event.reply_expected = None
    h.event.text = "first question"
    h.event.user_id = "12345"
    incoming = MessageEvent(text=TYPED_TEXT, source=h.event.source, message_id="463", user_id="12345")
    record_received(h.event)
    record_received(incoming)
    _bind(h, h.event)

    def fold_twice():
        # The steer seam may report delivery more than once; the input joins only once.
        assert h.runner._steer_running_agent(h.agent, incoming.text)
        h.runner._fold_into_running_turn(h.agent, SESSION_KEY, incoming)
        h.runner._fold_into_running_turn(h.agent, SESSION_KEY, incoming)
        h.tool_hook = None

    h.tool_hook = fold_twice
    await _run(h, [ANSWER], typed=False)
    await h.adapter.send_final_ledgered(h.event, SESSION_KEY, ANSWER, {}, reply_to=None)

    for message_id in ("relay-1", "463"):
        events = _events(message_id)
        assert events.count("agent_start") == 1, (message_id, events)
        assert events.count("first_reply") == 1, (message_id, events)
        assert "final_delivery" in events, (message_id, events)


def test_fold_after_ownership_change_does_not_join(harness):
    h = harness
    h.event.internal = True
    incoming = MessageEvent(text=TYPED_TEXT, source=h.event.source, message_id="464", user_id="12345")
    record_received(incoming)
    carrier = _bind(h, h.event)
    h.state.turn.agent = object()  # a newer turn owns the slot
    assert h.runner._fold_into_running_turn(h.agent, SESSION_KEY, incoming) is None
    assert carrier.joined == [] and _events("464") == ["received"]


def test_delivery_confirmed_before_the_join_never_answers_it(harness):
    h = harness
    h.event.internal = True
    incoming = MessageEvent(text=TYPED_TEXT, source=h.event.source, message_id="465", user_id="12345")
    record_received(incoming)
    carrier = _bind(h, h.event)
    record_first_reply(carrier, "Working on the loop.", _confirmed())
    join_running_turn(carrier, incoming)
    joined_at = incoming._reply_latency_receipt.joined_at
    # Bookkeeping for a send the transport confirmed before the join, processed after it.
    record_final_reply(carrier, "Loop done.", _confirmed(joined_at - 1.0))
    assert _events("465") == ["received", "agent_start"]

    record_final_reply(carrier, ANSWER, _confirmed(joined_at + 1.0))
    assert _stamp("465", "first_reply") == [joined_at + 1.0]
    assert _stamp("465", "final_delivery") == [joined_at + 1.0]
    assert not _rows("relay-1")


def test_machine_carrier_is_never_persisted_for_recovery(harness):
    from gateway.reply_latency import delivery_scope, pending_reply_identity

    h = harness
    h.event.internal = True
    carrier = _bind(h, h.event)
    payload = {"chat_id": h.event.source.chat_id, "thread_id": h.event.source.thread_id, "content": ANSWER}
    with delivery_scope(carrier, "text_send"):
        assert pending_reply_identity("send", payload) is None


@pytest.mark.asyncio
async def test_fold_into_drained_machine_followup_reaches_the_outer_send(monkeypatch, tmp_path):
    from tests.gateway.test_queued_followup_processing_hooks import (
        SESSION_KEY as QUEUE_KEY, HookRecordingAdapter, _TwoTurnAgent, _install_fake_agent, _make_runner, _source,
    )

    head = MessageEvent(text="loop wake", source=_source(), message_id="wake", internal=True)
    followup = MessageEvent(text="completion", source=_source(), message_id="completion", internal=True)
    incoming = MessageEvent(text=TYPED_TEXT, source=_source(), message_id="466", user_id="human")
    adapter = HookRecordingAdapter()
    runner = _make_runner(adapter)
    contexts = []

    class FoldingAgent(_TwoTurnAgent):
        calls = []

        def run_conversation(self, *args, **kwargs):
            result = super().run_conversation(*args, **kwargs)
            turn = runner._session_state(QUEUE_KEY).turn
            # The agent is published to the turn asynchronously; a steer can only fold after that.
            deadline = time.monotonic() + 5
            while turn.ctx is None or turn.ctx in contexts:
                assert time.monotonic() < deadline, "turn context was never published"
                time.sleep(0.01)
            contexts.append(turn.ctx)
            if len(self.calls) == 1:
                adapter._pending_messages[QUEUE_KEY] = followup
            else:  # the person's steer lands while the drained follow-up runs
                assert runner._fold_into_running_turn(turn.agent, QUEUE_KEY, incoming) is turn
                # A folded human input stamps the follow-up's own terminal inbound id.
                assert turn.ctx.terminal_reply_metadata
            return result

    _install_fake_agent(monkeypatch, tmp_path, FoldingAgent)
    record_received(incoming)
    turn = runner._session_state(QUEUE_KEY).turn
    turn.event = head
    turn.reply_receipt = bind_agent_start(head)
    result = await runner._run_agent(message=head.text, context_prompt="", history=[], source=_source(),
                                     session_id="joined-followup", session_key=QUEUE_KEY)
    assert FoldingAgent.calls == ["loop wake", "completion"]
    terminal = result["queued_terminal_reply_receipt"]
    assert terminal is followup._reply_latency_receipt and terminal.carrier
    assert terminal.joined == [incoming._reply_latency_receipt]

    # The outer handler hands the terminal receipt to the final send it brackets against the head.
    head._terminal_reply_latency_receipt = terminal
    await adapter.send_final_ledgered(head, QUEUE_KEY, result["final_response"], {}, reply_to=None)
    events = _events("466")
    assert events.count("first_reply") == 1 and "final_delivery" in events, events
