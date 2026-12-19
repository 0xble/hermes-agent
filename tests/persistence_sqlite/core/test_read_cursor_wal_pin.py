"""A read that leaves a statement open must not pin the WAL read mark once its reader goes idle.

A SELECT cursor fetched once and never exhausted or closed keeps a WAL read mark while its pooled
connection sits idle, so the checkpoint stops at that mark and the WAL grows without bound. In
autocommit ``in_transaction`` is False and ``rollback()`` does not release it, so the pool closes
leaked cursors when it takes the connection back.
"""

import sqlite3

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state import readpool
from persistence.sqlite.conversation._store.sessions import create_session, get_session


@pytest.fixture()
def db(tmp_path):
    handle = StoreHolder(tmp_path / "state.db")
    for n in range(5):
        create_session(handle, f"s{n}", source="test")
    yield handle
    handle.close()


def _frames_pinned(db) -> int:
    """Frames a PASSIVE checkpoint could not backfill (0 when no reader pins the WAL)."""
    with db._lock:
        _busy, log, done = db._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    return log - done


def _write_past_the_pin(db):
    for n in range(5, 10):
        create_session(db, f"s{n}", source="test")


def test_reader_connections_are_tracking_connections(db):
    conn = db._checkout_read_conn()
    try:
        assert isinstance(conn, readpool.ReadConnection)
    finally:
        db._return_read_conn(conn)


def test_fetched_once_cursor_pins_until_the_reader_is_returned(db):
    conn = db._checkout_read_conn()
    cursor = conn.execute("SELECT id FROM sessions")
    cursor.fetchone()  # one row fetched, cursor neither exhausted nor closed
    _write_past_the_pin(db)
    assert _frames_pinned(db) > 0, "premise: an unfinished statement pins the WAL"

    db._return_read_conn(conn)

    assert _frames_pinned(db) == 0
    with pytest.raises(sqlite3.ProgrammingError):
        cursor.fetchone()


def test_read_ctx_releases_the_pin_when_the_caller_forgets_to_close(db):
    leaked = []  # a suspended generator or a stored cursor keeps the statement alive past the read
    with db._read_ctx() as conn:
        leaked.append(conn.execute("SELECT id FROM sessions"))
        leaked[0].fetchone()
        _write_past_the_pin(db)
        assert _frames_pinned(db) > 0, "premise: the live cursor pins the WAL"
    assert _frames_pinned(db) == 0


def test_pooled_reader_still_works_after_its_leaked_cursor_is_finished(db):
    leaked = []
    with db._read_ctx() as conn:
        leaked.append(conn.execute("SELECT id FROM sessions"))
        leaked[0].fetchone()
    with db._read_ctx() as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 5
    assert get_session(db, "s1") is not None


def test_loop_reader_releases_the_pin_when_the_loop_read_ends(db):
    conn = readpool.checkout_loop_reader(db)
    assert isinstance(conn, readpool.ReadConnection)
    cursor = conn.execute("SELECT id FROM sessions")
    cursor.fetchone()
    _write_past_the_pin(db)
    assert _frames_pinned(db) > 0

    readpool.return_loop_reader(db)

    assert _frames_pinned(db) == 0


def test_nested_read_keeps_the_outer_cursor_open(db):
    with db._read_ctx() as outer:
        cursor = outer.execute("SELECT id FROM sessions ORDER BY id")
        cursor.fetchone()
        with db._read_ctx() as inner:
            assert inner is outer
        assert cursor.fetchone() is not None


def test_executescript_cursor_is_tracked(db):
    conn = db._checkout_read_conn()
    try:
        cursor = conn.executescript("SELECT id FROM sessions;")
        assert cursor in conn._open_cursors
    finally:
        db._return_read_conn(conn)


def test_close_racing_the_last_loop_return_waits_for_cursor_cleanup(db, monkeypatch):
    conn = readpool.checkout_loop_reader(db)
    cursor = conn.execute("SELECT id FROM sessions")
    cursor.fetchone()
    seen = {}
    real_finish = readpool.finish_statements

    def finish_then_observe(c):
        db.close()  # shutdown lands while the last return is still closing cursors
        seen["conn_still_attached"] = db._loop_reader is conn
        real_finish(c)

    monkeypatch.setattr(readpool, "finish_statements", finish_then_observe)
    readpool.return_loop_reader(db)

    assert seen["conn_still_attached"], "close() must not detach the loop reader mid-cleanup"
    assert db._loop_reader is None
    with pytest.raises(sqlite3.ProgrammingError):
        cursor.fetchone()
