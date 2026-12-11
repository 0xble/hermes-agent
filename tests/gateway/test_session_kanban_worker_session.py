"""A kanban run row names the session its admitted worker executed under.

The dispatcher opens ``task_runs`` at claim time, before the owner has a session;
``gateway.session_kanban.run_task`` binds the admitted session at owner admission, so a
reader can follow a worker session back to its ticket instead of finding an empty column.
"""
import sqlite3

from gateway.session_kanban import bind_run_worker_session
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


def _claimed_run(conn, task_id):
    task = kb.claim_task(conn, task_id, claimer="test-claimer")
    assert task is not None and task.current_run_id is not None
    return task.current_run_id


def test_claimed_run_has_no_session_until_admission(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    kb.init_db()
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="worker", assignee="default")
        run_id = _claimed_run(conn, tid)
        assert conn.execute(
            "SELECT worker_session_id FROM task_runs WHERE id=?", (run_id,)
        ).fetchone()[0] is None

        bind_run_worker_session(conn, run_id, "local-admitted")
        assert conn.execute(
            "SELECT worker_session_id FROM task_runs WHERE id=?", (run_id,)
        ).fetchone()[0] == "local-admitted"

        # A retry re-admits the same session; a later writer never rebinds the run.
        bind_run_worker_session(conn, run_id, "local-other")
        assert conn.execute(
            "SELECT worker_session_id FROM task_runs WHERE id=?", (run_id,)
        ).fetchone()[0] == "local-admitted"


def test_fresh_board_creates_the_run_session_column(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    kb.init_db()
    with kbc.connect_closing() as conn:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(task_runs)")}
        assert "worker_session_id" in cols


def test_legacy_board_gains_the_run_session_column_on_connect(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    kb.init_db()
    with kbc.connect_closing() as conn:
        path = conn.execute("PRAGMA database_list").fetchone()[2]
    legacy = sqlite3.connect(path)
    try:
        legacy.execute("ALTER TABLE task_runs DROP COLUMN worker_session_id")
        legacy.commit()
    finally:
        legacy.close()
    # The process-wide initialized-path cache would otherwise skip the migration on reconnect.
    kbc._INITIALIZED_PATHS.clear()
    with kbc.connect_closing() as conn:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(task_runs)")}
        assert "worker_session_id" in cols
        # Existing runs stay unattributed rather than being guessed at.
        tid = kb.create_task(conn, title="worker", assignee="default")
        run_id = _claimed_run(conn, tid)
        bind_run_worker_session(conn, run_id, "local-admitted")
        assert conn.execute(
            "SELECT worker_session_id FROM task_runs WHERE id=?", (run_id,)
        ).fetchone()[0] == "local-admitted"
