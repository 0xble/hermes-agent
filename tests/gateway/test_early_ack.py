"""A person's turn that shows nothing for 30 s gets one short acknowledgement; nothing else does."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from gateway import early_ack
from gateway import run as gateway_run
from gateway.platforms.event import MessageEvent
from gateway.reply_latency import record_first_reply
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source


class Clock:
    """Stands in for the 30 s wait: the deadline passes only when a test says so."""

    def __init__(self):
        self.deadline_passed = asyncio.Event()
        self.deadlines = []
        self.waiters = []

    async def wait_until(self, deadline):
        self.deadlines.append(deadline)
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
    monkeypatch.setattr(early_ack, "_wait_until", clock.wait_until)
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
async def test_quiet_user_turn_gets_exactly_one_early_ack(monkeypatch, tmp_path):
    runner, adapter, clock = _runner(monkeypatch, tmp_path)
    event = MessageEvent(text="why is the deploy red?", source=make_restart_source(), message_id="901")

    assert await runner._handle_admitted_message(event) == "done"

    receipt = event._reply_latency_receipt
    assert clock.deadlines == [pytest.approx(receipt.started_at + 30.0)]
    assert _acks(adapter) == ["Looking into it."]
    assert adapter.sent == ["Looking into it."]
    # The acknowledgement is the turn's first visible message, not its answer.
    assert event._reply_latency_receipt.visible and not event._reply_latency_receipt.replied


@pytest.mark.asyncio
async def test_turn_that_already_posted_gets_no_early_ack(monkeypatch, tmp_path):
    async def answers_then_keeps_working(event, clock):
        record_first_reply(event._reply_latency_receipt, "Here's the answer.", kind="text_send")
        await clock.pass_deadline()

    runner, adapter, _clock = _runner(monkeypatch, tmp_path, turn=answers_then_keeps_working)
    event = MessageEvent(text="quick one", source=make_restart_source(), message_id="902")

    await runner._handle_admitted_message(event)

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
@pytest.mark.parametrize("kind", sorted(_synthetic_events()))
async def test_synthetic_turns_get_no_early_ack(monkeypatch, tmp_path, kind):
    runner, adapter, clock = _runner(monkeypatch, tmp_path)
    event = _synthetic_events()[kind]

    await runner._handle_admitted_message(event)

    assert clock.deadlines == []
    assert _acks(adapter) == []


@pytest.mark.asyncio
async def test_bot_authored_turn_gets_no_early_ack(monkeypatch, tmp_path):
    runner, adapter, clock = _runner(monkeypatch, tmp_path)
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
