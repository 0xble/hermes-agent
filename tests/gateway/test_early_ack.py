"""A person's turn that shows nothing for 30 s gets one short acknowledgement; nothing else does."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import early_ack
from gateway import run as gateway_run
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent
from gateway.reply_latency import (
    current_receipt, delivery_scope, record_first_reply, record_received,
)
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source


class Clock:
    """Stands in for the 30 s wait: the deadline passes only when a test says so."""

    def __init__(self):
        self.deadline_passed = asyncio.Event()
        self.deadlines = []
        self.waiters = []

    async def wait(self, delay):
        self.deadlines.append(delay)
        self.waiters.append(asyncio.current_task())
        await self.deadline_passed.wait()

    async def pass_deadline(self):
        """Let 30 s pass and wait for the acknowledgement decision while the turn is still running."""
        self.deadline_passed.set()
        if self.waiters:
            await asyncio.wait(self.waiters, timeout=30)


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0)


def _runner(monkeypatch, tmp_path, *, config=None, turn=None):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    clock = Clock()
    monkeypatch.setattr(early_ack, "_wait", clock.wait)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda *_a, **_kw: config or {})
    runner, adapter = make_restart_runner()
    runner._is_user_authorized_for_source = lambda _s: True
    runner._admit_bot_message_for_source = lambda *_a, **_kw: True
    runner._scale_to_zero_note_real_inbound = lambda: None
    runner._hm_pre_gateway_dispatch_hook = AsyncMock(side_effect=lambda event, _source: event)
    runner._hm_authority_admission = AsyncMock(return_value=(False, None))
    runner._hm_pending_reply_intercepts = AsyncMock(return_value=None)
    runner._hm_try_passive_fyi_relay = AsyncMock(return_value=False)
    runner._is_telegram_topic_root_lobby = lambda _source: False
    runner._mark_attended_user_activity = AsyncMock(return_value=False)
    runner._defer_post_turn_hooks = AsyncMock()
    runner._clear_durable_active_turn = AsyncMock()

    async def quiet(_event):
        await clock.pass_deadline()

    async def handle(event, source, key, generation):
        await (turn(event, clock) if turn else quiet(event))
        return "done"

    runner._handle_message_with_agent = handle
    return runner, adapter, clock


def _acks(adapter):
    return [text for text in adapter.sent if text == "Looking into it."]


@pytest.mark.asyncio
async def test_quiet_user_turn_gets_exactly_one_early_ack(monkeypatch, tmp_path, caplog):
    caplog.set_level("INFO", logger="gateway.reply_latency")
    runner, adapter, clock = _runner(monkeypatch, tmp_path)
    event = MessageEvent(text="why is the deploy red?", source=make_restart_source(), message_id="901")

    assert await runner._handle_admitted_message(event) == "done"

    receipt = event._reply_latency_receipt
    assert clock.deadlines == [pytest.approx(30.0, abs=5.0)]
    assert _acks(adapter) == ["Looking into it."]
    assert adapter.sent == ["Looking into it."]
    # The acknowledgement is the turn's first visible message, not its answer.
    assert receipt.visible and not receipt.replied
    rows = [json.loads(r.message.split("gateway_reply_latency ", 1)[1]) for r in caplog.records
            if r.message.startswith("gateway_reply_latency ")]
    assert [r["event"] for r in rows] == ["received", "agent_start", "first_visible"]
    assert rows[2]["receipt_id"] == rows[1]["receipt_id"] == receipt.identity["receipt_id"]
    assert rows[1]["timestamp"] == receipt.started_at
    assert rows[2]["delivery_kind"] == "ack_send"


@pytest.mark.asyncio
async def test_failed_ack_does_not_count_as_visible_or_retry(monkeypatch, tmp_path):
    runner, adapter, _clock = _runner(monkeypatch, tmp_path)
    adapter.send = AsyncMock(return_value=SendResult(success=False))
    event = MessageEvent(text="check this", source=make_restart_source(), message_id="909")

    assert await runner._handle_admitted_message(event) == "done"
    adapter.send.assert_awaited_once()
    assert not event._reply_latency_receipt.visible


@pytest.mark.asyncio
async def test_turn_exit_does_not_wait_for_ack_cancellation(monkeypatch, tmp_path):
    sending = asyncio.Event()
    finish_send = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_send(*_args, **_kwargs):
        sending.set()
        try:
            await finish_send.wait()
        finally:
            # A transport can do additional async cleanup on cancellation.
            await finish_send.wait()
            cancelled.set()

    async def turn(_event, clock):
        clock.deadline_passed.set()
        await sending.wait()

    runner, adapter, _clock = _runner(monkeypatch, tmp_path, turn=turn)
    monkeypatch.setattr(adapter, "send", slow_send)
    event = MessageEvent(text="check this", source=make_restart_source(), message_id="910")

    try:
        assert await asyncio.wait_for(runner._handle_admitted_message(event), 3) == "done"
        assert not finish_send.is_set()
    finally:
        finish_send.set()
    await asyncio.wait_for(cancelled.wait(), 3)
    assert not event._reply_latency_receipt.visible


@pytest.mark.asyncio
async def test_turn_that_already_posted_gets_no_early_ack(monkeypatch, tmp_path):
    async def answers_then_keeps_working(event, clock):
        record_first_reply(event._reply_latency_receipt, "Here's the answer.", kind="text_send")
        await clock.pass_deadline()

    runner, adapter, _clock = _runner(monkeypatch, tmp_path, turn=answers_then_keeps_working)
    event = MessageEvent(text="quick one", source=make_restart_source(), message_id="902")

    await runner._handle_admitted_message(event)

    assert _acks(adapter) == []


async def _send_clarify_card(receipt):
    """The turn's real clarify card send (``TurnRunner._send_shared_clarify``)."""
    from gateway.run_turn_runner import TurnRunner

    adapter = SimpleNamespace(send_clarify=AsyncMock(return_value=SendResult(success=True, message_id="c1")))
    turn = SimpleNamespace(_ctx=SimpleNamespace(_status_adapter=adapter, _reply_latency_receipt=receipt),
                           _approval_owner=None, _clarify_context_send=None)
    await TurnRunner._send_shared_clarify(turn, None, chat_id="c", question="Staging or prod?",
                                          choices=None, clarify_id="k1", session_key="s", metadata=None)


async def _send_approval_text(receipt):
    """The turn's real approval prompt send from its worker thread (``_render_approval_sync``)."""
    from gateway.run_turn_runner import TurnRunner

    loop = asyncio.get_running_loop()
    adapter = SimpleNamespace(send=AsyncMock(return_value=SendResult(success=True, message_id="a1")),
                              pause_typing_for_chat=lambda _c: None)
    turn = object.__new__(TurnRunner)
    turn._ctx = SimpleNamespace(_status_adapter=adapter, _status_chat_id="c", session_key="s",
                                _status_thread_metadata=None, _run_still_current=lambda: True,
                                _reply_latency_receipt=receipt)
    turn._schedule = lambda coro, _m: asyncio.run_coroutine_threadsafe(coro, loop)
    turn._close_native_stream_boundary = lambda *_a, **_k: True
    await asyncio.to_thread(turn._render_approval_sync,
                            {"command": "rm -rf build", "description": "delete", "request_id": "r1"})
    adapter.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("send_prompt", [_send_clarify_card, _send_approval_text], ids=["clarify", "approval"])
async def test_turn_waiting_on_its_own_prompt_gets_no_early_ack(monkeypatch, tmp_path, send_prompt):
    async def asks_then_waits(event, clock):
        await send_prompt(event._reply_latency_receipt)  # type: ignore[attr-defined]
        await clock.pass_deadline()

    runner, adapter, _clock = _runner(monkeypatch, tmp_path, turn=asks_then_waits)
    event = MessageEvent(text="ship it", source=make_restart_source(), message_id="914")

    await runner._handle_admitted_message(event)

    assert _acks(adapter) == []
    receipt = event._reply_latency_receipt  # type: ignore[attr-defined]
    assert receipt.visible and not receipt.replied


@pytest.mark.asyncio
async def test_answer_still_sending_at_the_deadline_gets_no_early_ack(monkeypatch, tmp_path):
    async def answer_in_flight(event, clock):
        with delivery_scope(event._reply_latency_receipt, "text_send"):
            await clock.pass_deadline()

    runner, adapter, _clock = _runner(monkeypatch, tmp_path, turn=answer_in_flight)
    event = MessageEvent(text="quick one", source=make_restart_source(), message_id="915")

    await runner._handle_admitted_message(event)

    assert _acks(adapter) == []
    assert event._reply_latency_receipt.sends_in_flight == 0  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_local_viewer_turn_gets_no_early_ack(monkeypatch, tmp_path):
    from gateway.config import Platform

    runner, adapter, clock = _runner(monkeypatch, tmp_path)
    source = make_restart_source()
    source.platform = Platform.LOCAL
    event = MessageEvent(text="from the desktop app", source=source, message_id="916")

    await runner._handle_admitted_message(event)

    assert clock.deadlines == []
    assert _acks(adapter) == []


@pytest.mark.asyncio
async def test_turn_that_finishes_inside_the_window_gets_no_early_ack(monkeypatch, tmp_path):
    async def fast(_event, _clock):
        await asyncio.sleep(0)

    runner, adapter, clock = _runner(monkeypatch, tmp_path, turn=fast)
    event = MessageEvent(text="hi", source=make_restart_source(), message_id="903")

    await runner._handle_admitted_message(event)
    clock.deadline_passed.set()
    await _settle()

    assert _acks(adapter) == []


def _synthetic_events():
    source = make_restart_source()
    return {
        "cron": MessageEvent(text="[CRON] daily report", source=source, internal=True,
                             metadata={"notification_origin": "cron_delivery"}),
        "process": MessageEvent(text="[Process completed] build", source=source, internal=True,
                                metadata={"notification_origin": "process_registry_synthetic"}),
        "kanban": MessageEvent(text="Kanban task done", source=source, internal=True,
                               metadata={"display_kind": "notification"}),
        "relay": MessageEvent(text="[relay from=ops@hermes receipt=r1 task=t1]\nplease check", source=source,
                              message_id="904"),
        "loop": MessageEvent(text="[LOOP TICK] check inbox", source=source, message_id="905"),
    }


@pytest.mark.asyncio
async def test_confirmed_queue_notice_disarms_early_ack(monkeypatch, tmp_path):
    runner, adapter, clock = _runner(monkeypatch, tmp_path)
    event = MessageEvent(text="queued question", source=make_restart_source(), message_id="911")
    receipt = record_received(event)
    await runner._send_busy_ack_reply(event, adapter, "Queued.")
    assert receipt.visible and not receipt.replied
    await runner._handle_admitted_message(event)
    assert clock.deadlines == []
    assert adapter.sent == ["Queued."]


@pytest.mark.asyncio
@pytest.mark.parametrize("internal", [False, True])
async def test_in_band_followup_replaces_parent_ack_deadline(monkeypatch, tmp_path, internal):
    source = make_restart_source()
    parent = MessageEvent(text="original question", source=source, message_id="912")
    followup = MessageEvent(text="queued work", source=source, message_id="913", internal=internal)

    async def run_parent(event, clock):
        # Drain an interrupting event in the same running slot without posting a parent answer.
        await _settle()
        key = runner._session_key_for_source(source)
        ctx = SimpleNamespace(source=source, session_id="test", session_key=key,
                              run_generation=runner._current_session_run_generation(key),
                              _interrupt_depth=0, history=[], _status_thread_metadata=None,
                              context_prompt="")

        async def run_followup(**_kw):
            await _settle()
            await clock.pass_deadline()
            receipt = current_receipt()
            if internal:
                assert receipt is None
            else:
                assert receipt is followup._reply_latency_receipt and receipt.visible
            return {"final_response": "done", "messages": []}

        monkeypatch.setattr(runner, "_run_agent", run_followup)
        monkeypatch.setattr(runner, "_refresh_agent_cache_message_count", AsyncMock())
        await runner._run_agent_queued_followup(ctx, adapter, followup.text, followup, "",
                                               {"interrupted": True}, None)
        assert not event._reply_latency_receipt.visible

    runner, adapter, clock = _runner(monkeypatch, tmp_path, turn=run_parent)
    await runner._handle_admitted_message(parent)
    assert len(clock.deadlines) == (1 if internal else 2)
    assert _acks(adapter) == ([] if internal else ["Looking into it."])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(_synthetic_events()))
async def test_synthetic_turns_get_no_early_ack(monkeypatch, tmp_path, kind):
    runner, adapter, clock = _runner(monkeypatch, tmp_path)
    event = _synthetic_events()[kind]

    await runner._handle_admitted_message(event)

    assert clock.deadlines == []
    assert _acks(adapter) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [
    {"notification_origin": "cron_delivery"},
    {"notification_origin": "process_registry_synthetic"},
    {"notification_origin": "delegation_result"},
    {"notification_origin": "relay_delivery"},
    {"cron_delivery": True},
    {"loop_wakeup": True},
    {"hermes_loop_wakeup": True},
    {"goal_continuation": True},
], ids=["cron_origin", "process_origin", "delegation_origin", "relay_origin", "cron_stamp",
        "loop_wakeup", "hermes_loop_wakeup", "goal_continuation"])
async def test_synthetic_provenance_without_internal_flag_gets_no_early_ack(monkeypatch, tmp_path, metadata):
    # Ordinary text, not marked internal: only the provenance stamp says it is synthetic.
    runner, adapter, clock = _runner(monkeypatch, tmp_path)
    event = MessageEvent(text="status update", source=make_restart_source(), message_id="907",
                         metadata=dict(metadata))

    await runner._handle_admitted_message(event)

    receipt = getattr(event, "_reply_latency_receipt", None)
    assert receipt is None or receipt.identity["origin"] != "user"
    assert clock.deadlines == []
    assert _acks(adapter) == []


@pytest.mark.asyncio
async def test_bot_authored_turn_gets_no_early_ack(monkeypatch, tmp_path):
    runner, adapter, _clock = _runner(monkeypatch, tmp_path)
    source = make_restart_source()
    source.is_bot = True
    event = MessageEvent(text="peer bot says hi", source=source, message_id="906")

    await runner._handle_admitted_message(event)

    assert _acks(adapter) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [
    {"display": {"early_ack": False}},
    {"display": {"platforms": {"telegram": {"early_ack": False}}}},
])
async def test_early_ack_can_be_turned_off(monkeypatch, tmp_path, config):
    runner, adapter, _clock = _runner(monkeypatch, tmp_path, config=config)
    event = MessageEvent(text="question", source=make_restart_source(), message_id="907")

    await runner._handle_admitted_message(event)

    assert _acks(adapter) == []


@pytest.mark.asyncio
async def test_early_ack_ignores_the_long_running_heartbeat_setting(monkeypatch, tmp_path):
    config = {"display": {"long_running_notifications": False,
                          "platforms": {"telegram": {"long_running_notifications": False}}}}
    runner, adapter, _clock = _runner(monkeypatch, tmp_path, config=config)
    event = MessageEvent(text="question", source=make_restart_source(), message_id="908")

    await runner._handle_admitted_message(event)

    assert _acks(adapter) == ["Looking into it."]
