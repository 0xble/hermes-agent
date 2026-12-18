"""A convoyed state.db writer holds kanban spawns and names a pinned WAL checkpoint."""

import logging
import sqlite3
from contextlib import closing

import pytest

import persistence.sqlite._holder as holder_module
import persistence.sqlite._state.write as hsw
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.sessions import create_session


def test_slow_writer_acquire_marks_pressure_and_expires(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(hsw.time, "monotonic", lambda: clock["now"])
    hsw.note_writer_pressure(hsw.WRITER_PRESSURE_WAIT_S - 0.1)
    assert hsw.writer_pressure_remaining_s() == 0.0
    hsw.note_writer_pressure(hsw.WRITER_PRESSURE_WAIT_S)
    assert hsw.writer_pressure_remaining_s() == hsw.WRITER_PRESSURE_HOLD_S
    clock["now"] += hsw.WRITER_PRESSURE_HOLD_S + 1
    assert hsw.writer_pressure_remaining_s() == 0.0


@pytest.mark.parametrize("wait_s", [0.5, 20.0])
def test_refused_writer_mutex_marks_pressure_only_after_a_long_wait(monkeypatch, wait_s):
    now = 1000.0

    class BusyLock:
        def acquire(self, *, timeout):
            nonlocal now
            now += timeout
            return False

    monkeypatch.setattr(hsw.time, "monotonic", lambda: now)
    with pytest.raises(hsw.WriterMutexTimeout):
        with hsw.writer_mutex_until(BusyLock(), now + wait_s):
            pass
    assert (hsw.writer_pressure_remaining_s() > 0) is (wait_s >= hsw.WRITER_PRESSURE_WAIT_S)


def test_dispatch_holds_spawns_while_writer_is_convoyed(tmp_path, monkeypatch, all_assignees_spawnable):
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as kbd
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(kbd, "_system_memory_sample", dict)
    kb.init_db()
    spawned = []

    def spawn(task, workspace, board=None):
        spawned.append(task.id)
        return 42

    with kbc.connect() as conn:
        task = kb.create_task(conn, title="a", assignee="alice")
        hsw.note_writer_pressure(hsw.WRITER_PRESSURE_WAIT_S)
        held = kbd.dispatch_once(conn, spawn_fn=spawn)
        assert not spawned and held.writer_pressure
        assert "writer_pressure=1" in kbd.describe_suppression([held])
        assert kb.get_task(conn, task).status == "ready"
        monkeypatch.setattr(hsw, "_pressure_at", None)
        kbd.dispatch_once(conn, spawn_fn=spawn)
    assert spawned == [task]


@pytest.mark.parametrize("blocking", [True, False])
def test_busy_maintenance_connection_defers_the_checkpoint_to_its_holder(tmp_path, blocking):
    db = StoreHolder(tmp_path / "state.db")
    try:
        calls = []
        real = db._try_wal_checkpoint
        db._try_wal_checkpoint = lambda: (calls.append(db._checkpoint_deferred), real())[1]
        with db._maintenance_conn(blocking=blocking):
            real()  # a periodic checkpoint arriving while a merge holds the connection
            assert db._checkpoint_deferred is True
        assert calls == [True]  # the holder ran it on release
        assert db._checkpoint_deferred is False
    finally:
        db.close()


def test_deferred_checkpoint_runs_when_the_holder_exits_by_exception(tmp_path):
    db = StoreHolder(tmp_path / "state.db")
    try:
        calls = []
        real = db._try_wal_checkpoint
        db._try_wal_checkpoint = lambda: (calls.append(1), real())[1]
        with pytest.raises(RuntimeError):
            with db._maintenance_conn(blocking=True):
                real()
                raise RuntimeError("merge failed")
        assert calls == [1]
    finally:
        db.close()


def test_passive_checkpoint_reports_lag_until_reader_releases_snapshot(tmp_path, caplog, monkeypatch):
    db = StoreHolder(tmp_path / "state.db")
    try:
        assert db._wal_active
        monkeypatch.setattr(holder_module, "_CHECKPOINT_LAG_WARN_PAGES", 1)
        with closing(sqlite3.connect(db.db_path)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM sessions").fetchone()
            create_session(db, "while-pinned", "cli")
            with caplog.at_level(logging.WARNING, logger="hermes_state"):
                db._try_wal_checkpoint()
                db._try_wal_checkpoint()  # rate limited
            assert sum("check for a pinned read snapshot" in r.message for r in caplog.records) == 1
            reader.rollback()
        db._try_wal_checkpoint()
        with db._maintenance_conn() as conn:
            assert conn is not None
            busy, total, checkpointed = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        assert busy == 0 and total == checkpointed
    finally:
        db.close()
