"""Relay obligations across Telegram DM topic transitions, with real gateway persistence."""
import asyncio

import pytest

from tests.gateway.test_session_relay_topic_wake import (
    CORR1, CORR2, _inject, _quiesce, _rows, _topic_key,
)
from tests.gateway import test_session_relay_topic_wake as wake
from tests.waiting import async_wait_until

topic_gateway = wake.topic_gateway

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")


class _DrainHold:
    """Holds every FIFO drain the authority would start until released, so a route change lands
    deterministically after a note committed and before any drain looks at it."""

    def __init__(self, monkeypatch, authority):
        self.original, self.held, self.open, self.holding = authority._schedule, [], set(), True
        monkeypatch.setattr(authority, "_schedule", self._schedule)

    def _schedule(self, ref):
        if self.holding and ref.session_id not in self.open:
            if ref not in self.held:
                self.held.append(ref)
            return
        self.original(ref)

    def release(self, owner=None):
        if owner is None:
            self.holding = False
        else:
            self.open.add(owner)
        refs = [ref for ref in self.held if owner is None or ref.session_id == owner]
        self.held = [ref for ref in self.held if ref not in refs]
        for ref in refs:
            self.original(ref)


async def _one_turn(authority, turns, sent):
    await async_wait_until(lambda: len(turns) == 1, timeout=15, what="the note's one turn")
    await _quiesce(authority)
    assert len(turns) == 1 and turns[0].internal  # a trusted note, never a human turn
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [False, True, "restart", "locked", "stop"])
async def test_a_handoff_release_after_commit_still_delivers_the_note(topic_gateway, monkeypatch, claimed):
    """Router loss 1: the topic's route is released (a handoff moved its conversation elsewhere)
    after the note committed and before its drain ran. The note belongs to the topic: it wakes the
    topic's next conversation once, and never pulls the handed-off conversation back into the topic."""
    runner, adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and turns == [] and hold.held
    key, owner = first.session_key, authority.logical_owner(first.session_id)
    if claimed and claimed != "restart":
        from gateway import session_ingress_context
        waiting, resume = asyncio.Event(), asyncio.Event()
        original = session_ingress_context.await_reconnecting_adapter

        async def before_restore(*args, **kwargs):
            waiting.set()
            await asyncio.wait_for(resume.wait(), 15)
            return await original(*args, **kwargs)

        monkeypatch.setattr(session_ingress_context, "await_reconnecting_adapter", before_restore)
        hold.release()
        await asyncio.wait_for(waiting.wait(), 15)
    # The handoff: topic 8 now routes to (and is bound to) the conversation, then topic 7 lets go.
    elsewhere = adapter.build_source(chat_id="42", chat_type="dm", user_id="42", thread_id="8")
    other_key = runner._session_key_for_source(elsewhere)
    await runner.async_session_store.get_or_create_session(elsewhere)
    moved = await asyncio.to_thread(runner.session_store.switch_session, other_key, first.session_id)
    assert moved is not None and moved.session_id == first.session_id
    authority.db.bind_telegram_topic(chat_id="42", thread_id="8", user_id="42", session_key=other_key,
                                     session_id=first.session_id, move_session=True)
    assert await asyncio.to_thread(runner.session_store.release_route, key, first.session_id)
    conflict = await asyncio.to_thread(_inject, relay, "changed", correlation_id=CORR1)
    assert not conflict.accepted and conflict.reason == "admission_conflict"
    assert runner.session_store.peek_session_id(key) is None
    if claimed == "restart":
        from gateway.run_runtime import recover_profile_native_sessions
        authority.sessions.clear()
        hold.held.clear()
        await recover_profile_native_sessions(runner, authority)
        assert hold.held
    elif claimed:
        if claimed == "locked":
            import hermes_state_runtime as runtime
            import sqlite3
            requeue = runtime.requeue_unstarted_claim
            attempts = []

            def busy_once(*args, **kwargs):
                attempts.append(kwargs["generation"])
                if len(attempts) == 1:
                    raise sqlite3.OperationalError("database is locked")
                return requeue(*args, **kwargs)

            monkeypatch.setattr(runtime, "requeue_unstarted_claim", busy_once)
        if claimed == "stop":
            from gateway.session_contract import SessionActor, SessionRef
            actor = SessionActor("human", authority.profile_id, frozenset({"session:control"}), "desktop")
            await authority.interrupt(actor, SessionRef(authority.profile_id, owner), authority.executing[owner])
        resume.set()
    hold.release()
    if claimed == "stop":
        await _quiesce(authority)
        assert not turns and _rows(authority, owner)[0]["outcome"] == "interrupted"
        return
    await _one_turn(authority, turns, sent)
    if claimed == "locked":
        assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert turns[0].text == "note"
    current = runner.session_store.peek_session_id(key)
    assert current not in (None, first.session_id)  # never pulled back from the topic it moved to
    assert runner.session_store.peek_session_id(other_key) == first.session_id
    assert _topic_key(runner, turns[0].source) == key
    assert not _rows(authority, owner)  # moved, never copied or cancelled
    row, = _rows(authority, authority.logical_owner(current))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


@pytest.mark.asyncio
async def test_a_note_into_an_older_topic_follows_a_reset_after_commit(topic_gateway, monkeypatch):
    """Router loss 2: a note into a topic an older session holds takes the keyed lane, whose
    internal snapshot of the session is not a caller pin. /new after commit moves it, not cancels it."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    old = await runner.async_session_store.get_or_create_session(source)
    authority.db.append_message(old.session_id, "user", "previous QA turn")
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and first.session_id == old.session_id
    fresh = await runner.async_session_store.reset_session(old.session_key)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert runner.session_store.peek_session_id(old.session_key) == fresh.session_id
    moved, = _rows(authority, authority.logical_owner(fresh.session_id))
    assert moved["outcome"] == "completed"
    envelope = moved["payload"]["native_text_v1"]
    assert "provenance" not in envelope and envelope["automation"]["relay_topic"] is True


@pytest.mark.asyncio
async def test_the_destination_ends_inside_the_move(topic_gateway, monkeypatch):
    from gateway import session_relay_topic
    runner, _adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    fresh = await runner.async_session_store.reset_session(first.session_key)
    move, expired = session_relay_topic._move_write, []

    def end_first(*args):
        if not expired:
            expired.append(args[-1])
            authority.db.end_session(args[-1], "session_reset")
        return move(*args)

    monkeypatch.setattr(session_relay_topic, "_move_write", end_first)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert expired == [fresh.session_id]
    current = runner.session_store.peek_session_id(first.session_key)
    assert current not in (first.session_id, fresh.session_id)
    row, = _rows(authority, authority.logical_owner(current))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


@pytest.mark.asyncio
async def test_a_transient_lock_while_a_note_moves_does_not_lose_it(topic_gateway, monkeypatch):
    """Router loss 3: each admission-ledger write the move needs meets one held writer. A held
    writer commits nothing, so it is retried, never read as a refusal of the note."""
    import sqlite3
    runner, _adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and turns == [] and hold.held
    await runner.async_session_store.reset_session(first.session_key)
    db, execute, locked = authority.db, authority.db._execute_write, set()

    def flaky(write, *args, **kwargs):
        kind = getattr(write, "__qualname__", "").split(".")[0]
        if kind in {"prepare_owned_write", "admit_session_input", "_move_write"}:
            if kind not in locked:
                locked.add(kind)
                raise sqlite3.OperationalError("database is locked")
        return execute(write, *args, **kwargs)

    monkeypatch.setattr(db, "_execute_write", flaky)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert "_move_write" in locked  # the move itself met the held writer and was retried


@pytest.mark.asyncio
async def test_a_note_moved_then_moved_back_runs_once(topic_gateway, monkeypatch):
    """Router loss 4: the note leaves A for B (/new), then a failed switch restores A before B's
    drain runs. The same note returns to A and runs there once; neither copy is cancelled unrun."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    store = runner.session_store
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and first.session_id == departed.session_id
    a = authority.logical_owner(departed.session_id)
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    hold.release(a)
    await async_wait_until(lambda: not [row for row in _rows(authority, a) if row["status"] == "queued"],
                           timeout=15, what="the note leaving A")
    assert await asyncio.to_thread(store.restore_route, departed, expected_session_id=fresh.session_id)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert store.peek_session_id(departed.session_key) == departed.session_id
    ran = [row for sid in {a, authority.logical_owner(fresh.session_id)} for row in _rows(authority, sid)]
    assert [row["outcome"] for row in ran if row["outcome"] != "cancelled"] == ["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["idle", "join", "heal"])
async def test_an_ended_topic_wake_drops_live_permissions_and_rebinds_the_topic(topic_gateway, monkeypatch, race):
    """A conversation the relay opens on an ended topic inherits neither the topic's live /yolo nor
    its binding: the binding names the new conversation, so no later turn heals back to the ended one."""
    from tools import approval
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    monkeypatch.setattr(runner, "_telegram_topic_mode_enabled", lambda source, **_: True)
    key = _topic_key(runner, source)
    old = await runner.async_session_store.get_or_create_session(source)
    db = authority.db
    db.append_message(old.session_id, "user", "previous QA turn")
    await asyncio.to_thread(runner._record_telegram_topic_binding, source, old)
    approval.enable_session_yolo(key)
    db.end_session(old.session_id, "session_reset")
    from gateway import session_relay_topic
    import threading
    store = runner.session_store
    if race == "join":
        ready, joined = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        create = store._get_or_create_session_impl

        def join_before_publish(*args, **kwargs):
            event = store._inflight_sessions[key].event
            wait = event.wait

            def join():
                joined.set()
                assert wait(10)

            monkeypatch.setattr(event, "wait", join)
            loop.call_soon_threadsafe(ready.set)
            assert joined.wait(10)
            return create(*args, **kwargs)

        monkeypatch.setattr(store, "_get_or_create_session_impl", join_before_publish)

        async def human():
            await asyncio.wait_for(ready.wait(), 10)
            entry = await runner.async_session_store.get_or_create_session(source)
            assert not approval.is_session_yolo_enabled(key)
            return entry.session_id

        participant = asyncio.create_task(human())
    if race == "heal":
        bind = session_relay_topic.bind_kept
        healed = []

        async def before_binding(runner_, source_, entry):
            healed.append(await runner._hmwa_heal_telegram_topic_binding(source_, entry, key))
            await bind(runner_, source_, entry)

        monkeypatch.setattr(session_relay_topic, "bind_kept", before_binding)
    try:
        first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
        assert first.accepted and first.session_id != old.session_id
        if race == "join":
            assert await participant == first.session_id
        if race == "heal":
            assert [entry.session_id for entry in healed] == [first.session_id]
        await _one_turn(authority, turns, sent)
        assert not approval.is_session_yolo_enabled(key)
        binding = db.get_telegram_topic_binding(chat_id="42", thread_id="7")
        assert binding and binding["session_id"] == first.session_id
    finally:
        approval.clear_session(key)


@pytest.mark.asyncio
async def test_a_route_change_after_the_drains_check_and_before_its_claim_keeps_the_note(topic_gateway, monkeypatch):
    """The drain checked the topic still routes to its conversation; /new lands before the claim
    commits. The claim refuses rather than start the note on the departed conversation, and the note
    then moves to the topic's new conversation and runs there once."""
    from gateway import session_envelope
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and first.session_id == departed.session_id and turns == []
    checked, original = [], session_envelope.check_native_route

    async def check_then_reset(runner_, payload, *args, **kwargs):
        result = await original(runner_, payload, *args, **kwargs)
        if not checked and (payload.get("native_text_v1") or {}).get("automation", {}).get("follows_topic"):
            checked.append(True)
            await runner.async_session_store.reset_session(departed.session_key)
        return result

    monkeypatch.setattr(session_envelope, "check_native_route", check_then_reset)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert checked
    current = runner.session_store.peek_session_id(departed.session_key)
    assert current != departed.session_id
    assert _topic_key(runner, turns[0].source) == departed.session_key
    assert not _rows(authority, authority.logical_owner(departed.session_id))
    row, = _rows(authority, authority.logical_owner(current))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


@pytest.mark.asyncio
async def test_a_retry_on_the_new_conversation_then_a_rollback_runs_the_note_once(topic_gateway, monkeypatch):
    """A copy of the wake cancelled as a duplicate never blocks the live copy: A's note retires as
    B's twin after /new, then a failed switch restores A. B's copy moves back to A and runs once."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    store = runner.session_store
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    a = authority.logical_owner(departed.session_id)
    assert first.accepted and first.session_id == departed.session_id
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    b = authority.logical_owner(fresh.session_id)
    retry = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert retry.accepted and retry.session_id == fresh.session_id
    assert [row["status"] for sid in (a, b) for row in _rows(authority, sid)].count("queued") == 1
    hold.release(a)
    await async_wait_until(lambda: [row["outcome"] for row in _rows(authority, a)] == ["cancelled"],
                           timeout=15, what="A's copy retiring as B's twin")
    assert await asyncio.to_thread(store.restore_route, departed, expected_session_id=fresh.session_id)
    hold.release()
    await _one_turn(authority, turns, sent)
    ran = [row for sid in {a, b} for row in _rows(authority, sid)]
    assert [row["outcome"] for row in ran if row["outcome"] != "cancelled"] == ["completed"], ran


@pytest.mark.asyncio
async def test_a_moving_note_never_overfills_the_destination_queue(topic_gateway, monkeypatch):
    """The move honours the destination FIFO's cap: at the cap it waits, then moves once there is
    room, so the queue never holds more than the cap and the note still runs."""
    import hermes_state_runtime
    from gateway import session_relay_topic
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    a = authority.logical_owner(departed.session_id)
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    b = authority.logical_owner(fresh.session_id)
    second = await asyncio.to_thread(_inject, relay, "other note", correlation_id=CORR2)
    assert first.accepted and second.accepted and second.session_id == fresh.session_id
    monkeypatch.setattr(hermes_state_runtime, "ADMISSION_QUEUE_MAX", 1)
    outcomes, move = [], session_relay_topic._move_write

    def recorded(*args, **kwargs):
        outcomes.append(move(*args, **kwargs))
        return outcomes[-1]

    monkeypatch.setattr(session_relay_topic, "_move_write", recorded)
    hold.release(a)
    await async_wait_until(lambda: "full" in outcomes, timeout=15, what="the move meeting a full queue")
    assert len([row for row in _rows(authority, b) if row["status"] == "queued"]) == 1
    assert [row["status"] for row in _rows(authority, a)] == ["queued"]  # waiting, not refused
    hold.release()
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="both notes")
    await _quiesce(authority)
    assert sorted(turn.text for turn in turns) == ["note", "other note"]
    assert sorted(row["outcome"] for row in _rows(authority, b)) == ["completed", "completed"]
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [True, False])
@pytest.mark.parametrize("handoff", [True, False])
async def test_a_pinned_note_on_a_released_topic_never_strands_the_next_note(topic_gateway, monkeypatch, handoff,
                                                                              history):
    """The topic's route is released, by a handoff or bare, while a pinned note and an unpinned
    note wait on it. Neither is stranded: the unpinned note runs once on the topic, and the pinned
    one runs only on its own conversation, else it is refused."""
    runner, adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    key = departed.session_key
    if history:  # an existing topic: its notes take the keyed lane
        authority.db.append_message(departed.session_id, "user", "previous QA turn")
    hold = _DrainHold(monkeypatch, authority)
    pinned = await asyncio.to_thread(lambda: relay.inject_message(
        "pinned", session_key=key, expected_session_id=departed.session_id, await_dispatch=True,
        correlation_id=CORR1).result(timeout=20))
    loose = await asyncio.to_thread(_inject, relay, "loose", correlation_id=CORR2)
    assert pinned.accepted and loose.accepted and loose.session_id == departed.session_id
    if handoff:
        elsewhere = adapter.build_source(chat_id="42", chat_type="dm", user_id="42", thread_id="8")
        other_key = runner._session_key_for_source(elsewhere)
        await runner.async_session_store.get_or_create_session(elsewhere)
        assert await asyncio.to_thread(runner.session_store.switch_session, other_key, departed.session_id)
        authority.db.bind_telegram_topic(chat_id="42", thread_id="8", user_id="42", session_key=other_key,
                                         session_id=departed.session_id, move_session=True)
    assert await asyncio.to_thread(runner.session_store.release_route, key, departed.session_id)
    hold.release()
    a = authority.logical_owner(departed.session_id)
    await async_wait_until(lambda: not [row for row in _rows(authority, a) if row["status"] != "terminal"],
                           timeout=15, what="both notes settling")
    await async_wait_until(lambda: "loose" in [turn.text for turn in turns], timeout=15, what="the loose note")
    await _quiesce(authority)
    assert all(_topic_key(runner, turn.source) == key for turn in turns)
    current = runner.session_store.peek_session_id(key)
    ran = [row for sid in {a, authority.logical_owner(current)} for row in _rows(authority, sid)]
    by_text = {row["payload"]["text"]: row for row in ran}
    assert by_text["loose"]["outcome"] == "completed"
    if by_text["pinned"]["outcome"] == "completed":
        assert by_text["pinned"]["target_session_id"] == a  # ran on its own conversation only
    else:
        assert by_text["pinned"]["outcome"] == "cancelled" and "pinned" not in [turn.text for turn in turns]
    if handoff:
        assert current not in (None, departed.session_id)
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_a_note_on_a_suspended_topic_moves_to_its_next_conversation(topic_gateway, monkeypatch):
    """/stop suspends the topic's conversation after the note committed. The note neither retries
    against the suspended route forever nor runs there: it opens the topic's next conversation once."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and first.session_id == departed.session_id
    assert await asyncio.to_thread(runner.session_store.suspend_session, departed.session_key)
    hold.release()
    await _one_turn(authority, turns, sent)
    current = runner.session_store.lookup_by_session_key(departed.session_key)
    assert current.session_id != departed.session_id and not current.suspended
    row, = _rows(authority, authority.logical_owner(current.session_id))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


@pytest.mark.asyncio
async def test_a_late_topic_binding_never_reverses_a_newer_reset(topic_gateway, monkeypatch):
    """The relay binds the topic to the conversation it opened. A /new that rebinds the topic
    before that write lands wins: the late write is dropped, so no turn heals back to the ended one."""
    from gateway import session_relay_topic
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    monkeypatch.setattr(runner, "_telegram_topic_mode_enabled", lambda source, **_: True)
    key = _topic_key(runner, source)
    bind, reset = session_relay_topic.bind_kept, []

    async def late(runner_, source_, entry):
        # /new lands (route then binding, as the slash command does) before the relay's write.
        fresh = await runner.async_session_store.reset_session(key)
        await asyncio.to_thread(runner._record_telegram_topic_binding, source, fresh)
        reset.append(fresh)
        await bind(runner_, source_, entry)

    monkeypatch.setattr(session_relay_topic, "bind_kept", late)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and reset
    binding = authority.db.get_telegram_topic_binding(chat_id="42", thread_id="7")
    assert binding and binding["session_id"] == reset[0].session_id != first.session_id
    await _one_turn(authority, turns, sent)


@pytest.mark.asyncio
async def test_a_retry_that_ran_after_a_reset_never_runs_again_after_a_rollback(topic_gateway, monkeypatch):
    """The note waits on A, /new moves the topic to B and the retry runs there. A failed switch then
    restores A: A's copy of the same wake never runs a second time."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    store = runner.session_store
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    a = authority.logical_owner(departed.session_id)
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    retry = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and retry.accepted and retry.session_id == fresh.session_id
    hold.release(authority.logical_owner(fresh.session_id))
    await _one_turn(authority, turns, sent)
    assert await asyncio.to_thread(store.restore_route, departed, expected_session_id=fresh.session_id)
    hold.release()
    await async_wait_until(lambda: not [row for row in _rows(authority, a) if row["status"] == "queued"],
                           timeout=15, what="A's copy settling")
    await _quiesce(authority)
    assert len(turns) == 1
    assert [row["outcome"] for row in _rows(authority, a)] == ["cancelled"]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 2])
async def test_a_rollback_before_the_retarget_keeps_the_note(topic_gateway, monkeypatch, count):
    """The head's route conflicted twice (/new moved the topic), then a failed switch restored A
    before the retarget read the route. The topic names A again: the note runs there, never cancelled."""
    from gateway import session_relay_topic
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    store = runner.session_store
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    original, restored = session_relay_topic.retarget, []

    async def rollback_first(authority_, ref, row):
        nonlocal fresh
        if len(restored) < count:
            restored.append(await asyncio.to_thread(store.restore_route, departed,
                                                    expected_session_id=fresh.session_id))
        result = await original(authority_, ref, row)
        if len(restored) < count:
            fresh = await runner.async_session_store.reset_session(departed.session_key)
        return result

    monkeypatch.setattr(session_relay_topic, "retarget", rollback_first)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert restored == [True] * count
    row, = _rows(authority, authority.logical_owner(departed.session_id))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


def _after_route_check(monkeypatch, change):
    """Run *change* once, after the drain's route check of a relay note and before its claim."""
    from gateway import session_envelope
    checked, original = [], session_envelope.check_native_route

    async def check_then_change(runner_, payload, *args, **kwargs):
        result = await original(runner_, payload, *args, **kwargs)
        if not checked and "automation" in payload.get("native_text_v1", {}):
            checked.append(True)
            await change()
        return result

    monkeypatch.setattr(session_envelope, "check_native_route", check_then_change)
    return checked


@pytest.mark.asyncio
@pytest.mark.parametrize("end", [True, False])
async def test_a_suspension_after_the_drains_check_never_runs_the_note_there(topic_gateway, monkeypatch, end):
    """/stop suspends the topic's conversation after the drain checked its route and before the
    claim: the note runs once on the topic's next conversation, never on the suspended one."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and first.session_id == departed.session_id

    async def suspend():
        if end:
            authority.db.end_session(departed.session_id, "session_reset")
        else:
            assert await asyncio.to_thread(runner.session_store.suspend_session, departed.session_key)
    checked = _after_route_check(monkeypatch, suspend)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert checked
    current = runner.session_store.lookup_by_session_key(departed.session_key)
    assert current.session_id != departed.session_id and not current.suspended
    assert not _rows(authority, authority.logical_owner(departed.session_id))
    row, = _rows(authority, authority.logical_owner(current.session_id))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


@pytest.mark.asyncio
async def test_scheduled_keyed_lock_reclaims_before_returning(topic_gateway, monkeypatch):
    import sqlite3
    from hermes_constants import get_hermes_home
    runner, _adapter, authority, _relay, _desk, source, sent, turns = topic_gateway
    old = await runner.async_session_store.get_or_create_session(source)
    authority.db.end_session(old.session_id, "session_reset")
    attempted = []

    async def busy(*args, **kwargs):
        attempted.append(runner.session_store.peek_session_id(old.session_key))
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(authority, "admit_automation", busy)
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        await runner._dispatch_plugin_message_injection(session_key=old.session_key, content="note",
            plugin_id="session-relay", plugin_home=get_hermes_home())
    assert len(attempted) == 1 and attempted[0] not in (None, old.session_id)
    assert runner.session_store.peek_session_id(old.session_key) is None
    assert authority.db.get_session(attempted[0]) is None
    assert authority.db.get_telegram_topic_binding(chat_id="42", thread_id="7") is None
    assert turns == sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [False, True])
async def test_a_pinned_note_never_runs_after_a_reset_between_check_and_claim(topic_gateway, monkeypatch, claimed):
    """/new lands after the drain checked a pinned note's route and before its claim: the pin never
    runs on the departed conversation's topic. It is refused, and nothing runs."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    pinned = await asyncio.to_thread(lambda: relay.inject_message(
        "pinned", session_key=departed.session_key, expected_session_id=departed.session_id,
        await_dispatch=True, correlation_id=CORR1).result(timeout=20))
    assert pinned.accepted

    async def reset():
        await runner.async_session_store.reset_session(departed.session_key)
    if claimed:
        from gateway import session_ingress_context
        checked = []
        original = session_ingress_context.await_reconnecting_adapter

        async def reset_before_restore(*args, **kwargs):
            checked.append(True)
            await reset()
            return await original(*args, **kwargs)

        monkeypatch.setattr(session_ingress_context, "await_reconnecting_adapter", reset_before_restore)
    else:
        checked = _after_route_check(monkeypatch, reset)
    hold.release()
    a = authority.logical_owner(departed.session_id)
    await async_wait_until(lambda: [row["outcome"] for row in _rows(authority, a)] == ["cancelled"],
                           timeout=15, what="the pinned note's refusal")
    await _quiesce(authority)
    assert checked and turns == [] and not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_other_text_under_an_accepted_correlation_never_replaces_the_note(topic_gateway, monkeypatch):
    """After /new, a retry under the same correlation ID with other text is refused: the accepted
    note keeps its place and runs once with its own text."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    other = await asyncio.to_thread(_inject, relay, "other text", correlation_id=CORR1)
    assert first.accepted and not other.accepted and other.reason == "admission_conflict"
    assert not _rows(authority, authority.logical_owner(fresh.session_id))
    hold.release()
    await _one_turn(authority, turns, sent)
    assert turns[0].text == "note"


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", [False, True])
async def test_incompatible_pin_cannot_replace_the_topic_obligation(topic_gateway, monkeypatch, reset):
    runner, _adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted
    key = first.session_key
    if reset:
        await runner.async_session_store.reset_session(key)
    current = runner.session_store.peek_session_id(key)

    def retry():
        return relay.inject_message("note", session_key=key, expected_session_id=current,
                                    await_dispatch=True, correlation_id=CORR1).result(timeout=20)

    result = await asyncio.to_thread(retry)
    assert result.settled and not result.accepted
    fresh = await runner.async_session_store.reset_session(key)
    hold.release()
    await _one_turn(authority, turns, sent)
    row, = _rows(authority, authority.logical_owner(fresh.session_id))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


@pytest.mark.asyncio
async def test_a_retry_of_a_cancelled_pinned_note_is_not_adopted(topic_gateway, monkeypatch):
    """A pinned note is refused once /new moved its topic; a failed switch then restores its
    conversation. A retry of the same wake reports the cancellation, never a false adoption."""
    runner, _adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    store = runner.session_store
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)

    def pinned_inject():
        return relay.inject_message("pinned", session_key=departed.session_key,
                                    expected_session_id=departed.session_id, await_dispatch=True,
                                    correlation_id=CORR1).result(timeout=20)
    assert (await asyncio.to_thread(pinned_inject)).accepted
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    hold.release()
    a = authority.logical_owner(departed.session_id)
    await async_wait_until(lambda: [row["outcome"] for row in _rows(authority, a)] == ["cancelled"],
                           timeout=15, what="the pinned note's refusal")
    assert await asyncio.to_thread(store.restore_route, departed, expected_session_id=fresh.session_id)
    again = await asyncio.to_thread(pinned_inject)
    assert not again.accepted and again.reason == "cancelled" and not again.safe_to_retry
    await _quiesce(authority)
    assert turns == []

@pytest.mark.asyncio
async def test_a_retired_turn_still_spends_its_correlation(topic_gateway):
    from hermes_state_mutation_retirement import retire_terminal_receipts
    runner, _, authority, relay, _, _, sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    await _one_turn(authority, turns, sent)
    await runner.async_session_store.reset_session(first.session_key)
    owner = authority.logical_owner(first.session_id)
    authority.db._execute_write(lambda conn: retire_terminal_receipts(conn, [owner]))
    retry = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    await _quiesce(authority)
    assert not retry.accepted and not retry.safe_to_retry and len(turns) == 1


@pytest.mark.asyncio
async def test_transfer_schedules_even_if_old_queue_refresh_is_locked(topic_gateway, monkeypatch):
    import sqlite3
    runner, _, authority, relay, _, _, sent, turns = topic_gateway
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    await runner.async_session_store.reset_session(first.session_key)
    owner = authority.logical_owner(first.session_id)
    publish = authority._publish_pending
    faults = []

    def locked(ref):
        if ref.session_id == owner and not faults:
            faults.append(ref)
            raise sqlite3.OperationalError("database is locked")
        return publish(ref)

    monkeypatch.setattr(authority, "_publish_pending", locked)
    retry = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert faults and retry.accepted and authority.logical_owner(retry.session_id) in {r.session_id for r in hold.held}
    hold.release()
    await _one_turn(authority, turns, sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["ended", "reconnect"])
async def test_revalidate_after_claim(topic_gateway, monkeypatch, boundary):
    from gateway import session_ingress_context
    import sqlite3
    runner, adapter, authority, relay, _, _, sent, turns = topic_gateway
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    original = session_ingress_context.await_reconnecting_adapter
    checked, absent = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    resolve = runner._delivery_adapter_for

    def observe(origin):
        result = resolve(origin)
        if result is None and checked.is_set():
            loop.call_soon_threadsafe(absent.set)
        return result

    monkeypatch.setattr(runner, "_delivery_adapter_for", observe)

    async def at_dispatch(*args, **kwargs):
        if not checked.is_set():
            if boundary == "ended":
                authority.db.end_session(first.session_id, "session_reset")
                get = authority.db.get_session

                def locked(sid, *args, **kwargs):
                    monkeypatch.setattr(authority.db, "get_session", get)
                    raise sqlite3.OperationalError("database is locked")

                monkeypatch.setattr(authority.db, "get_session", locked)
            else:
                runner.adapters.clear()
            checked.set()
        await original(*args, **kwargs)

    monkeypatch.setattr(session_ingress_context, "await_reconnecting_adapter", at_dispatch)
    hold.release()
    await asyncio.wait_for(checked.wait(), 10)
    if boundary == "reconnect":
        try:
            await async_wait_until(lambda: turns or absent.is_set(), timeout=5, what="dispatch or adapter wait")
            assert not turns
        finally:
            runner.adapters[adapter.platform] = adapter
    await _one_turn(authority, turns, sent)
    if boundary == "ended":
        assert turns[0]._relay_execution_entry.session_id != first.session_id


@pytest.mark.asyncio
async def test_frozen_turn_cannot_restore_departed_permission(topic_gateway, monkeypatch):
    from tools import approval
    from gateway import run_turn_prepare
    runner, _, authority, relay, _, source, sent, turns = topic_gateway
    original = await runner.async_session_store.get_or_create_session(source)
    original.yolo = True
    original.is_fresh_reset = True
    await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    await _one_turn(authority, turns, sent)
    event = turns[0]
    frozen = event._relay_execution_entry
    assert frozen.yolo is True
    assert frozen.is_fresh_reset and not original.is_fresh_reset
    key = original.session_key
    await runner.async_session_store.reset_session(key)
    approval.clear_session(key)

    class Prepared(Exception):
        pass

    def prepared(*args):
        raise Prepared

    monkeypatch.setattr(run_turn_prepare, "build_session_context", prepared)
    try:
        with pytest.raises(Prepared):
            await runner._hmwa_prepare_turn(event, source, frozen, key, key, 1)
        assert not approval.is_session_yolo_enabled(key)
    finally:
        approval.clear_session(key)

@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["binding_lock", "joined_refusal", "delayed_reclaim"])
async def test_retained_route_publishes_binding(topic_gateway, monkeypatch, race):
    import sqlite3
    from hermes_state_runtime import RuntimeStoreError
    runner, _, authority, relay, _, source, sent, turns = topic_gateway
    monkeypatch.setattr(runner, "_telegram_topic_mode_enabled", lambda source, **_: True)
    old = await runner.async_session_store.get_or_create_session(source)
    await asyncio.to_thread(runner._record_telegram_topic_binding, source, old)
    authority.db.end_session(old.session_id, "session_reset")
    record = runner._record_telegram_topic_binding
    if race == "binding_lock":
        def locked(*args):
            monkeypatch.setattr(runner, "_record_telegram_topic_binding", record)
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(runner, "_record_telegram_topic_binding", locked)
    else:
        if race == "delayed_reclaim":
            discard = authority.db.discard_unused_session

            def busy(*args, **kwargs):
                monkeypatch.setattr(authority.db, "discard_unused_session", discard)
                raise sqlite3.OperationalError("database is locked")

            monkeypatch.setattr(authority.db, "discard_unused_session", busy)
        admit = authority.admit_automation

        async def join(*args, **kwargs):
            monkeypatch.setattr(authority, "admit_automation", admit)
            receipt = await asyncio.to_thread(lambda: relay.inject_message(
                "joined", session_key=old.session_key, await_dispatch=True, correlation_id=CORR2).result(timeout=15))
            assert receipt.accepted
            raise RuntimeStoreError("queue_full")

        monkeypatch.setattr(authority, "admit_automation", join)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert result.accepted == (race == "binding_lock")
    await _one_turn(authority, turns, sent)
    await async_wait_until(lambda: not runner._telegram_topic_publication_token(source)[0],
                           timeout=10, what="binding publication")
    current = runner.session_store.peek_session_id(old.session_key)
    assert current != old.session_id
    assert authority.db.get_telegram_topic_binding(chat_id="42", thread_id="7")["session_id"] == current
