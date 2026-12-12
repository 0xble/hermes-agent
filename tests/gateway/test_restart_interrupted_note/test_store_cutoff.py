"""Interrupted-turn notes when the bounded note phase loses the session-store race."""

import asyncio
import time

import pytest

from gateway.run import GatewayRunner
from gateway.run_runtime import STOP_TAIL_RESERVE_SECONDS
from gateway.run_shutdown import GatewayShutdownMixin
from tests.gateway.restart_test_helpers import make_restart_runner


@pytest.mark.asyncio
async def test_bounded_note_phase_expiry_still_sends_one_fallback(monkeypatch):
    """When the note phase expires before its miss pass reads the store, unsent lanes still
    get the ordinary notice and a lane that reached the transport does not."""
    runner, _adapter = make_restart_runner()
    unsent, sending = "agent:main:telegram:dm:unsent", "agent:main:telegram:dm:sending"
    runner._s2_note_session_keys = {unsent, sending}
    runner._running_agents = {unsent: object(), sending: object()}
    runner._peek_session_state = lambda _key: None

    async def mark(_self, _prefix, *, deadline=None, snapshots=None, owned_turns=None):
        snapshots.update({unsent: ("u", "t1"), sending: ("s", "t2")})
        return [unsent, sending]

    stuck = asyncio.Event()

    async def notes_stuck_on_store(_keys, **_kwargs):
        runner._s2_note_send_started_keys.add(sending)
        await stuck.wait()  # the miss pass is queued behind a slow save

    monkeypatch.setattr(GatewayRunner, "_mark_running_sessions_resume_pending", mark)
    runner._send_interrupted_turn_notes = notes_stuck_on_store
    fallback_calls = []

    async def fallback_notice(keys, *, include_home_channels):
        fallback_calls.append((set(keys), include_home_channels))

    runner._notify_active_sessions_of_shutdown = fallback_notice
    ctx = GatewayShutdownMixin._StopContext(lambda: 0, started_at=time.monotonic())
    ctx.deadline = time.monotonic() + STOP_TAIL_RESERVE_SECONDS + 3.0

    await asyncio.wait_for(GatewayShutdownMixin._prepare_interrupted_turn_recovery(runner, ctx), 10)

    assert fallback_calls == [({unsent}, False)]
    assert runner._s2_note_claimed_keys.get(unsent) == ("fallback",)
    assert sending not in runner._s2_note_claimed_keys
    assert ctx.store_recovery_owed