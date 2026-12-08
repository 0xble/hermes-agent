"""task_runs table shape and migration coverage for the Kanban database."""

import sqlite3

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


def test_rebuilt_task_runs_keeps_worker_session_id(kanban_home):
    """A legacy TEXT-id ``task_runs`` is rebuilt from the spec; the spec must carry
    ``worker_session_id`` (the optional-column migration adds it right before the
    rebuild), or the rebuilt table loses the column and owner admission's session
    bind fails with 'no such column' on every later tick (_INITIALIZED_PATHS is
    already cached by then, so connect never re-migrates)."""
    db_path = kanban_home / "legacy.db"
    seed = sqlite3.connect(db_path)
    seed.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL,"
        " status TEXT NOT NULL, created_at INTEGER NOT NULL)"
    )
    seed.execute(
        "CREATE TABLE task_runs ("
        " id TEXT PRIMARY KEY, task_id TEXT NOT NULL, profile TEXT, step_key TEXT,"
        " status TEXT NOT NULL, claim_lock TEXT, claim_expires INTEGER,"
        " worker_pid INTEGER, worker_started_at INTEGER, max_runtime_seconds INTEGER,"
        " last_heartbeat_at INTEGER, started_at INTEGER NOT NULL,"
        " ended_at INTEGER, outcome TEXT, summary TEXT, metadata TEXT, error TEXT)"
    )
    seed.execute("INSERT INTO task_runs (id, task_id, status, started_at)"
                 " VALUES ('legacy-run', 't1', 'closed', 1)")
    seed.commit()
    seed.close()

    conn = kbc.connect(db_path)
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(task_runs)")}
        assert "worker_session_id" in cols
        # What owner admission writes (gateway/session_kanban.bind_run_worker_session).
        conn.execute("UPDATE task_runs SET worker_session_id = 'local-worker-x'"
                     " WHERE task_id = 't1'")
        run = kb.get_run(conn, 1)
        assert run is not None and run.worker_session_id == "local-worker-x"
    finally:
        conn.close()
