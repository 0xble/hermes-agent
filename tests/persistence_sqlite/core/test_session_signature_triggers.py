"""Single session-list journal, including upgrade from the fork's rowid projection."""

import sqlite3

import pytest

from persistence.housekeeping.maintenance import SESSION_PROJECTION_FIELDS
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema import _execute_ddl_skipping_settled_triggers
from persistence.sqlite._schema_ddl import SESSIONS_LIST_REVISION_SQL
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.sessions import create_session
from tests.fixtures.storage_holder import omit_session_list_revision


@pytest.mark.parametrize("legacy_collation", [False, True])
def test_projection_journals_only_changed_signature_fields(tmp_path, legacy_collation):
    path = tmp_path / "state.db"
    if legacy_collation:
        with sqlite3.connect(path) as conn:
            fields = ["id TEXT PRIMARY KEY", "title COLLATE NOCASE"]
            fields += [field for field in SESSION_PROJECTION_FIELDS if field not in ("id", "title")]
            fields += ["last_activity_at", "last_activity_description", "transcript_revision INTEGER DEFAULT 0"]
            conn.execute(f"CREATE TABLE sessions ({', '.join(fields)})")
            conn.execute("CREATE TABLE state_meta(key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("CREATE TABLE sessions_change_journal(revision INTEGER PRIMARY KEY, session_id TEXT NOT NULL)")
            conn.executescript(SESSIONS_LIST_REVISION_SQL)
            conn.execute("INSERT INTO sessions(id) VALUES ('s')")
    else:
        with StoreHolder(path) as db:
            create_session(db, "s", "cli")
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM sessions_change_journal")
        for sql in (
            "UPDATE sessions SET last_activity_at = 200",
            "UPDATE sessions SET last_activity_description = 'working'",
            "UPDATE sessions SET transcript_revision = transcript_revision + 1",
            "UPDATE sessions SET title = title",
            "UPDATE sessions SET rowid = rowid",
            "UPDATE sessions SET _rowid_ = _rowid_",
            "UPDATE sessions SET oid = oid",
        ):
            before = conn.total_changes
            conn.execute(sql)
            assert conn.total_changes - before == 1, sql
            assert conn.execute("SELECT COUNT(*) FROM sessions_change_journal").fetchone()[0] == 0
        # Physical row moves leave the session ID alone. A simultaneous rename names it once.
        for alias, rowid in (("rowid", 99), ("_rowid_", 100), ("oid", 101)):
            conn.execute(f"UPDATE sessions SET {alias} = ?", (rowid,))
            assert conn.execute("SELECT COUNT(*) FROM sessions_change_journal").fetchone()[0] == 0
            conn.execute("UPDATE sessions SET rowid = ?, title = ? WHERE rowid = ?", (rowid + 10, str(rowid), rowid))
            assert conn.execute("SELECT session_id FROM sessions_change_journal").fetchall() == [("s",)]
            conn.execute("DELETE FROM sessions_change_journal")
        for before, after in (("case", "CASE"), (1, 1.0)):
            conn.execute("UPDATE sessions SET title = ?", (before,))
            conn.execute("DELETE FROM sessions_change_journal")
            conn.execute("UPDATE sessions SET title = ?", (after,))
            assert conn.execute("SELECT session_id FROM sessions_change_journal").fetchall() == [("s",)]


def test_settle_replaces_broad_projection_trigger_and_then_stays_read_only(tmp_path):
    path = tmp_path / "state.db"
    with StoreHolder(path) as db:
        create_session(db, "s", "cli")
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER sessions_list_revision_update")
        conn.execute("CREATE TRIGGER sessions_list_revision_update AFTER UPDATE ON sessions BEGIN "
                     "INSERT INTO sessions_change_journal(session_id) VALUES (new.id); END")
    with StoreHolder(path):
        pass
    with sqlite3.connect(path) as conn:
        before = conn.execute("SELECT MAX(revision) FROM sessions_change_journal").fetchone()[0]
        conn.execute("UPDATE sessions SET last_activity_at = 200")
        assert conn.execute("SELECT MAX(revision) FROM sessions_change_journal").fetchone()[0] == before
        conn.commit()
        schema = conn.execute("PRAGMA schema_version").fetchone()[0]
        conn.execute("BEGIN IMMEDIATE")
        with sqlite3.connect(path, timeout=0.05) as reader:
            _execute_ddl_skipping_settled_triggers(reader.cursor(), SESSIONS_LIST_REVISION_SQL)
        assert conn.execute("PRAGMA schema_version").fetchone()[0] == schema


@pytest.mark.parametrize("opener", ["startup", "reconcile"])
@pytest.mark.parametrize("stale_trigger", [False, True])
def test_reconcile_restores_projection_trigger_after_adding_columns(tmp_path, opener, stale_trigger):
    from persistence.sqlite._schema import apply_declared_schema, reconcile_state_schema

    path = tmp_path / "state.db"
    missing = ("archived", "pinned", "last_read_at")
    with StoreHolder(path) as db:
        create_session(db, "kept", "cli")
        append_message(db, "kept", role="user", content="history survives")
    with sqlite3.connect(path) as conn:
        omit_session_list_revision(conn)
        for field in missing:
            conn.execute(f"ALTER TABLE sessions DROP COLUMN {field}")
        if stale_trigger:
            conn.executescript(SESSIONS_LIST_REVISION_SQL)
            with pytest.raises(sqlite3.OperationalError, match="no such column: old.archived"):
                conn.execute("UPDATE sessions SET title = 'blocked'")
        else:
            conn.commit()
        if opener == "reconcile":
            conn.execute("BEGIN")
            apply_declared_schema(conn.cursor(), tmp_path)
            conn.rollback()
            assert not set(missing) & {row[1] for row in conn.execute("PRAGMA table_xinfo(sessions)")}
            if stale_trigger:
                with pytest.raises(sqlite3.OperationalError, match="no such column: old.archived"):
                    conn.execute("UPDATE sessions SET title = 'still blocked'")
            reconcile_state_schema(conn, tmp_path)
    if opener == "startup":
        with StoreHolder(path):
            pass
    with sqlite3.connect(path) as conn:
        assert set(missing) <= {row[1] for row in conn.execute("PRAGMA table_xinfo(sessions)")}
        assert conn.execute("SELECT content FROM messages").fetchall() == [("history survives",)]
        conn.execute("DELETE FROM sessions_change_journal")
        conn.execute("UPDATE sessions SET last_activity_at = 200, title = title")
        assert conn.execute("SELECT COUNT(*) FROM sessions_change_journal").fetchone()[0] == 0
        for field in missing:
            conn.execute(f"UPDATE sessions SET {field} = 1")
        assert conn.execute("SELECT COUNT(*) FROM sessions_change_journal").fetchone()[0] == len(missing)


@pytest.mark.parametrize("opener", ["startup", "reconcile"])
def test_upgrade_preserves_legacy_journal_and_stops_its_writers(tmp_path, opener):
    from persistence.sqlite._schema import apply_declared_schema, reconcile_state_schema

    path = tmp_path / "state.db"
    with StoreHolder(path) as db:
        create_session(db, "kept", "cli")
    with sqlite3.connect(path) as conn:
        omit_session_list_revision(conn)
        conn.execute("DROP TABLE sessions_change_journal")
        conn.execute("CREATE TABLE session_projection_changes (sequence INTEGER PRIMARY KEY AUTOINCREMENT, "
                     "session_rowid INTEGER NOT NULL, nonce BLOB NOT NULL DEFAULT (randomblob(32)))")
        conn.execute("INSERT INTO session_projection_changes(session_rowid) VALUES (1)")
        prior = conn.execute("SELECT * FROM session_projection_changes").fetchall()
        for name, event in (("insert", "INSERT"), ("update", "UPDATE"), ("rowid_update", "UPDATE OF rowid"),
                            ("delete", "DELETE")):
            row = "old" if event == "DELETE" else "new"
            conn.execute(f"CREATE TRIGGER sessions_projection_{name} AFTER {event} ON sessions BEGIN "
                         f"INSERT INTO session_projection_changes(session_rowid) VALUES ({row}.rowid); END")
        conn.commit()
        if opener == "reconcile":
            conn.execute("BEGIN")
            apply_declared_schema(conn.cursor(), tmp_path)
            conn.rollback()
            assert conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type='trigger' "
                                "AND name GLOB 'sessions_projection_*'").fetchone() == (4,)
            reconcile_state_schema(conn, tmp_path)
    if opener == "startup":
        with StoreHolder(path):
            pass
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type='trigger' "
                            "AND name GLOB 'sessions_projection_*'").fetchone() == (0,)
        conn.execute("UPDATE sessions SET project_id = 'p1', title = 'moved' WHERE id = 'kept'")
        assert conn.execute("SELECT session_id FROM sessions_change_journal").fetchall() == [("kept",)]
        assert conn.execute("SELECT * FROM session_projection_changes").fetchall() == prior
