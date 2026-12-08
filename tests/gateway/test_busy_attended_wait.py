"""A message sent while an attended turn sleeps until a route reopens ends the wait (#7049)."""

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource


class _Receiver:
    _supports_active_turn_redirect = True

    def __init__(self, waiting):
        self._attended_waiting = waiting
        self.redirected = None

    def redirect(self, text, *, human=True):
        self.redirected = text
        return True


async def _resolve(waiting):
    runner = GatewayRunner(config=GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="1", thread_id="2", user_id="3", chat_type="dm")
    event = MessageEvent(text="use the other repo", source=source, message_id="m1")
    receiver = _Receiver(waiting)
    runner._session_state("key").turn.agent = receiver
    outcome = await runner._resolve_busy_steer_or_redirect(event, "key", "queue", receiver)
    return outcome, receiver


@pytest.mark.asyncio
async def test_queued_message_redirects_a_turn_that_is_waiting_for_a_route():
    outcome, receiver = await _resolve(waiting=True)

    assert outcome.redirected is True and outcome.effective_mode == "interrupt"
    assert receiver.redirected is not None and receiver.redirected.endswith("use the other repo")


@pytest.mark.asyncio
async def test_queued_message_still_queues_behind_a_turn_that_is_working():
    outcome, receiver = await _resolve(waiting=False)

    assert outcome.redirected is False and outcome.effective_mode == "queue"
    assert receiver.redirected is None


async def _busy_message(waiting, monkeypatch):
    """Drive a plain-text follow-up through the real busy-session entry point in queue mode."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from gateway import meeting_lane
    from gateway.run_busy import GatewayBusySessionMixin

    runner = GatewayRunner(config=GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="1", thread_id="2", user_id="3", chat_type="dm")
    event = MessageEvent(text="use the other repo", source=source, message_id="m1")
    receiver = _Receiver(waiting)
    runner._session_state("key").turn.agent = receiver
    monkeypatch.setattr(GatewayBusySessionMixin, "_busy_active_preflight", AsyncMock(return_value=None))
    monkeypatch.setattr(meeting_lane, "busy_input_mode", AsyncMock(return_value="queue"))
    monkeypatch.setattr(runner, "_effective_busy_text_mode", lambda _source: "queue")
    monkeypatch.setattr(runner, "_delivery_adapter_for", lambda _source: SimpleNamespace(_pending_messages={}))
    monkeypatch.setattr(runner, "_busy_skill_turn", AsyncMock(return_value=(False, None)))
    monkeypatch.setattr(runner, "_human_preempts_autonomous_turn", lambda *_a, **_k: False)
    monkeypatch.setattr(runner, "_session_has_compression_in_flight", AsyncMock(return_value=False))
    monkeypatch.setattr(runner, "_busy_interrupt_and_ack", AsyncMock())
    handled = await runner._handle_active_session_busy_message(event, "key")
    return handled, receiver


@pytest.mark.asyncio
async def test_plain_text_in_queue_mode_ends_a_route_wait(monkeypatch):
    handled, receiver = await _busy_message(True, monkeypatch)

    assert handled is True
    assert receiver.redirected is not None and receiver.redirected.endswith("use the other repo")


@pytest.mark.asyncio
async def test_plain_text_in_queue_mode_still_falls_through_while_working(monkeypatch):
    handled, receiver = await _busy_message(False, monkeypatch)

    assert handled is False
    assert receiver.redirected is None
