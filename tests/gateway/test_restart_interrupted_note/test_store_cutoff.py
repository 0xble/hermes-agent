"""Interrupted-turn notes when the bounded note phase loses the session-store race."""

import asyncio
import threading
import time
from unittest.mock import patch

import pytest

from gateway.config import GatewayConfig
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.run_runtime import STOP_TAIL_RESERVE_SECONDS
from gateway.run_shutdown import GatewayShutdownMixin
from gateway.session import SessionStore
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source


@pytest.mark.asyncio
@pytest.mark.parametrize("successor", [False, True])
async def test_failed_admission_cannot_mark_a_finished_or_replaced_turn(tmp_path, successor):
    runner, _ = make_restart_runner()
    store = runner.session_store = SessionStore(tmp_path / "sessions", GatewayConfig())
    source = make_restart_source()
    key = store.get_or_create_session(source).session_key
    event = MessageEvent(text="hello", source=source)
    try:
        with patch.object(store, "_save_entry", side_effect=OSError("temporary write failure")):
            assert not await runner._mark_durable_active_turn(event, key)
        old = event._gateway_active_turn_token
        current = store.mark_turn_active(key) if successor else None
        assert await runner._clear_durable_active_turn(event) is not successor
        assert store.mark_resume_pending_many([(key, old, True)], shutdown_deadline=time.monotonic() + 5) == []
        assert store._entries[key].active_turn_token == current
        assert store.get_resume_pending_marker(key) is None
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["admission", "save_timeout", "no_token"])
async def test_interrupted_human_keeps_notice_when_marker_write_fails(tmp_path, failure):
    runner, adapter = make_restart_runner()
    store = runner.session_store = SessionStore(tmp_path / "sessions", GatewayConfig())
    source = make_restart_source(chat_id="cut")
    entry = store.get_or_create_session(source)
    key = entry.session_key
    event = MessageEvent(text="hello", source=source)
    runner._running_agents = {key: object()}
    runner._session_state(key).turn.event = event
    runner._s2_note_session_keys = {key, "finished"}
    ctx = GatewayShutdownMixin._StopContext(lambda: 0, started_at=time.monotonic())
    ctx.deadline = time.monotonic() + STOP_TAIL_RESERVE_SECONDS + 5
    entered, release = threading.Event(), threading.Event()
    save = store._save

    def slow_save():
        entered.set()
        assert release.wait(10)
        save()

    try:
        if failure == "admission":
            with patch.object(store, "_save_entry", side_effect=OSError("temporary write failure")):
                assert not await runner._mark_durable_active_turn(event, key)
            assert entry.active_turn_token is None
        elif failure == "save_timeout":
            assert await runner._mark_durable_active_turn(event, key)
            store._save = slow_save
        await asyncio.wait_for(runner._prepare_interrupted_turn_recovery(ctx), 7)
        if failure == "save_timeout":
            assert entered.is_set() and ctx.store_recovery_owed
        assert [chat for chat, *_ in adapter.sent_calls] == ["cut"]
        if failure == "admission":
            assert key in runner._s2_note_delivered_keys
            fresh = SessionStore(store.sessions_dir, store.config)
            try:
                assert fresh.get_resume_pending_marker(key)
            finally:
                fresh.close_all_db_handles()
        else:
            assert runner._s2_note_claimed_keys[key] == ("fallback",)
    finally:
        release.set()
        if executor := getattr(runner, "_housekeeping_executor", None):
            executor.shutdown(wait=True)
        store.close_all_db_handles()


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
