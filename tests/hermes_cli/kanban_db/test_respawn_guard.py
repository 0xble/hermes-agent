"""Regression coverage for Kanban quota and authentication holds."""

import json
import time
from contextlib import closing

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.mark.parametrize(
    "outcome, run_error, expected",
    [
        ("reclaimed", "gateway restarted; worker output: authentication in progress", None),
        ("review_requested", None, None),
        ("gave_up", "provider rejected authentication", "blocker_auth"),
    ],
)
def test_respawn_guard_uses_latest_run_for_quota_or_auth(tmp_path, outcome, run_error, expected):
    """A neutral restart or handoff must not turn an earlier quota cooldown into an auth hold."""
    now = int(time.time())
    quota_error = "pid 1 exited rate-limited (quota wall) — requeued without counting a failure"
    with closing(kbc.connect(tmp_path / "kanban.db")) as conn:
        tid = kb.create_task(conn, title="retry after quota wall", assignee="a")
        conn.execute("UPDATE tasks SET last_failure_error=? WHERE id=?", (quota_error, tid))
        conn.executemany(
            "INSERT INTO task_runs (task_id, status, outcome, started_at, ended_at, error, metadata) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (tid, "rate_limited", "rate_limited", now - 700, now - 600, quota_error, None),
                (tid, outcome, outcome, now - 120, now - 60, run_error,
                 json.dumps({"owner_restart": True}) if outcome == "reclaimed" else None),
            ],
        )
        conn.commit()
        assert kbd.check_respawn_guard(conn, tid) == expected
        conn.execute("UPDATE tasks SET last_failure_error=NULL WHERE id=?", (tid,))
        assert kbd.check_respawn_guard(conn, tid) is None
