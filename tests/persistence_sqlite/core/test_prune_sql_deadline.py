"""Retention deadlines cover pending cleanup and one expensive FTS-trigger SQL step."""
from contextlib import closing
from datetime import datetime
import time
import sqlite3
import subprocess
import sys
import threading

import pytest

from tests.persistence_sqlite.core._prune_db import SessionDB, _media_root
from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX, retire_prunable
from persistence.sqlite.conversation._store.deletion import stage_delete
from tests.persistence_sqlite.core.test_prune_pass_bounds import _old_ended

# The fork suite ran under this directory-wide fixture: admission open, no configured window.
pytestmark = pytest.mark.usefixtures("_open_auto_maintenance_window")


def _slow_delete(db):
    # Real SQLite VM work inside the messages DELETE, as FTS delete triggers perform.
    # No sleep/UDF: the progress handler must interrupt the actual statement.
    db._execute_write(lambda conn: conn.execute("""
        CREATE TRIGGER expensive_delete BEFORE DELETE ON messages BEGIN
          SELECT (WITH RECURSIVE work(n) AS
            (SELECT 1 UNION ALL SELECT n+1 FROM work WHERE n < 5000000)
            SELECT sum(n) FROM work);
        END
    """))


@pytest.mark.parametrize("spec", [None, "", "02:00-05:00"])
def test_admitted_prune_has_no_expired_fallback_deadline(tmp_path, monkeypatch, spec):
    """An always-open admission policy must not inherit a closed fallback window."""
    import hermes_time
    import hermes_cli.maintenance_window as window

    monkeypatch.setattr(window, "deletion_window_spec", lambda: spec)
    monkeypatch.setattr(hermes_time, "now", lambda: datetime(2026, 11, 10, 6))
    transcripts = tmp_path / "configured-transcripts"
    transcripts.mkdir()
    transcript = transcripts / "old.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    with closing(SessionDB(tmp_path / "state.db")) as db:
        _old_ended(db, "old")
        assert db.prune_sessions(older_than_days=90, sessions_dir=transcripts,
                                 within_deletion_window=True) == 1
        assert db.get_session("old") is None
        assert not transcript.exists()


def test_invalid_window_is_normalized_once_for_prune_deadline(monkeypatch, caplog):
    import hermes_time
    import hermes_cli.maintenance_window as window
    from persistence.sqlite.admin.prune_budget import PruneBudget

    monkeypatch.setattr(window, "deletion_window_spec", lambda: "not-a-window")
    monkeypatch.setattr(window, "deletion_window_open",
                        lambda: window.window_contains(window.deletion_window_spec(), hermes_time.now()))
    monkeypatch.setattr(hermes_time, "now", lambda: datetime(2026, 11, 10, 3))
    with caplog.at_level("WARNING", logger="hermes_cli.maintenance_window"):
        PruneBudget(within_window=True, max_seconds=10)
    warnings = [record for record in caplog.records if "deletion_window" in record.getMessage()]
    assert len(warnings) == 1


@pytest.mark.parametrize("pending", [False, True])
def test_window_end_interrupts_inflight_cleanup_and_next_pass_resumes(tmp_path, monkeypatch, pending):
    import hermes_time
    import hermes_cli.maintenance_window as window
    # A real 05:00-06:00 window ending shortly, no --now or user configuration change.
    monkeypatch.setattr(window, "deletion_window_spec", lambda: "05:00-06:00")
    monkeypatch.setattr(hermes_time, "now", lambda: datetime(2026, 11, 10, 5, 59, 59, 800000))
    with closing(SessionDB(tmp_path / "state.db")) as db:
        _old_ended(db, "old")
        if pending:
            def stage(conn):
                retire_prunable(conn, ["old"], defer_messages=True, media_root=_media_root())
                stage_delete(conn, ["old"])
            db._execute_write(stage)
        _slow_delete(db)
        deleted_ids = []
        started = time.monotonic()
        deleted = db.prune_sessions(older_than_days=90, within_deletion_window=True, deleted_ids=deleted_ids)
        assert time.monotonic() - started < 2
        # Interrupted page rolls back, but the committed visibility fence survives.
        assert db._read_one("SELECT count(*) FROM messages WHERE session_id='old'")[0] == 1
        assert db.get_meta(RETIRED_PREFIX + "old") is not None
        assert deleted == (0 if pending else 1)
        assert deleted_ids == ([] if pending else ["old"])
        # Ordinary writes are not contaminated by this pass's progress handler/busy timeout.
        db.set_meta("foreground", "ok")
        db._execute_write(lambda conn: conn.execute("DROP TRIGGER expensive_delete"))
        monkeypatch.setattr(hermes_time, "now", lambda: datetime(2026, 11, 11, 5, 1))
        assert db.prune_sessions(older_than_days=90, within_deletion_window=True) == 0
        assert db._read_one("SELECT count(*) FROM messages WHERE session_id='old'")[0] == 0
        assert db._read_one("SELECT count(*) FROM sessions WHERE id='old'")[0] == 0
        assert db._read_one("PRAGMA integrity_check")[0] == "ok"


def test_runtime_cap_covers_candidate_sql_and_preserves_uncommitted_sessions(tmp_path, monkeypatch):
    with closing(SessionDB(tmp_path / "state.db")) as db:
        _old_ended(db, "old")
        # Candidate selection itself can be expensive, before the first batch check.
        real_read = db._read_all
        def read(sql, params=()):
            if "SELECT s.id FROM sessions s WHERE" in sql:
                return real_read("WITH RECURSIVE work(n) AS (SELECT 1 UNION ALL "
                                 "SELECT n+1 FROM work WHERE n < 5000000) SELECT n FROM work")
            return real_read(sql, params)
        monkeypatch.setattr(db, "_read_all", read)
        started = time.monotonic()
        assert db.prune_sessions(older_than_days=90, max_seconds=0.05) == 0
        assert time.monotonic() - started < 2
        assert db.get_session("old") is not None


def test_one_expensive_statement_releases_writer_without_waiting_for_pass_end(tmp_path):
    with closing(SessionDB(tmp_path / "state.db")) as db:
        _old_ended(db, "old")
        _slow_delete(db)
        started = time.monotonic()
        assert db.prune_sessions(older_than_days=90, max_seconds=30) == 1
        # The design bound for this path, not a guess: the interrupted unit runs at most one unit
        # ceiling, then the fallback that records the attempt gets one transaction. Far below the
        # 30 s pass deadline this test rules out waiting for.
        from persistence.sqlite.admin.prune_budget import PruneBudget
        assert time.monotonic() - started < PruneBudget.MIN_UNIT_CEILING_SECONDS + PruneBudget.TRANSACTION_SECONDS
        assert db._read_one("SELECT count(*) FROM messages WHERE session_id='old'")[0] == 1
        db.set_meta("foreground", "ok")


def test_transcript_dump_sweep_stops_between_unlinks_and_resumes(tmp_path, monkeypatch):
    import persistence.sqlite.admin.prune_budget as budgets
    from persistence.sqlite.conversation._store.deletion import remove_session_files
    dumps_dir = tmp_path / "transcripts"
    dumps_dir.mkdir()
    sid = "literal[1]"
    for name in [f"{sid}.json", f"{sid}.jsonl", f"session_{sid}.json",
                 *[f"request_dump_{sid}_{i}.json" for i in range(10)], "request_dump_other_1.json"]:
        (dumps_dir / name).write_text("private transcript")
    budget = budgets.PruneBudget(max_seconds=10)
    real_unlink = type(tmp_path).unlink
    calls = []
    def unlink(path, *args, **kwargs):
        real_unlink(path, *args, **kwargs)
        calls.append(path.name)
        if len(calls) == 4:
            budget.deadline = 0
    monkeypatch.setattr(type(tmp_path), "unlink", unlink)
    with pytest.raises(budgets.PruneBudgetExpired), budgets.prune_budget(budget):
        remove_session_files(dumps_dir, sid)
    assert len(calls) == 4
    remove_session_files(dumps_dir, sid)
    assert sorted(path.name for path in dumps_dir.iterdir()) == ["request_dump_other_1.json"]


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), True, "10"])
def test_invalid_runtime_cap_rejected_without_selection(tmp_path, value):
    with closing(SessionDB(tmp_path / "state.db")) as db:
        _old_ended(db, "old")
        with pytest.raises(ValueError, match="finite positive"):
            db.prune_sessions(max_seconds=value)
        assert db.get_session("old") is not None


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("release_foreground", [False, True])
def test_prune_yields_to_foreground_writer_instead_of_waiting_for_it(tmp_path, local, release_foreground):
    with closing(SessionDB(tmp_path / "state.db")) as db:
        _old_ended(db, "old")
        held, release, yielded = threading.Event(), threading.Event(), threading.Event()
        result, errors = [], []
        def foreground():
            if local:
                with db._lock:
                    held.set()
                    release.wait(5)
                    db._conn.execute("INSERT INTO state_meta(key,value) VALUES('foreground', 'ok')")
            else:
                conn = sqlite3.connect(db.db_path)
                conn.execute("BEGIN IMMEDIATE")
                held.set()
                release.wait(5)
                conn.execute("INSERT INTO state_meta(key,value) VALUES('foreground', 'ok')")
                conn.commit()
                conn.close()
        thread = threading.Thread(target=foreground)
        thread.start()
        assert held.wait(2)
        from persistence.sqlite.admin.prune_budget import PruneBudget
        real_pause = PruneBudget.pause
        def pause(budget, seconds):
            yielded.set()
            return real_pause(budget, seconds)
        def prune():
            try:
                result.append(db.prune_sessions(older_than_days=90, max_seconds=5 if release_foreground else 0.2))
            except BaseException as exc:
                errors.append(exc)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(PruneBudget, "pause", pause)
            runner = threading.Thread(target=prune)
            runner.start()
            try:
                # The pruner must yield while the foreground still owns the lock.
                yielded_before_release = yielded.wait(2)
                if not release_foreground:
                    runner.join(2)
                    assert not runner.is_alive()
            finally:
                started = time.monotonic()
                release.set()
                thread.join(2)
                assert not thread.is_alive()
                assert time.monotonic() - started < 2
                runner.join(5)
        assert not runner.is_alive()
        assert not errors
        assert result == [int(release_foreground)]
        assert yielded_before_release
        assert (db.get_session("old") is None) == release_foreground
        assert db.get_meta("foreground") == "ok"


_DELETE_HOLDER = """
import sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute('BEGIN IMMEDIATE')
print('held', flush=True)
time.sleep(float(sys.argv[2]))
conn.commit()
conn.close()
"""


@pytest.mark.parametrize("max_seconds", [None, 3])
def test_delete_mode_prune_waits_for_foreground_writer(tmp_path, monkeypatch, max_seconds):
    """Rollback-journal reads retain SQLite's normal wait during a prune pass."""
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text("database:\n  journal_mode: delete\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    db_path = home / "state.db"
    with closing(SessionDB(db_path)) as db:
        assert db._wal_active is False
        _old_ended(db, "old")
        holder = subprocess.Popen([sys.executable, "-c", _DELETE_HOLDER, str(db_path), "0.3"],
                                  stdout=subprocess.PIPE, text=True)
        try:
            assert holder.stdout.readline().strip() == "held"
            assert db.prune_sessions(older_than_days=90, max_seconds=max_seconds) == 1
        finally:
            assert holder.wait(timeout=10) == 0
        assert db.get_session("old") is None
