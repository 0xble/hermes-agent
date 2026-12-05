"""Regression coverage for keeping FTS5 segment merges off message writes."""

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema import _FTS_TABLES, _fts_table_exists
from persistence.sqlite.conversation._store.sessions import create_session


def test_fts_automerge_is_disabled_for_writer_transactions(tmp_path):
    """Routine message inserts leave segment merging to bounded maintenance."""
    db = StoreHolder(tmp_path / "state.db")
    try:
        create_session(db, "s1", "cli")
        present = [table for table in _FTS_TABLES if _fts_table_exists(db, table)]
        assert len(present) >= 2
        for table in present:
            value = db._read_one(f"SELECT v FROM {table}_config WHERE k = 'automerge'")[0]
            assert str(value) == "0"
    finally:
        db.close()


def test_first_message_write_disables_automerge_on_an_existing_store(tmp_path):
    """A store whose indexes predate the setting gets it inside its first message write."""
    from persistence.sqlite.conversation._store.messages import append_message

    db = StoreHolder(tmp_path / "state.db")
    try:
        for table in _FTS_TABLES:
            db._write_sql(f"DELETE FROM {table}_config WHERE k = 'automerge'")
        db._fts_automerge_disabled = False
        create_session(db, "s1", "cli")
        append_message(db, "s1", role="user", content="hello")
        for table in [t for t in _FTS_TABLES if _fts_table_exists(db, t)]:
            assert str(db._read_one(f"SELECT v FROM {table}_config WHERE k = 'automerge'")[0]) == "0"
    finally:
        db.close()
