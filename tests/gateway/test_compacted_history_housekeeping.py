from datetime import UTC, datetime, timedelta
import json
import threading
import time

import pytest

from gateway.state_db_maintenance import StateDbMaintenancePass, housekeeping_state_db_maintenance
from gateway.runtime_ownership import process_ownership
from hermes_constants import get_hermes_home
from persistence.sqlite.admin import compacted_retention as retention
from persistence.sqlite.conversation._store.compression import publish_compression_child
from persistence.sqlite.conversation._store.media import SPILLOVER_PREFIX, retire_spillover
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session

_RETENTION = "persistence.sqlite.admin.compacted_retention"


def _verified_receipt(path, *, age_hours=1, verified=True, matching_size=True, store=None):
    """A backup receipt for the store at *store* (default: ``state.db`` beside the receipt)."""
    import sqlite3
    store = store or path.parent / "state.db"
    if not store.exists():
        with open_persistence(profile_scope(home=store.parent), eager=True):
            pass
    with sqlite3.connect(store) as conn:
        store_id = conn.execute("SELECT value FROM state_meta WHERE key='store_instance_id'").fetchone()[0]
    now = datetime.now(UTC)
    path.write_text(json.dumps({
        "status": "ok",
        "snapshot_id": "test-snapshot",
        "completed_at": (now - timedelta(hours=age_hours)).isoformat(),
        "state_db": {
            "file": "state.db",
            "store_instance_id": store_id,
            "bytes": 4096,
            "sha256": "0" * 64,
            "quick_check": "ok",
            "snapshot_at": (now - timedelta(hours=age_hours + 0.1)).isoformat(),
        },
        "remote_verification": {
            "status": "sampled" if verified else "pending",
            "snapshot_id": "test-snapshot",
            "files": {"state.db": {"mode": "sampled_byte_ranges", "ranges": [[0, 32]],
                                   "bytes": 4096 if matching_size else 8192}},
        },
    }), encoding="utf-8")


def _full_readback(receipt):
    data = json.loads(receipt.read_text())
    data.update(source="hermes", snapshot_id="a" * 64, snapshot_tags=["source:hermes"],
                repository="test-store", snapshot_root=str(receipt.parent / "current"),
                remote_verification={"status": "verified", "mode": "full_restore_sha256",
                                     "sha256": {"state.db": data["state_db"]["sha256"]}})
    receipt.write_text(json.dumps(data))
    return data


def test_full_readback_requires_this_snapshot_and_store(tmp_path):
    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    original = _full_readback(receipt)
    store = original["state_db"]["store_instance_id"]
    assert retention._backup_verified(receipt, store)
    assert not retention._backup_verified(receipt, "different-store")
    remote = original["remote_verification"]
    for change in (
        {"source": "other"}, {"snapshot_tags": ["source:other"]}, {"snapshot_id": ""},
        {"repository": None}, {"snapshot_root": None}, {"snapshot_root": "current"},
        {"snapshot_root": "/other/../current"}, {"snapshot_root": "/wrong"},
        {"remote_verification": {**remote, "snapshot_id": "b" * 64}},
        {"remote_verification": {**remote, "mode": "other"}},
        {"remote_verification": {**remote, "status": "pending"}},
        {"remote_verification": {**remote, "sha256": {}}},
        {"remote_verification": {**remote, "sha256": {"state.db": "1" * 64}}},
        {"state_db": {**original["state_db"], "quick_check": "failed"}},
        {"state_db": {**original["state_db"], "snapshot_at": (datetime.now(UTC) - timedelta(hours=31)).isoformat()}},
    ):
        receipt.write_text(json.dumps({**original, **change}))
        assert not retention._backup_verified(receipt, store), change


@pytest.mark.parametrize("gate", ["open", "full_readback", "stale", "missing", "unverified", "wrong_size", "low_disk",
                                  "window_closed", "default_off", "owner_missing", "startup"])
def test_scheduled_compacted_history_pass(tmp_path, monkeypatch, caplog, gate):
    import hermes_cli.config
    import hermes_cli.maintenance_window

    db_path = tmp_path / "state.db"
    receipt = tmp_path / "backup.json"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert get_hermes_home().resolve() == tmp_path.resolve()
    if gate != "missing":
        _verified_receipt(receipt, age_hours=40 if gate == "stale" else 1, verified=gate != "unverified",
                          matching_size=gate != "wrong_size")
        if gate == "full_readback":
            _full_readback(receipt)
    assert not process_ownership.owns(tmp_path)
    if gate != "owner_missing":
        process_ownership.reserve([tmp_path])
    store = open_persistence(profile_scope(), eager=True)
    db = raw_holder(store)
    try:
        assert db.db_path.resolve() == db_path.resolve()
        monkeypatch.setattr(hermes_cli.config, "load_config", lambda: {
            "sessions": {"compacted_history_backup_receipt": None if gate == "default_off" else str(receipt)},
        })
        monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open",
                            lambda: gate != "window_closed")

        monkeypatch.setattr(f"{_RETENTION}._MIN_FREE_BYTES", 1 << 80 if gate == "low_disk" else 0)
        old = time.time() - 15 * 86400
        young = time.time() - 86400
        seed_session(store, "main", source="cli")
        seed_session(store, "pinned", source="cli")
        db._write_sql("UPDATE sessions SET pinned=1 WHERE id='pinned'")
        for sid, content, age, active, compacted in (
            ("main", "deletable redotter", old, 0, 1),
            ("main", "foreground", old, 1, 0),
            ("main", "rewound", old, 0, 0),
            ("main", "recent", young, 0, 1),
            ("pinned", "held history", old, 0, 1),
        ):
            db._write_sql(
                "INSERT INTO messages(session_id, role, content, timestamp, active, compacted) "
                "VALUES (?, 'user', ?, ?, ?, ?)", (sid, content, age, active, compacted))
        with caplog.at_level("INFO"):
            tick = StateDbMaintenancePass("compacted-history-test", lambda: housekeeping_state_db_maintenance(
                startup=gate == "startup"), threading.Event())
            for _ in range(2):
                tick()
                tick.join(timeout=10)
                assert tick.thread is not None and not tick.thread.is_alive()
        with db._read_ctx() as conn:
            contents = {row[0] for row in conn.execute("SELECT content FROM messages")}
            matches = conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'redotter'").fetchone()[0]
        allowed = gate in ("open", "full_readback")
        assert contents == {"foreground", "rewound", "recent", "held history"} | (
            set() if allowed else {"deletable redotter"})
        assert matches == int(not allowed)
        if allowed:
            assert caplog.text.count("rows_deleted=1") == 1
            assert "page_count=" in caplog.text
            assert "freelist_count=" in caplog.text
    finally:
        store.close()
        process_ownership.release(tmp_path)


def test_partial_pass_yields_to_foreground_writer_and_resumes(tmp_path, monkeypatch, caplog):
    from persistence.sqlite.admin.prune_budget import PruneBudgetExpired
    from persistence.sqlite.admin.prune_pacing import PrunePacer

    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    monkeypatch.setattr(f"{_RETENTION}._MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    store = open_persistence(profile_scope(home=tmp_path), eager=True)
    db = raw_holder(store)
    try:
        seed_session(store, "topic", source="cli")
        db._execute_write(lambda conn: conn.executemany(
            "INSERT INTO messages(session_id, role, content, timestamp, active, compacted) "
            "VALUES ('topic', 'user', ?, ?, 0, 1)",
            [(f"old row {i}", time.time() - 16 * 86400) for i in range(17)]))
        foreground_finished = threading.Event()

        def pause_at_slice_end(self, held_s):
            # A different thread must be able to commit during the fairness pause.
            def foreground():
                db._write_sql("INSERT INTO messages(session_id,role,content,timestamp) "
                              "VALUES ('topic','user','new foreground turn',?)", (time.time(),))
                foreground_finished.set()

            writer = threading.Thread(target=foreground, daemon=True)
            writer.start()
            try:
                assert foreground_finished.wait(3), "maintenance paused while still holding the writer"
            finally:
                writer.join(timeout=3)
            assert held_s >= 0
            raise PruneBudgetExpired("slice ended")

        with caplog.at_level("INFO"):
            with monkeypatch.context() as mp:
                mp.setattr(PrunePacer, "pause", pause_at_slice_end)
                retention.run_compacted_history_retention(db, receipt)
            retention.run_compacted_history_retention(db, receipt)
        with db._read_ctx() as conn:
            assert [row[0] for row in conn.execute("SELECT content FROM messages")] == ["new foreground turn"]
        assert "outcome=partial rows_deleted=16" in caplog.text
        assert "outcome=complete rows_deleted=1" in caplog.text
    finally:
        store.close()


def test_one_blocked_session_does_not_pin_the_sweep(tmp_path, monkeypatch, caplog):
    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    monkeypatch.setattr(retention, "_MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    store = open_persistence(profile_scope(home=tmp_path), eager=True)
    db = raw_holder(store)
    try:
        old = time.time() - 16 * 86400
        for sid in ("a-blocked", "b-later"):
            seed_session(store, sid, source="cli")
            db._execute_write(lambda conn, sid=sid: conn.executemany(
                "INSERT INTO messages(session_id, role, content, timestamp, active, compacted) "
                "VALUES (?, 'user', ?, ?, 0, 1)", [(sid, f"{sid} {i}", old + i) for i in range(2)]))
        # Deleting this row never finishes: the budget's progress handler interrupts it
        # at every writer ceiling, so the real shrink/defer path must step past it.
        db._write_sql(
            "CREATE TRIGGER slow_row BEFORE DELETE ON messages WHEN old.content='a-blocked 0' BEGIN "
            "SELECT count(*) FROM (WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) "
            "SELECT x FROM c); END")
        kept = {"a-blocked 0"}
        with caplog.at_level("INFO"):
            retention.run_compacted_history_retention(db, receipt)
        with db._read_ctx() as conn:
            assert {row[0] for row in conn.execute("SELECT content FROM messages")} == kept
        assert f"outcome=complete rows_deleted={4 - len(kept)}" in caplog.text
    finally:
        store.close()


@pytest.mark.parametrize("pinned_segment", ["root", "tip"])
def test_a_pin_spares_every_unpinned_segment_of_its_chat(tmp_path, monkeypatch, caplog, pinned_segment):

    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    monkeypatch.setattr(retention, "_MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    store = open_persistence(profile_scope(home=tmp_path), eager=True)
    db = raw_holder(store)
    try:
        old = time.time() - 16 * 86400
        seed_session(store, "keep", source="cli")
        assert store.sessions.set_pinned("keep", True)
        publish_compression_child(db, parent_session_id="keep", child_session_id="keep-2", source="cli",
                              messages=[{"role": "user", "content": "[summary]", "timestamp": old}],
                                     require_compression_lease=False)
        # Stores written before pins followed compression, and row-by-row imports, can hold
        # one pinned segment beside unpinned ones of the same chat.
        unpinned = "keep-2" if pinned_segment == "root" else "keep"
        db._write_sql(f"UPDATE sessions SET pinned=0 WHERE id='{unpinned}'")
        seed_session(store, "other", source="cli")
        db._execute_write(lambda conn: conn.executemany(
            "INSERT INTO messages(session_id, role, content, timestamp, active, compacted) "
            "VALUES (?, 'user', ?, ?, 0, 1)",
            [(unpinned, "pinned chat history", old), ("other", "unpinned history", old)]))
        with caplog.at_level("INFO"):
            retention.run_compacted_history_retention(db, receipt)
        with db._read_ctx() as conn:
            contents = {row[0] for row in conn.execute("SELECT content FROM messages")}
        assert "pinned chat history" in contents and "unpinned history" not in contents
        assert "outcome=complete rows_deleted=1" in caplog.text
    finally:
        store.close()


@pytest.mark.parametrize("analyzed", [False, True])
def test_write_lock_queries_stay_on_primary_keys(tmp_path, analyzed):


    store = open_persistence(profile_scope(home=tmp_path), eager=True)
    db = raw_holder(store)
    try:
        if analyzed:
            # One huge session in the stats invites the planner onto a session index range.
            seed_session(store, "s", source="cli")
            db._execute_write(lambda conn: conn.executemany(
                "INSERT INTO messages(session_id, role, content, timestamp, active, compacted) "
                "VALUES ('s', 'user', 'spillover x', ?, 0, 1)", [(float(i),) for i in range(2000)]))
            db._execute_write(lambda conn: conn.execute("ANALYZE"))
        markers = ",".join("?" for _ in range(16))
        with db._read_ctx() as conn:
            def plan(sql, params):
                return [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
            pinned = plan(retention._LINEAGE_PINNED_SQL, ("s", "s"))
            eligible = plan(retention._ELIGIBLE_SQL.format(markers=markers), (*range(16), "s", 1.0, "s", 1.0))
        # The spillover read retention issues inside its delete transaction, captured verbatim.
        spill_sql = []

        def capture(conn):
            conn.set_trace_callback(lambda sql: spill_sql.append(sql) if sql.startswith("SELECT") else None)
            try:
                retire_spillover(conn, ["s"], message_ids=list(range(1, 17)))
            finally:
                conn.set_trace_callback(None)
            conn.execute("SELECT 1")  # keep the write transaction non-empty
            return [row[3] for sql in spill_sql for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
        spill = db._execute_write(capture)
        # The spillover read stays on the bound rowids even when stats favour a session range.
        assert spill and spill[0] == "SEARCH messages USING INTEGER PRIMARY KEY (rowid=?)", spill
        if not analyzed:
            # Hermes never runs ANALYZE, so the live planner sees no stats: no full scan of
            # sessions or messages while the writer is held.
            assert not any(step.startswith("SCAN s") or step == "SCAN sessions" for step in pinned), pinned
            assert any("SEARCH child USING INDEX idx_sessions_parent" in step for step in pinned), pinned
            assert eligible[0] == "SEARCH messages USING INTEGER PRIMARY KEY (rowid=?)", eligible
    finally:
        store.close()


def test_a_backup_of_another_store_does_not_open_the_gate(tmp_path, monkeypatch, caplog):

    (tmp_path / "other").mkdir()
    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt, store=tmp_path / "other" / "state.db")
    monkeypatch.setattr(retention, "_MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    store = open_persistence(profile_scope(home=tmp_path), eager=True)
    db = raw_holder(store)
    try:
        seed_session(store, "main", source="cli")
        db._write_sql("INSERT INTO messages(session_id, role, content, timestamp, active, compacted) "
                      "VALUES ('main', 'user', 'old', ?, 0, 1)", (time.time() - 16 * 86400,))
        assert not retention._backup_verified(receipt, retention._store_id(db))
        with caplog.at_level("INFO"):
            retention.run_compacted_history_retention(db, receipt)
        with db._read_ctx() as conn:
            assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
        assert "rows_deleted" not in caplog.text
        _verified_receipt(receipt)
        retention.run_compacted_history_retention(db, receipt)
        with db._read_ctx() as conn:
            assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    finally:
        store.close()


def test_delete_retires_spillover_and_keeps_display_and_search_indexes(tmp_path, monkeypatch):


    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    monkeypatch.setattr(retention, "_MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    store = open_persistence(profile_scope(home=tmp_path), eager=True)
    db = raw_holder(store)
    try:
        old = time.time() - 16 * 86400
        seed_session(store, "indexed", source="cli")
        db._execute_write(lambda conn: conn.executemany(
            "INSERT INTO messages(session_id, role, content, timestamp, active, compacted, "
            "display_identity, display_order) VALUES ('indexed', 'user', ?, ?, ?, ?, x'aa', ?)",
            [("see spillover/retired-output.txt redotter", old, 0, 1, 1),
             ("kept redotter", old, 1, 0, 1)]))
        with db._read_ctx() as conn:
            kept_id = conn.execute("SELECT id FROM messages WHERE content='kept redotter'").fetchone()[0]
            def matches(table):
                return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {table} MATCH 'redotter'").fetchone()[0]
            assert (matches("messages_fts"), matches("messages_fts_trigram")) == (2, 2)
        retention.run_compacted_history_retention(db, receipt)
        with db._read_ctx() as conn:
            assert [tuple(r) for r in conn.execute("SELECT id, display_order FROM messages")] == [(kept_id, kept_id)]
            assert (matches("messages_fts"), matches("messages_fts_trigram")) == (1, 1)
            assert conn.execute("SELECT value FROM state_meta WHERE key=?",
                                (SPILLOVER_PREFIX + "retired-output.txt",)).fetchone() is not None
    finally:
        store.close()


def test_a_crash_inside_the_delete_rolls_back_and_the_next_pass_resumes(tmp_path, monkeypatch, caplog):

    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    monkeypatch.setattr(retention, "_MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    store = open_persistence(profile_scope(home=tmp_path), eager=True)
    db = raw_holder(store)
    try:
        old = time.time() - 16 * 86400
        seed_session(store, "crash", source="cli")
        db._execute_write(lambda conn: conn.executemany(
            "INSERT INTO messages(session_id, role, content, timestamp, active, compacted) "
            "VALUES ('crash', 'user', ?, ?, 0, 1)", [(f"crash {i}", old + i) for i in range(3)]))
        save = retention._save

        def crash_after_delete(db_, conn, *args, **kwargs):
            # The DELETE already ran in this transaction; failing before the cursor
            # commit must roll back the rows and the cursor together.
            raise RuntimeError("process died mid-batch")

        with monkeypatch.context() as mp, caplog.at_level("INFO"):
            mp.setattr(retention, "_save", crash_after_delete)
            with pytest.raises(RuntimeError, match="mid-batch"):
                retention.run_compacted_history_retention(db, receipt)
        assert "outcome=failed rows_deleted=0" in caplog.text
        with db._read_ctx() as conn:
            assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 3
            assert conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == 3
            assert conn.execute("SELECT value FROM state_meta WHERE key=?", (retention._PROGRESS,)).fetchone() is None
        assert retention._save is save
        with caplog.at_level("INFO"):
            retention.run_compacted_history_retention(db, receipt)
            retention.run_compacted_history_retention(db, receipt)
        with db._read_ctx() as conn:
            assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == 0
        # The second call inside the weekly interval is a no-op, not a second sweep.
        assert caplog.text.count("outcome=complete rows_deleted=3") == 1
    finally:
        store.close()
