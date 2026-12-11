"""An overflow reader waits briefly for a returned pooled slot instead of taking the writer mutex.

With every pooled reader checked out, the next read used to fall straight onto the writer connection
under ``StoreHolder._lock``, and every writer queued behind it. It now waits up to ``_READ_POOL_WAIT_S``
for a slot first. Nested reads on one thread reuse that thread's reader, so the wait can never be on
itself. A read that still degrades names its call site on ``_writer_owner``, so a refused writer
reports the reader instead of an untracked holder. Ported from NousResearch/hermes-agent#164622.
"""

import logging
import threading
import time

import pytest

import hermes_loop_guard
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state import readpool
from persistence.sqlite._state.write import WriterMutexTimeout, describe_site
from persistence.sqlite.conversation._store.sessions import create_session, get_session


@pytest.fixture()
def db(tmp_path):
    handle = StoreHolder(tmp_path / "state.db")
    create_session(handle, "s1", "test")
    yield handle
    handle.close()


def _return_read_conn(db, conn):
    db._read_pool.put_nowait(conn)
    db._read_budget.notify_slot_returned()


def _hold_every_reader(db):
    held = [db._checkout_read_conn() for _ in range(readpool._READ_POOL_MAX)]
    assert all(conn is not None for conn in held)
    return held


def test_overflow_reader_waits_for_a_returned_slot_while_the_writer_is_held(db, monkeypatch, caplog):
    held = _hold_every_reader(db)
    entered_wait = threading.Event()
    real_wait = readpool.wait_for_slot_since

    def tracked_wait(seen, timeout_s):
        entered_wait.set()
        return real_wait(seen, timeout_s)

    monkeypatch.setattr(readpool, "wait_for_slot_since", tracked_wait)
    writer_locked, release_writer, reader_done = threading.Event(), threading.Event(), threading.Event()
    result = []

    def hold_writer():
        with db._lock:
            writer_locked.set()
            release_writer.wait(timeout=5.0)

    def overflow_reader():
        result.append(get_session(db, "s1"))
        reader_done.set()

    writer = threading.Thread(target=hold_writer)
    reader = threading.Thread(target=overflow_reader)
    readpool._pool_exhaustion_warned_at.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_state"):
            writer.start()
            assert writer_locked.wait(timeout=2.0)
            reader.start()
            assert entered_wait.wait(timeout=2.0)
            _return_read_conn(db, held.pop())
            # Served by the returned pooled reader while the writer mutex is still held.
            assert reader_done.wait(timeout=2.0)
            assert result and result[0] is not None
    finally:
        release_writer.set()
        writer.join(timeout=5.0)
        reader.join(timeout=5.0)
        for conn in held:
            db._close_read_conn(conn)
    assert [r for r in caplog.records if "read pool at capacity" in r.getMessage()] == []


def test_overflow_reader_degrades_after_the_bounded_wait(db, monkeypatch, caplog):
    held = _hold_every_reader(db)
    monkeypatch.setattr(readpool, "_READ_POOL_WAIT_S", 0.05)
    readpool._pool_exhaustion_warned_at.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_state"):
            started = time.monotonic()
            assert get_session(db, "s1") is not None  # served on the writer connection
            assert time.monotonic() - started >= 0.05
    finally:
        for conn in held:
            db._close_read_conn(conn)
    assert len([r for r in caplog.records if "read pool at capacity" in r.getMessage()]) == 1


def test_loop_thread_and_pooled_only_reads_never_wait(db, monkeypatch):
    held = _hold_every_reader(db)
    monkeypatch.setattr(readpool, "_READ_POOL_WAIT_S", 5.0)
    waits = []
    monkeypatch.setattr(readpool, "wait_for_slot_since", lambda *a: waits.append(a) or False)
    try:
        with db._read_ctx(pooled_only=True) as conn:
            assert conn is None
        hermes_loop_guard.set_loop_thread(threading.get_ident())
        try:
            assert get_session(db, "s1") is not None  # the loop reader, not a wait
        finally:
            hermes_loop_guard.set_loop_thread(None)
    finally:
        for conn in held:
            db._close_read_conn(conn)
    assert waits == []


def test_nested_read_reuses_the_threads_reader_at_the_ceiling(db, monkeypatch):
    held = [db._checkout_read_conn() for _ in range(readpool._READ_POOL_MAX - 1)]
    monkeypatch.setattr(readpool, "_READ_POOL_WAIT_S", 5.0)
    try:
        started = time.monotonic()
        with db._read_ctx() as outer:
            with db._read_ctx() as inner:
                assert inner is outer
                assert inner.execute("SELECT id FROM sessions WHERE id = 's1'").fetchone()[0] == "s1"
        assert time.monotonic() - started < 1.0
    finally:
        for conn in held:
            db._close_read_conn(conn)


def test_overlapping_same_thread_reads_return_the_reader_on_the_last_exit(db):
    first, second = db._read_ctx(), db._read_ctx()
    c1, c2 = first.__enter__(), second.__enter__()
    assert c1 is c2
    first.__exit__(None, None, None)
    assert db._read_pool.empty()
    assert c2.execute("SELECT id FROM sessions WHERE id = 's1'").fetchone()[0] == "s1"
    second.__exit__(None, None, None)
    assert not db._read_pool.empty()


def test_fallback_read_names_itself_to_a_refused_writer(db, monkeypatch, caplog):
    monkeypatch.setattr(db, "_wal_active", True)
    monkeypatch.setattr(db._read_budget, "acquire", lambda requester: False)
    monkeypatch.setattr(readpool, "_READ_POOL_WAIT_S", 0.0)
    monkeypatch.setattr(db, "_WRITE_PATIENCE_S", 0.05)
    inside, release = threading.Event(), threading.Event()
    owners = []

    def slow_fallback_reader():
        with db._read_ctx() as conn:
            owners.append(db._writer_owner)
            inside.set()
            release.wait(timeout=5.0)
            conn.execute("SELECT 1").fetchone()

    reader = threading.Thread(target=slow_fallback_reader, name="test-fallback-reader")
    reader.start()
    try:
        assert inside.wait(timeout=2.0)
        thread_name, site, _ = owners[0]
        assert thread_name == "test-fallback-reader"
        assert "slow_fallback_reader" in describe_site(site)
        with caplog.at_level(logging.WARNING, logger="hermes_state"):
            with pytest.raises(WriterMutexTimeout):
                db._execute_write(lambda conn: None)
    finally:
        release.set()
        reader.join(timeout=5.0)
    assert db._writer_owner is None
    logs = [r.getMessage() for r in caplog.records if "writer mutex unavailable" in r.getMessage()]
    assert logs and "slow_fallback_reader" in logs[0] and "untracked holder" not in logs[0]


def test_a_slot_returned_before_the_wait_is_not_lost():
    seen = readpool.slot_generation()
    readpool.notify_slot_returned()
    assert readpool.wait_for_slot_since(seen, 0.0) is True


def test_nested_read_inside_a_degraded_read_reuses_the_writer_instead_of_deadlocking(db, monkeypatch):
    held = _hold_every_reader(db)
    monkeypatch.setattr(readpool, "_READ_POOL_WAIT_S", 0.05)
    result = []

    def outer_then_nested():
        with db._read_ctx() as outer:
            with db._read_ctx() as inner:
                result.append(inner is outer)

    worker = threading.Thread(target=outer_then_nested, daemon=True)
    worker.start()
    worker.join(timeout=5.0)
    try:
        assert not worker.is_alive(), "nested read on the degraded path hung on the writer lock"
        assert result == [True]
    finally:
        for conn in held:
            _return_read_conn(db, conn)


def test_a_slot_returned_during_the_last_attempt_is_retried_after_the_deadline(db, monkeypatch):
    held = _hold_every_reader(db)
    spare = held.pop()
    monkeypatch.setattr(readpool, "_READ_POOL_WAIT_S", 0.0)
    generation = readpool.slot_generation()
    _return_read_conn(db, spare)  # returned after the caller captured ``generation``, past the deadline
    try:
        conn = readpool.wait_for_read_conn(db, generation)
        assert conn is not None
        _return_read_conn(db, conn)
    finally:
        for conn in held:
            _return_read_conn(db, conn)


def test_refused_process_permit_does_not_wake_its_own_waiter(db, monkeypatch):
    budget = db._read_budget
    monkeypatch.setattr(budget, "_acquire_process_permit", lambda: False)
    monkeypatch.setattr(readpool, "_fd_headroom_ok", lambda: True)
    before = readpool.slot_generation()
    assert budget.acquire(db) is False
    assert readpool.slot_generation() == before
