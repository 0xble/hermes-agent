"""Writer-side repair must not hand the GIL off once per retained message.

The whole-index path already batches SQLite results. Repair/backfill and no-plan
paths must do so too, while producing the same fold and keeping payload pages small.
"""

import pytest

from persistence.sqlite.conversation._store import display_fold as folding
from persistence.sqlite.conversation._store.display_fold import _begin_display_fold, _display_fold_plan
from persistence.sqlite.conversation._store.messages import (
    _insert_message_rows,
    _reconcile_display_orders,
    append_messages_batch,
    archive_and_compact,
    get_messages_as_conversation,
)
from persistence.sqlite.conversation._store.sessions import create_session
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


def _open(home):
    """A writable store in its own profile folder *home*."""
    home.mkdir(parents=True, exist_ok=True)
    return open_persistence(profile_scope(home=home))


class _Cursor:
    def __init__(self, cursor, owner):
        self.cursor, self.owner = cursor, owner

    def __iter__(self):
        for row in self.cursor:
            self.owner.steps += 1
            yield row

    def fetchone(self):
        row = self.cursor.fetchone()
        self.owner.steps += row is not None
        return row

    def __getattr__(self, name):
        return getattr(self.cursor, name)


class _Connection:
    def __init__(self, conn):
        self.conn, self.steps = conn, 0
        self.update_pages = []

    def execute(self, sql, params=()):
        if sql.startswith("UPDATE messages SET display_order = repairs."):
            self.update_pages.append(len(params) // 3)
        return _Cursor(self.conn.execute(sql, params), self)

    def executemany(self, sql, params):
        assert not sql.startswith("UPDATE messages SET display_order"), "writer repairs must batch UPDATEs"
        return self.conn.executemany(sql, params)

    def __getattr__(self, name):
        return getattr(self.conn, name)


@pytest.mark.parametrize("planned", [False, True])
def test_writer_backlog_uses_bounded_steps_and_matches_full_fold(tmp_path, planned):
    with _open(tmp_path / "fold") as store:
        db = raw_holder(store)
        create_session(db, "s", source="test")
        append_messages_batch(db, "s", [
            {"role": "assistant", "content": f"group {i % 30}", "timestamp": 1.7e9 + i % 30}
            for i in range(601)])
        # An old writer or payload invalidation can leave a large NULL backlog.
        db._write_sql("UPDATE messages SET display_identity=NULL, display_order=NULL WHERE session_id='s'")
        plan = _display_fold_plan(db, "s") if planned else None
        if planned:
            assert plan is not None
        rows = lambda: [tuple(r) for r in db._conn.execute(
            "SELECT id, display_identity, display_order FROM messages ORDER BY id")]
        db._conn.execute("BEGIN IMMEDIATE")
        try:
            selection = _begin_display_fold(db, db._conn, plan)
            counting = _Connection(db._conn)
            _reconcile_display_orders(db, counting, "s", selection)
            result = rows()
            steps = counting.steps
            assert sum(counting.update_pages) == 601
            assert max(counting.update_pages) <= 200
            # Full payload recomputation is the correctness oracle, not cached identities.
            db._conn.execute("UPDATE messages SET display_identity=NULL, display_order=NULL")
            _reconcile_display_orders(db, db._conn, "s")
            assert rows() == result
            assert all(identity is not None and order <= row_id for row_id, identity, order in result)
            # Page-level SQLite round trips, independent of individual cursor rows.
            assert steps < 30, f"{steps} SQLite result rows crossed the writer's GIL boundary"
        finally:
            db._conn.rollback()


def test_new_rows_keep_inserted_display_identity_without_writer_decode(tmp_path, monkeypatch):
    with _open(tmp_path / "new-row") as store:
        db = raw_holder(store)
        create_session(db, "s", source="test")
        append_messages_batch(db, "s", [
            {"role": "assistant", "content": f"old {i}", "timestamp": 1.7e9 + i}
            for i in range(8)])
        plan = _display_fold_plan(db, "s")
        assert plan is not None
        decoded = []
        original = folding._stale_payload_rows

        def observed(conn, row_ids):
            decoded.extend(row_ids)
            return original(conn, row_ids)

        monkeypatch.setattr(folding, "_stale_payload_rows", observed)
        db._conn.execute("BEGIN IMMEDIATE")
        try:
            selection = _begin_display_fold(db, db._conn, plan)
            _insert_message_rows(db, db._conn, "s", [
                {"role": "assistant", "content": "new", "timestamp": 1.8e9}])
            new_id = db._conn.execute("SELECT MAX(id) FROM messages WHERE session_id = 's'").fetchone()[0]
            _reconcile_display_orders(db, db._conn, "s", selection)
            assert new_id not in decoded
            row = db._conn.execute(
                "SELECT display_identity, display_order FROM messages WHERE id = ?", (new_id,)).fetchone()
            assert row[0] is not None and row[1] <= new_id
        finally:
            db._conn.rollback()


@pytest.mark.parametrize("named", [False, True])
def test_archive_payload_repair_pages_stay_bounded(tmp_path, monkeypatch, named):
    with _open(tmp_path / "archive") as store:
        db = raw_holder(store)
        create_session(db, "s", source="test")
        append_messages_batch(db, "s", [
            {"role": "assistant", "content": f"message {i}", "timestamp": 1.7e9 + i}
            for i in range(421)])
        db._write_sql("UPDATE messages SET active=0, compacted=1 WHERE id <= 401")
        live = get_messages_as_conversation(db, "s", include_row_ids=True)
        db._write_sql("UPDATE messages SET display_identity=NULL, display_order=NULL WHERE session_id='s'")
        original = folding.fold_rows
        pages = []

        def bounded(conn, sql, params, *columns):
            result = original(conn, sql, params, *columns)
            pages.append(len(result))
            assert len(result) <= 200
            return result

        monkeypatch.setattr(folding, "fold_rows", bounded)
        count = archive_and_compact(db, "s", [
            {"role": "assistant", "content": "summary", "timestamp": 1.8e9, "_compressed_summary": True},
            *live[-2:]], watermark=421, tail_count=2,
            covered_ids=[row["_row_id"] for row in live] if named else None)
        assert count == 3
        assert pages and max(pages) == 200
        result = [tuple(r) for r in db._conn.execute(
            "SELECT id, display_identity, display_order FROM messages ORDER BY id")]
        db._execute_write(lambda conn: _reconcile_display_orders(db, conn, "s"))
        assert [tuple(r) for r in db._conn.execute(
            "SELECT id, display_identity, display_order FROM messages ORDER BY id")] == result


def test_payload_budget_makes_progress_with_oversized_and_sparse_rows(tmp_path):
    from persistence.sqlite.conversation._store.display_fold import _payload_page, _stale_payload_rows, _PAYLOAD_PAGE_BYTES

    contents = ["small", "\x00" * 1_200_000, "b" * 400_000, "c" * 400_000, "d" * 400_000]
    with _open(tmp_path / "payload") as store:
        db = raw_holder(store)
        create_session(db, "s", source="test")
        append_messages_batch(db, "s", [
            {"role": "assistant", "content": content, "timestamp": 1.7e9 + i}
            for i, content in enumerate(contents)])
        conn = db._conn
        expected = list(conn.execute("SELECT id, content FROM messages ORDER BY id"))
        ids = [row["id"] for row in expected]
        got = []
        last_id = 0
        while True:
            page = _payload_page(conn, "session_id = ? AND id > ?", ("s", last_id))
            if not page:
                break
            assert len(page) == 1 or sum(len(row["content"].encode()) for row in page) <= _PAYLOAD_PAGE_BYTES
            got.extend((row["id"], row["content"]) for row in page)
            last_id = page[-1]["id"]
        assert got == [tuple(row) for row in expected]
        # Stale ids can come from an unordered preimage scan and can contain vanished ids.
        stale = list(_stale_payload_rows(conn, [ids[-1], 10_000, *reversed(ids[:-1])]))
        assert [(row["id"], row["content"]) for row in stale] == got
