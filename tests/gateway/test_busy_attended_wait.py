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
