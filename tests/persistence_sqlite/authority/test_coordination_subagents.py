"""The SQLite subagent records (``resumable_subagents``): the table main's schema declares, created on every writable
open, and the records of a profile whose store was removed, which no write or read creates again."""

from __future__ import annotations

import json
import sqlite3

from hermes_constants import get_hermes_home, profile_tombstone_path
from persistence.authority.subagents import (
    SUBAGENT_EXPIRED_RETENTION_SECONDS, SubagentLimits, SubagentState, SubagentWrite,
)
from persistence.sqlite import SQLiteBackend
from persistence.sqlite.authority.subagents import _apply_limits
from tests.contracts._scopes import profile_scope
from tests.persistence_sqlite.conftest import store_for


def _columns(conn: sqlite3.Connection) -> list[tuple]:
    return [tuple(row) for row in conn.execute("PRAGMA table_info('resumable_subagents')")]


#: The ``resumable_subagents`` statement of main's schema.
MAIN_RESUMABLE_SUBAGENTS = """
CREATE TABLE IF NOT EXISTS resumable_subagents (
    subagent_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0,
    stop_cause TEXT,
    owner_pid INTEGER,
    owner_started_at INTEGER,
    record_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL
);
"""


def _main_columns() -> list[tuple]:
    with sqlite3.connect(":memory:") as conn:
        conn.execute(MAIN_RESUMABLE_SUBAGENTS)
        return _columns(conn)


def test_a_fresh_store_has_mains_resumable_subagents_table(store, scope_a):
    store.ready()
    with sqlite3.connect(store_for(scope_a)) as conn:
        assert _columns(conn) == _main_columns()
        indexes = conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='resumable_subagents' "
                               "AND sql IS NOT NULL ORDER BY name").fetchall()
    assert indexes == [("idx_resumable_subagents_pinned",), ("idx_resumable_subagents_state",)]


def _limits_plan(conn: sqlite3.Connection) -> list[str]:
    """The query plan of every statement the limits pass runs inside a record write."""
    captured: list[str] = []

    class _Recording:  # captures the statements without running them
        def execute(self, sql, params=()):
            captured.append(sql)

    _apply_limits(_Recording(), SubagentLimits(ttl_hours=24, max_resumable=2), 1000.0)
    return [row[3] for sql in captured for row in conn.execute("EXPLAIN QUERY PLAN " + sql, (0,) * sql.count("?"))]


def _seed(conn: sqlite3.Connection) -> None:
    rows = []
    for i in range(200):
        state = ("resumable", "completed", "stopped", "superseded", "expired", "running", "claimed")[i % 7]
        owed = {"auto_promised": True} if i % 11 == 0 else {}
        rows.append((f"sa-{i:03d}", state, int(i % 3 == 0), None, None, None, json.dumps({"pad": "x" * 2000, **owed}),
                     float(i), float(i * 5), None if i % 5 == 0 else float(i * 10)))
    # Pins tied on updated_at, inserted out of id order, so the cap has to break ties the way a full scan does.
    for sid in ("tie-c", "tie-a", "tie-b"):
        rows.append((sid, "resumable", 1, None, None, None, "{}", 0.0, 2000.0, None))
    conn.executemany("INSERT INTO resumable_subagents VALUES (?,?,?,?,?,?,?,?,?,?)", rows)


def test_the_limits_pass_seeks_its_rows_and_writes_what_a_full_scan_would(backend, scope_a):
    """Every record write runs the limits pass under the writer, so it must not read every record body: each statement
    uses an index, and the indexed pass leaves exactly the rows and pins a NOT INDEXED pass does."""
    backend.open(scope_a).ready()
    path = store_for(scope_a)
    backend.close()
    with sqlite3.connect(path) as conn:
        _seed(conn)
        plan = _limits_plan(conn)
        assert not [step for step in plan if step.startswith("SCAN resumable_subagents") and "USING" not in step], plan
        assert any("idx_resumable_subagents_state" in step for step in plan), plan
        assert any("idx_resumable_subagents_pinned" in step for step in plan), plan
        with sqlite3.connect(":memory:") as ref:
            ref.execute(MAIN_RESUMABLE_SUBAGENTS)
            _seed(ref)
            limits = SubagentLimits(ttl_hours=0, max_resumable=7)
            now = 1200.0 + SUBAGENT_EXPIRED_RETENTION_SECONDS
            _apply_limits(conn, limits, now)
            _apply_limits(ref, limits, now)
            dump = "SELECT subagent_id, state, pinned FROM resumable_subagents ORDER BY subagent_id"
            assert conn.execute(dump).fetchall() == ref.execute(dump).fetchall()
            assert conn.execute("SELECT count(*) FROM resumable_subagents WHERE pinned=1").fetchone() == (7,)
            # Lower the cap each time. Raising it cannot restore a discarded pin.
            for keep in (3, 2, 1):
                _apply_limits(conn, SubagentLimits(ttl_hours=0, max_resumable=keep), now)
                _apply_limits(ref, SubagentLimits(ttl_hours=0, max_resumable=keep), now)
                assert conn.execute(dump).fetchall() == ref.execute(dump).fetchall(), keep
                pinned = conn.execute("SELECT subagent_id FROM resumable_subagents WHERE pinned=1 ORDER BY rowid")
                assert [sid for sid, in pinned] == ["tie-c", "tie-a", "tie-b"][:keep]


def test_a_removed_profiles_records_are_never_created_again():
    removed = profile_scope("removed")
    home = get_hermes_home() / "profiles" / removed.name
    tomb = profile_tombstone_path(home)
    tomb.parent.mkdir(parents=True, exist_ok=True)
    tomb.write_text("deleted")
    backend = SQLiteBackend({removed.hermes_home_key: home / "state.db"})
    try:
        coord = backend.open(removed).coordination
        record = SubagentWrite(state=SubagentState.RUNNING, pinned=True, stop_cause=None, owner_pid=1,
                               owner_started_at=1, document={"goal": "g"}, expires_at=None)
        # A late write answers as a write that did nothing; the reads answer no row; none creates the profile.
        assert coord.put_subagent(subagent_id="sa", write=record, expected=None) is False
        assert coord.checkpoint_subagent(subagent_id="sa", cwd="/w", repo_baselines={}) is False
        assert coord.mark_subagents_gateway_shutdown(owner_pid=1) == 0
        assert coord.supersede_subagents_for_session(note="n", session_key="sk") == 0
        assert coord.get_subagent(subagent_id="sa") is None
        assert coord.list_pinned_subagents(max_resumable=5) == ()
        assert coord.has_owed_subagents() is False
        assert not home.exists()
    finally:
        backend.close()


def test_a_store_without_the_table_gains_it_on_open(backend, scope_a):
    backend.open(scope_a).ready()
    path = store_for(scope_a)
    backend.close()
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE resumable_subagents")
    reopened = SQLiteBackend({scope_a.hermes_home_key: path})
    try:
        reopened.open(scope_a).ready()
        with sqlite3.connect(path) as conn:
            assert _columns(conn) == _main_columns()
    finally:
        reopened.close()
