"""A restart-recovered follow-up must reach durable admission, run once, and earn at most 1 notice.

Regression for #7468: a follow-up rebuilt from the shutdown spool carries a source restored from
durable state, which has no transport adapter reference. The runner's own recovery dispatch picks
the adapter, so it must stamp that adapter as transport provenance before admission. Recovery then
settles on the admission's own outcome: a commit owns the turn and its reply, a refusal earns only
recovery's "still preserved" note.

These drive a real spool claim through the real runner, adapter, SessionAuthority and its drain over
SQLite. Only turn production is a stand-in (``execute_finite_admission``), so no model runs.
"""

import asyncio
import logging
import weakref
from functools import partial
from unittest.mock import Mock

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.run_pending_recovery import _defer_followup
from gateway.session import SessionSource
from gateway.shutdown_flush import flush_pending_to_file, recover_pending_to_db
from hermes_constants import get_hermes_home
from hermes_state_runtime import list_session_admissions
from tests.gateway.test_shared_busy_receive_loop import Adapter
from tests.waiting import async_wait_until

RESUME_NOTE = "still preserved"


async def _recovery_owner(tmp_path, monkeypatch):
    import gateway.session_finite as finite
    from gateway.run import GatewayRunner
    from tests.fakes.runtime_owner import initialize_session_authority

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    executed = []

    async def produce(authority, ref, row):
        executed.append(row["payload"]["text"])
        return "reply to " + row["payload"]["text"]
    monkeypatch.setattr(finite, "execute_finite_admission", produce)
    runner = GatewayRunner(GatewayConfig())
    adapter = Adapter()
    adapter.gateway_runner = runner
    runner.adapters = {Platform.TELEGRAM: adapter}
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="owner")
    runner._wire_adapter_handlers(adapter)
    return runner, adapter, authority, executed


def _claim_spooled_followup(runner, text="saved question"):
    """Spool a follow-up as shutdown does, then claim it as startup recovery does."""
    # Restored origins come from the sessions row: no wire-invisible transport provenance.
    restored = SessionSource(platform=Platform.TELEGRAM, chat_id="42", chat_type="dm", user_id="42")
    key = runner._session_key_for_source(restored)
    entry = runner.session_store.get_or_create_session(restored)
    original = MessageEvent(text=text, source=restored, user_id="42")
    assert flush_pending_to_file({key: original}, reason="shutdown_follow_up") == 1
    spool, = (get_hermes_home() / "pending_messages").glob("*.json")
    runner._startup_restore_queue = []
    recover_pending_to_db(Mock(), session_resolver=lambda *args, **kwargs: (entry.session_id, Mock()),
                          deferred_followup=partial(_defer_followup, runner, {}, None))
    event, = runner._startup_restore_queue
    assert event._hermes_recovery_spool == spool and event._hermes_recovery_session_key == key
    assert getattr(event.source, "_transport_adapter_ref", None) is None
    return event, key, spool


def _outcomes(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Restart recovery outcome:")]


async def _settle(runner, adapter):
    await async_wait_until(lambda: not runner._background_tasks and not adapter._background_tasks
                           and not any(not task.done() for task in adapter._session_tasks.values()), timeout=15)


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", ["none", "replaced-adapter"])
async def test_recovered_followup_runs_once_through_the_authority_with_no_resume_note(
        tmp_path, monkeypatch, caplog, prior):
    runner, adapter, authority, executed = await _recovery_owner(tmp_path, monkeypatch)
    event, key, spool = _claim_spooled_followup(runner)
    replaced = Adapter()
    if prior == "replaced-adapter":
        # A reconnect swapped the adapter after this source was stamped; the old one is still alive
        # but no longer registered, which admission refuses rather than rebinds.
        event.source._transport_adapter_ref = weakref.ref(replaced)
    try:
        with caplog.at_level(logging.INFO, logger="gateway.run"):
            await runner._drain_startup_restore_queue()
            await async_wait_until(lambda: "reply to saved question" in adapter.sent, timeout=15)
            await _settle(runner, adapter)
        assert runner._transport_owner(event.source)[0] is adapter
        assert executed == ["saved question"]
        assert adapter.sent == ["reply to saved question"]
        assert not spool.exists()
        assert _outcomes(caplog) == [f"Restart recovery outcome: session={key} outcome=resumed"]
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_recovered_followup_admission_that_commits_after_its_adapter_task_gets_no_note(
        tmp_path, monkeypatch, caplog):
    """A held writer detaches the admission from the adapter task (#6594); it still commits later."""
    runner, adapter, authority, executed = await _recovery_owner(tmp_path, monkeypatch)
    monkeypatch.setattr("gateway.session_authority._ADMIT_CALLER_PATIENCE_S", 0.05)
    release = asyncio.Event()
    admit = authority.admit_native

    async def held_writer(event):
        await release.wait()
        return await admit(event)
    monkeypatch.setattr(authority, "admit_native", held_writer)
    finishing = asyncio.Event()
    finish = runner._finish_recovered_followup

    async def observed_finish(*args, **kwargs):
        finishing.set()
        return await finish(*args, **kwargs)
    monkeypatch.setattr(runner, "_finish_recovered_followup", observed_finish)
    event, key, spool = _claim_spooled_followup(runner)
    try:
        with caplog.at_level(logging.INFO, logger="gateway.run"):
            await runner._drain_startup_restore_queue()
            await async_wait_until(lambda: getattr(event, "_admission_detached", False), timeout=5)
            # The adapter task ended without a turn and recovery is deciding, while the admission
            # is still held: the case a missing reply or transcript row cannot settle.
            await asyncio.wait_for(finishing.wait(), 5)
            assert not executed
            release.set()
            await async_wait_until(lambda: executed and _outcomes(caplog), timeout=15)
            await _settle(runner, adapter)
        assert executed == ["saved question"]
        assert not any(RESUME_NOTE in sent for sent in adapter.sent), adapter.sent
        assert not spool.exists()
        assert _outcomes(caplog) == [f"Restart recovery outcome: session={key} outcome=resumed"]
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_refused_recovered_followup_gets_exactly_one_note_and_keeps_its_spool(
        tmp_path, monkeypatch, caplog):
    """A real store refusal (the FIFO cap) must not send its own notice beside recovery's."""
    import hermes_state_runtime

    runner, adapter, authority, executed = await _recovery_owner(tmp_path, monkeypatch)
    monkeypatch.setattr(hermes_state_runtime, "ADMISSION_QUEUE_MAX", 0)
    _event, key, spool = _claim_spooled_followup(runner)
    try:
        with caplog.at_level(logging.INFO, logger="gateway.run"):
            await runner._drain_startup_restore_queue()
            await async_wait_until(lambda: _outcomes(caplog), timeout=15)
            await _settle(runner, adapter)
        assert executed == []
        assert len(adapter.sent) == 1 and RESUME_NOTE in adapter.sent[0], adapter.sent
        assert spool.exists()
        assert not [row for sid in authority.sessions
                    for row in list_session_admissions(authority.db, session_id=sid, pending_only=False)]
        assert _outcomes(caplog) == [
            f"Restart recovery outcome: session={key} outcome=skipped:accepted-without-turn:noted"]
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_startup_queued_wire_event_without_transport_ref_is_not_stamped(monkeypatch):
    from gateway.run import GatewayRunner
    from tests.gateway.restart_test_helpers import RestartTestAdapter

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    runner = GatewayRunner(GatewayConfig())
    adapter = RestartTestAdapter()
    runner.adapters[Platform.TELEGRAM] = adapter
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="42", chat_type="dm", user_id="42")
    event = MessageEvent(text="live message", source=source, user_id="42")
    assert getattr(event, "_hermes_recovered_followup", False) is False

    async def refuse(ev):
        ev._gateway_accepted = False

    adapter.handle_message = refuse
    await runner._dispatch_startup_restore_event(event, runner._session_key_for_source(source))
    assert getattr(source, "_transport_adapter_ref", None) is None
