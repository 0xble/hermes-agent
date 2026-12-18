"""Interrupted-turn notes when the bounded note phase loses the session-store race."""

import asyncio
import threading
import time

import pytest

from gateway.config import GatewayConfig
from gateway.run import GatewayRunner
from gateway.run_runtime import STOP_TAIL_RESERVE_SECONDS
from gateway.run_shutdown import GatewayShutdownMixin
from gateway.session import SessionStore
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source


@pytest.mark.asyncio
async def test_bounded_note_phase_expiry_still_sends_one_fallback(monkeypatch, tmp_path):
    """When the note phase expires before its miss pass reads the store, unsent lanes still get
    the ordinary notice through the real adapter while a save keeps holding the store lock, and a
    lane that reached the transport does not."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    runner, adapter = make_restart_runner()
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    unsent = store.get_or_create_session(make_restart_source(chat_id="unsent-chat")).session_key
    sending = store.get_or_create_session(make_restart_source(chat_id="sending-chat")).session_key
    runner.session_store = store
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
    ctx = GatewayShutdownMixin._StopContext(lambda: 0, started_at=time.monotonic())
    ctx.deadline = time.monotonic() + STOP_TAIL_RESERVE_SECONDS + 3.0

    held, release = threading.Event(), threading.Event()

    def slow_save():
        with store._lock:  # a note-claim save still holding the lock through the fallback
            held.set()
            release.wait(30)

    holder = threading.Thread(target=slow_save, daemon=True)
    holder.start()
    assert held.wait(5)
    try:
        await asyncio.wait_for(GatewayShutdownMixin._prepare_interrupted_turn_recovery(runner, ctx), 10)
    finally:
        release.set()
        holder.join(5)
        store.close_all_db_handles()

    assert [chat_id for chat_id, _text, _meta in adapter.sent_calls] == ["unsent-chat"]
    assert runner._s2_note_claimed_keys.get(unsent) == ("fallback",)
    assert sending not in runner._s2_note_claimed_keys
    assert ctx.store_recovery_owed
