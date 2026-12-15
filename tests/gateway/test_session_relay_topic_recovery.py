"""Relay topic notes across storage faults, adapter loss, restart and legacy rows, with real gateway
persistence and a fake Telegram transport."""
import asyncio
import json
import sqlite3
import time

import pytest

from tests.gateway import test_session_relay_topic_wake as wake
from tests.gateway.test_session_relay_topic_transition import _DrainHold, _one_turn
from tests.gateway.test_session_relay_topic_wake import CORR1, CORR2, _inject, _quiesce, _rows
from tests.waiting import async_wait_until

topic_gateway = wake.topic_gateway

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")

LOCKED = "database is locked"


def _edit_payload(authority, admission_id, sql, *params):
    authority.db._execute_write(lambda conn: conn.execute(
        f"UPDATE session_admissions SET payload_json={sql} WHERE admission_id=?", (*params, admission_id)))


async def _human_turn(runner, adapter, source, turns, text="human"):
    from gateway.platforms.event import MessageEvent
    before = len(turns)
    await adapter.handle_message(MessageEvent(text=text, source=source, message_id="h1"))
    await async_wait_until(lambda: len(turns) == before + 1, timeout=20, what="the human turn")


def _keyed(relay, key, text, correlation_id):
    return relay.inject_message(text, session_key=key, await_dispatch=True,
                                correlation_id=correlation_id).result(timeout=20)


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["older", "human_first", "legacy_row"])
async def test_a_keyed_relay_note_never_gets_gateway_control(topic_gateway, monkeypatch, lane):
    runner, adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    if lane == "human_first":
        admit = authority.admit_automation

        async def human_first(*args, **kwargs):
            monkeypatch.setattr(authority, "admit_automation", admit)
            await _human_turn(runner, adapter, source, turns)
            return await admit(*args, **kwargs)

        monkeypatch.setattr(authority, "admit_automation", human_first)
        result = await asyncio.to_thread(_inject, relay, "/stop", correlation_id=CORR1)
        await async_wait_until(lambda: len(turns) == 2, timeout=20, what="the note's turn")
        note = turns[1]
    else:
        old = await runner.async_session_store.get_or_create_session(source)
        authority.db.append_message(old.session_id, "user", "an older turn")
        hold = _DrainHold(monkeypatch, authority)
        result = await asyncio.to_thread(_inject, relay, "/stop", correlation_id=CORR1)
        if lane == "legacy_row":  # queued before the restriction was persisted
            _edit_payload(authority, result.admission_id, "json_remove(payload_json, ?)",
                          "$.native_text_v1.event.allow_gateway_control")
        hold.release()
        await _one_turn(authority, turns, sent)
        note = turns[0]
    assert result.accepted and note.text == "/stop" and note.internal
    assert note.allow_gateway_control is False


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["origin", "keyed"])
async def test_restart_after_a_handoff_recovers_the_note_when_the_topic_reopened(topic_gateway, monkeypatch, lane):
    """A moves from topic 7 to topic 8, then topic 7 reopens on B before a restart. Recovery
    follows the server's binding for A (topic 8), and the note still reaches topic 7 once."""
    from gateway.run_runtime import recover_profile_native_sessions
    runner, adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    if lane == "keyed":
        old = await runner.async_session_store.get_or_create_session(source)
        authority.db.append_message(old.session_id, "user", "an older turn")
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted
    key, a = first.session_key, authority.logical_owner(first.session_id)
    elsewhere = adapter.build_source(chat_id="42", chat_type="dm", user_id="42", thread_id="8")
    other_key = runner._session_key_for_source(elsewhere)
    await runner.async_session_store.get_or_create_session(elsewhere)
    assert await asyncio.to_thread(runner.session_store.switch_session, other_key, first.session_id)
    authority.db.bind_telegram_topic(chat_id="42", thread_id="8", user_id="42", session_key=other_key,
                                     session_id=first.session_id, move_session=True)
    assert await asyncio.to_thread(runner.session_store.release_route, key, first.session_id)
    reopened = await runner.async_session_store.get_or_create_session(source)
    assert reopened.session_id != first.session_id
    authority.sessions.clear()
    hold.held.clear()
    outcome = await recover_profile_native_sessions(runner, authority)
    assert outcome.get(a) == "ready", outcome
    hold.release()
    await _one_turn(authority, turns, sent)
    assert turns[0].text == "note"
    assert runner.session_store.peek_session_id(other_key) == first.session_id
    row, = _rows(authority, authority.logical_owner(runner.session_store.peek_session_id(key)))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


@pytest.mark.asyncio
async def test_a_locked_target_read_after_the_relay_freeze_does_not_fail_the_note(topic_gateway, monkeypatch):
    from gateway import session_ingress
    _runner, _adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    restore, target, faults = session_ingress.restore_for_execution, authority.physical_target, []

    def locked(ref):
        if not faults:
            faults.append(ref)
            raise sqlite3.OperationalError(LOCKED)
        return target(ref)

    async def frozen(*args, **kwargs):
        event = await restore(*args, **kwargs)
        monkeypatch.setattr(authority, "physical_target", locked)
        return event

    monkeypatch.setattr(session_ingress, "restore_for_execution", frozen)
    assert (await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)).accepted
    await _one_turn(authority, turns, sent)
    row, = _rows(authority, authority.logical_owner(turns[0]._relay_execution_entry.session_id))
    assert row["outcome"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["restore", "provenance"])
async def test_a_keyed_note_survives_a_disconnect_after_the_reconnect_wait(topic_gateway, monkeypatch, boundary):
    """The Telegram slot empties right after the bounded reconnect wait: the claimed keyed note waits
    for the slot to refill instead of failing as ``not_found``."""
    from gateway import session_ingress, session_ingress_context
    runner, adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    await _human_turn(runner, adapter, source, turns)
    entry = runner.session_store.lookup_by_session_key(runner._session_key_for_source(source))
    loop = asyncio.get_running_loop()
    platform, dropped = adapter.platform, []

    def disconnect():
        if not dropped:
            dropped.append(True)
            del runner.adapters[platform]
            loop.call_later(0.8, runner.adapters.__setitem__, platform, adapter)

    if boundary == "restore":
        wait = session_ingress_context.await_reconnecting_adapter

        async def then_drop(*args, **kwargs):
            await wait(*args, **kwargs)
            disconnect()
        monkeypatch.setattr(session_ingress_context, "await_reconnecting_adapter", then_drop)
    else:
        restore = session_ingress.restore_for_execution

        async def then_drop(*args, **kwargs):
            event = await restore(*args, **kwargs)
            disconnect()
            return event
        monkeypatch.setattr(session_ingress, "restore_for_execution", then_drop)
    result = await asyncio.to_thread(_keyed, relay, entry.session_key, "keyed", CORR1)
    assert result.accepted
    row, = [r for r in _rows(authority, authority.logical_owner(entry.session_id)) if r["admission_id"] == result.admission_id]
    assert "provenance" in row["payload"]["native_text_v1"]
    await async_wait_until(lambda: len(turns) == 2, timeout=15, what="the keyed note's turn")
    await _quiesce(authority)
    assert dropped and turns[1].text == "keyed"
    row, = [r for r in _rows(authority, authority.logical_owner(entry.session_id)) if r["admission_id"] == result.admission_id]
    assert row["outcome"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["initial", "owner", "refusal"])
async def test_a_lock_after_the_wake_opened_its_route_gives_the_route_back(topic_gateway, monkeypatch, fault):
    from gateway import session_relay_topic
    from hermes_state_runtime import RuntimeStoreError
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    old = await runner.async_session_store.get_or_create_session(source)
    authority.db.end_session(old.session_id, "session_reset")
    held, owner, armed = session_relay_topic._held, authority.logical_owner, []

    def held_fault(*args, **kwargs):
        if fault == "initial" and not armed:
            armed.append(True)
            raise sqlite3.OperationalError(LOCKED)
        if fault == "refusal" and armed == ["refused"]:
            armed.append(True)
            raise sqlite3.OperationalError(LOCKED)
        result = held(*args, **kwargs)
        if fault == "owner" and not armed:
            armed.append("lookup")
        return result

    def owner_fault(session_id):
        if armed == ["lookup"]:
            armed.append(True)
            raise sqlite3.OperationalError(LOCKED)
        return owner(session_id)

    monkeypatch.setattr(session_relay_topic, "_held", held_fault)
    monkeypatch.setattr(authority, "logical_owner", owner_fault)
    if fault == "refusal":
        admit = authority.admit_automation

        async def refuse(*args, **kwargs):
            monkeypatch.setattr(authority, "admit_automation", admit)
            armed.append("refused")
            raise RuntimeStoreError("queue_full")
        monkeypatch.setattr(authority, "admit_automation", refuse)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert armed[-1] is True
    assert result.settled and not result.accepted
    await async_wait_until(lambda: runner.session_store.peek_session_id(old.session_key) is None,
                           timeout=10, what="the opened route given back")
    retry = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert retry.accepted
    await _one_turn(authority, turns, sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [False, True])
async def test_a_cancelled_twin_that_never_ran_lets_the_moving_note_run_once(topic_gateway, monkeypatch, claimed):
    """A copy cancelled with no generation never ran, even when a claim once held it: every
    transition that clears a claimed generation (``requeue_unstarted_claim``) first proves the claim
    ran nothing. The moving copy then runs exactly once instead of the note being dropped."""
    from hermes_state_runtime import (admit_session_input, cancel_session_input, claim_session_input,
                                      requeue_unstarted_claim)
    from gateway.session_relay_topic import _other_identity
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    a = authority.logical_owner(departed.session_id)
    row, = _rows(authority, a)
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    b = authority.logical_owner(fresh.session_id)
    payload = json.loads(json.dumps(row["payload"]))
    payload["native_text_v1"]["automation"]["owner"] = b
    twin = admit_session_input(authority.db, epoch=authority.epoch, principal_id=row["principal_id"],
                               session_id=b, request_id=_other_identity(row["request_id"]), payload=payload)
    if claimed:
        started = claim_session_input(authority.db, epoch=authority.epoch, session_id=b, head=twin["admission_id"])
        assert requeue_unstarted_claim(authority.db, epoch=authority.epoch, admission_id=twin["admission_id"],
                                       generation=started["generation"])
    cancel_session_input(authority.db, epoch=authority.epoch, admission_id=twin["admission_id"])
    hold.release()
    await _one_turn(authority, turns, sent)
    assert turns[0].text == "note"
    moved = [r for r in _rows(authority, b) if r["admission_id"] == first.admission_id]
    assert [r["outcome"] for r in moved] == ["completed"]


@pytest.mark.asyncio
async def test_a_locked_queue_refresh_after_the_claim_commits_still_runs_the_note(topic_gateway, monkeypatch):
    _runner, _adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    publish, faults = authority._publish_pending, []

    def locked(ref):
        if ref.session_id in authority.executing and not faults:
            faults.append(ref)
            raise sqlite3.OperationalError(LOCKED)
        return publish(ref)

    monkeypatch.setattr(authority, "_publish_pending", locked)
    assert (await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)).accepted
    await _one_turn(authority, turns, sent)
    assert faults


@pytest.mark.asyncio
async def test_a_storage_fault_while_draining_requeues_the_claim_before_deferring(topic_gateway, monkeypatch):
    from gateway import session_ingress_context
    runner, _adapter, authority, relay, _desk, _source, _sent, turns = topic_gateway
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    owner = authority.logical_owner(first.session_id)
    wait, get, faults = session_ingress_context.await_reconnecting_adapter, authority.db.get_session, []

    def locked(session_id, *args, **kwargs):
        if not faults:
            faults.append(session_id)
            raise sqlite3.OperationalError(LOCKED)
        return get(session_id, *args, **kwargs)

    async def drain_then_lock(*args, **kwargs):
        await wait(*args, **kwargs)
        runner._draining = True
        monkeypatch.setattr(authority.db, "get_session", locked)

    monkeypatch.setattr(session_ingress_context, "await_reconnecting_adapter", drain_then_lock)
    hold.release()
    try:
        await async_wait_until(lambda: faults, timeout=15, what="the locked pre-dispatch read")
        await _quiesce(authority)
        row, = _rows(authority, owner)
        assert (row["status"], row["generation"]) == ("queued", None) and turns == []
    finally:
        runner._draining = False


@pytest.mark.asyncio
async def test_a_relay_note_waits_for_its_adapter_lost_before_the_claim(topic_gateway, monkeypatch):
    from gateway import session_relay_topic
    runner, adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    owner = authority.logical_owner(first.session_id)
    pending, waits = getattr(session_relay_topic, "delivery_pending", lambda *_: False), []

    def observed(*args, **kwargs):
        result = pending(*args, **kwargs)
        waits.append(result)
        return result

    monkeypatch.setattr(session_relay_topic, "delivery_pending", observed, raising=False)
    del runner.adapters[adapter.platform]
    try:
        hold.release()
        # The drain keeps waiting while the slot is empty, so it never quiesces. A refusal instead
        # pauses the FIFO with the row still queued: the turn after the slot refills discriminates.
        deadline = time.monotonic() + 3
        await async_wait_until(lambda: waits.count(True) >= 2 or time.monotonic() >= deadline,
                               timeout=15, what="the drain to reach the empty slot")
        assert turns == [] and [row["status"] for row in _rows(authority, owner)] == ["queued"]
    finally:
        runner.adapters[adapter.platform] = adapter
    await _one_turn(authority, turns, sent)


@pytest.mark.asyncio
async def test_a_locked_topic_mode_read_still_publishes_the_retained_binding(topic_gateway, monkeypatch):
    from gateway import session_relay_topic
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    db = runner._sync_session_db()
    db.enable_telegram_topic_mode(chat_id="42", user_id="42")
    old = await runner.async_session_store.get_or_create_session(source)
    await asyncio.to_thread(runner._record_telegram_topic_binding, source, old)
    authority.db.end_session(old.session_id, "session_reset")
    bind, read, armed = session_relay_topic.bind_kept, db._read_one, []

    async def arm(*args, **kwargs):
        armed.append("armed")
        return await bind(*args, **kwargs)

    def locked(sql, *args, **kwargs):
        if armed == ["armed"] and "telegram_dm_topic_mode" in sql:
            armed.append(True)
            raise sqlite3.OperationalError(LOCKED)
        return read(sql, *args, **kwargs)

    monkeypatch.setattr(session_relay_topic, "bind_kept", arm)
    monkeypatch.setattr(db, "_read_one", locked)
    assert (await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)).accepted
    await _one_turn(authority, turns, sent)
    assert armed[-1] is True
    current = runner.session_store.peek_session_id(old.session_key)
    assert current != old.session_id
    assert authority.db.get_telegram_topic_binding(chat_id="42", thread_id="7")["session_id"] == current


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["move", "retry"])
async def test_an_origin_wake_queued_before_follows_topic_still_follows(topic_gateway, monkeypatch, path):
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    _edit_payload(authority, first.admission_id, "json_remove(payload_json, ?)",
                  "$.native_text_v1.automation.follows_topic")
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    if path == "retry":
        retry = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
        assert retry.accepted and retry.session_id == fresh.session_id
    hold.release()
    await _one_turn(authority, turns, sent)
    assert turns[0].text == "note"
    ran = [row for row in _rows(authority, authority.logical_owner(fresh.session_id)) if row["outcome"] == "completed"]
    assert len(ran) == 1
    second = await asyncio.to_thread(_inject, relay, "later", correlation_id=CORR2)
    assert second.accepted
