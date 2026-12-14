"""A redirect re-anchors the reply, not the typing surface the turn's refresh loop owns.

``_redirect_active_turn`` moves ``ctx.event_message_id`` to the redirecting message so the answer
quotes it, but the adapter's ``_keep_typing`` keeps the status surface fixed when the turn started.
Live status phrases written after the redirect must land on that surface, or a top-level Slack DM
shows the bare default status for the rest of the turn.
"""

import threading

import pytest

from agent.agent_runtime_helpers import apply_pending_steer_to_tool_results
from agent.interrupt_control import InterruptControlMixin
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import _reply_anchor_for_event
from gateway.platforms.event import MessageEvent
from gateway.platforms.helpers import typing_metadata_for_turn
from gateway.platforms.typing_state import typing_metadata_for_event
from gateway.run import GatewayRunner
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionSource
from gateway.turn_context import TurnContext
from plugins.platforms.slack.adapter import SlackAdapter


class _RedirectableAgent(InterruptControlMixin):
    _supports_active_turn_redirect = True

    def __init__(self):
        self._pending_steer = None
        self._pending_steer_lock = threading.Lock()
        self._pending_redirect_lock = threading.Lock()
        self._model_request_active = threading.Event()
        self._executing_tools = True
        self._active_children = []
        self._active_children_lock = threading.Lock()
        self._turn_reply_expected = True


@pytest.mark.asyncio
async def test_live_status_after_redirect_reaches_turn_start_surface():
    adapter = SlackAdapter(PlatformConfig(enabled=True, extra={}))
    runner = GatewayRunner(GatewayConfig())
    runner._delivery_adapter_for = lambda _source: adapter
    source = SessionSource(platform=Platform.SLACK, chat_id="D123", chat_type="dm", user_id="U1")
    opener = MessageEvent(text="look into it", source=source, message_id="171.1")
    # What BasePlatformAdapter fixes for _keep_typing when the turn starts.
    refresh_metadata = typing_metadata_for_turn(
        adapter, source.chat_id, _reply_anchor_for_event(opener), typing_metadata_for_event(opener))
    ctx = TurnContext(source=source, session_key="key", session_id="session", history=[],
                      event_message_id=_reply_anchor_for_event(opener), _live_status_adapter=adapter,
                      _live_status_mode="full", _run_still_current=lambda: True)
    agent = _RedirectableAgent()
    turn = runner._session_state("key").turn
    turn.agent, turn.event, turn.ctx = agent, opener, ctx

    redirect = MessageEvent(text="actually check the logs", source=source, message_id="222.2")
    assert runner._redirect_active_turn(agent, redirect.text, "key", redirect)
    assert ctx.event_message_id == "171.1"  # buffered, not delivered
    messages = [{"role": "tool", "content": "done", "tool_call_id": "t1"}]
    apply_pending_steer_to_tool_results(agent, messages, 1)
    assert redirect.text in messages[-1]["content"]
    assert ctx.event_message_id == "222.2"  # the answer now quotes the redirecting message

    TurnRunner(runner, ctx)._progress_live_status("tool.started", "terminal", {"command": "tail log"})

    assert adapter.get_status_text(source.chat_id, refresh_metadata), (
        "the status phrase went to the redirect's surface, which no refresh loop renders")
