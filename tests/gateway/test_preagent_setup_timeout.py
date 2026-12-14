"""Pre-agent setup bound and PENDING busy-ack (#138358 complementary).

A turn wedged in session-resolve / turn-prepare / agent:start hooks never reaches
the inactivity watchdog. Follow-ups against a PENDING sentinel were queued with
no user-visible notice.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner, _AGENT_PENDING_SENTINEL
from gateway.session import SessionSource
from gateway.session_state import SessionState, TurnState


KEY = "agent:main:telegram:dm:138358-preagent"


def _source() -> SessionSource:
    return SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="138358",
        chat_type="dm",
        user_id="user-138358",
        user_name="reporter",
    )


def _event(text: str = "hello after cron") -> MessageEvent:
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_source(), message_id="m1")


def _bare_runner() -> GatewayRunner:
    runner = object.__new__(GatewayRunner)
    runner.hooks = SimpleNamespace(emit=AsyncMock())
    return runner


@pytest.mark.asyncio
async def test_hung_preagent_resolve_is_cancelled_and_notified(monkeypatch, caplog):
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0.05")
    runner = _bare_runner()

    async def _hang(*_args, **_kwargs):
        await asyncio.Event().wait()  # an await nothing ever completes
        raise AssertionError("hung resolve should have been cancelled")

    runner._hmwa_resolve_session = _hang

    with caplog.at_level("ERROR", logger="gateway.run"):
        started = time.monotonic()
        result = await GatewayRunner._handle_message_with_agent(
            runner, _event(), _source(), KEY, 1,
        )
        elapsed = time.monotonic() - started

    assert elapsed < 2.0
    assert "Turn setup stalled" in result
    assert "Please resend" in result
    assert "Pre-agent setup timed out" in caplog.text
    assert KEY in caplog.text
    runner.hooks.emit.assert_not_awaited()


@pytest.mark.asyncio
async def test_preagent_timeout_zero_does_not_bound_setup(monkeypatch):
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0")
    runner = _bare_runner()
    seen = asyncio.Event()

    async def _quick(*_args, **_kwargs):
        seen.set()

    runner._hmwa_resolve_session = _quick
    result = await GatewayRunner._handle_message_with_agent(
        runner, _event(), _source(), KEY, 1,
    )
    assert seen.is_set()
    assert result is None


@pytest.mark.asyncio
async def test_pending_followup_acks_after_stall_timeout(monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_STALL_TIMEOUT", "60")
    monkeypatch.setenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", "true")
    runner = _bare_runner()
    runner._draining = False
    runner._hm_busy_slash_or_photo = AsyncMock(return_value=(False, None))
    runner._effective_busy_input_mode = lambda _source: "interrupt"
    runner._hm_busy_telegram_grace_queue = lambda *_args, **_kwargs: False
    runner._hm_merge_pending_for_source = lambda *_args, **_kwargs: None
    runner._peek_session_state = lambda session_key: SessionState(
        turn=TurnState(
            agent=_AGENT_PENDING_SENTINEL,
            started_ts=time.time() - 400,
            busy_ack_ts=0.0,
        ),
    )
    runner._session_state = runner._peek_session_state

    result = await GatewayRunner._hm_handle_running_session_message(
        runner, _event("later"), _source(), KEY,
    )
    assert "Still starting this turn" in result
    assert "6 min" in result
    assert "queued" in result.lower()
    # /stop discards the queued follow-ups too (_hm_stop_owner_turn): the ack must say so, like
    # the running-turn ack's "use /stop to cancel everything".
    assert "/stop to cancel it and everything queued" in result


@pytest.mark.asyncio
async def test_fresh_pending_followup_stays_silent(monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_STALL_TIMEOUT", "300")
    runner = _bare_runner()
    runner._draining = False
    runner._hm_busy_slash_or_photo = AsyncMock(return_value=(False, None))
    runner._effective_busy_input_mode = lambda _source: "interrupt"
    runner._hm_busy_telegram_grace_queue = lambda *_args, **_kwargs: False
    merged = []
    runner._hm_merge_pending_for_source = lambda *_args, **_kwargs: merged.append(True)
    runner._peek_session_state = lambda session_key: SessionState(
        turn=TurnState(
            agent=_AGENT_PENDING_SENTINEL,
            started_ts=time.time() - 5,
            busy_ack_ts=0.0,
        ),
    )
    runner._session_state = runner._peek_session_state

    result = await GatewayRunner._hm_handle_running_session_message(
        runner, _event("later"), _source(), KEY,
    )
    assert result is None
    assert merged == [True]


@pytest.mark.asyncio
async def test_setup_timeout_sends_no_notice_to_a_bot_peer(monkeypatch):
    """A known bot would read the notice as a new request and restart the exchange."""
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0.05")
    runner = _bare_runner()

    async def _hang(*_args, **_kwargs):
        await asyncio.Event().wait()

    runner._hmwa_resolve_session = _hang
    bot = SessionSource(platform=Platform.TELEGRAM, chat_id="138358", chat_type="dm",
                        user_id="bot-1", user_name="peer", is_bot=True)
    result = await GatewayRunner._handle_message_with_agent(runner, _event(), bot, KEY, 1)
    assert result is None


# Setup-timeout resend notice by turn origin (#8069): two automated turns in one Telegram topic, a
# session-relay note (admission 282798) and a loop tick (283165), each told the owner to resend a
# message he never sent. Only a turn carrying a person's input can be resent.

_RELAY_FOOTER = "[relay from=hermes:default/20261020_123507_b40fbf0d receipt=r-1 task=t-1]"


def _relay_note() -> MessageEvent:
    """A session-relay note as its admission restores it (``restore_native`` automation branch)."""
    return MessageEvent(
        text=f"[inter-session note id=r-1 from hermes:default/x]\nstatus\n{_RELAY_FOOTER}",
        message_type=MessageType.TEXT, source=_source(), internal=True, allow_gateway_control=False,
        message_id='["plugin","session-relay","k","r-1"]',
        metadata={"gateway_session_id": "s-1"},
    )


def _loop_tick() -> MessageEvent:
    """A loop wake as its admission restores it (synthetic descriptor with the wake stamps)."""
    return MessageEvent(
        text="check the queue", message_type=MessageType.TEXT, source=_source(), internal=True,
        allow_gateway_control=False, reply_expected=False, message_id='["loop-tick","k","t-1"]',
        metadata={"loop_wakeup": True, "hermes_loop_wakeup": True, "loop_wakeup_tick": 264},
    )


async def _timed_out_setup(monkeypatch, event: MessageEvent, source: SessionSource = None):
    from gateway.session_results import execution_result
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0.05")
    runner = _bare_runner()

    async def _hang(*_args, **_kwargs):
        await asyncio.Event().wait()

    runner._hmwa_resolve_session = _hang
    captured: dict = {}
    token = execution_result.set(captured)
    try:
        reply = await GatewayRunner._handle_message_with_agent(runner, event, source or _source(), KEY, 1)
    finally:
        execution_result.reset(token)
    return reply, captured


@pytest.mark.asyncio
@pytest.mark.parametrize("make_event", [_relay_note, _loop_tick], ids=["relay_note", "loop_tick"])
async def test_setup_timeout_of_an_automated_turn_asks_nobody_to_resend(monkeypatch, caplog, make_event):
    with caplog.at_level("ERROR", logger="gateway.run"):
        reply, captured = await _timed_out_setup(monkeypatch, make_event())
    assert reply is None
    # Still a visible failure for its owner: the error log and a failed admission result.
    assert "Pre-agent setup timed out" in caplog.text
    assert captured["result"]["failed"] is True and captured["result"]["completed"] is False


@pytest.mark.asyncio
async def test_setup_timeout_of_a_person_message_still_asks_them_to_resend(monkeypatch):
    reply, captured = await _timed_out_setup(monkeypatch, _event())
    assert "Please resend" in reply
    assert captured["result"]["failed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("make_head", [_relay_note, _loop_tick], ids=["relay_note", "loop_tick"])
async def test_setup_timeout_of_an_automated_turn_carrying_a_person_message_asks_to_resend(monkeypatch, make_head):
    """A person's follow-up merged into the wake's pending slot is lost with it."""
    head = make_head()
    head._hermes_absorbed_events = [_event("are you there?")]
    reply, _ = await _timed_out_setup(monkeypatch, head)
    assert "Please resend" in reply


@pytest.mark.asyncio
async def test_setup_timeout_of_a_resumed_person_turn_asks_to_resend(monkeypatch):
    """The restart auto-resume of a person's interrupted turn is internal but still theirs."""
    resumed = MessageEvent(text="", message_type=MessageType.TEXT, source=_source(), internal=True)
    resumed._resume_human = True
    reply, _ = await _timed_out_setup(monkeypatch, resumed)
    assert "Please resend" in reply
