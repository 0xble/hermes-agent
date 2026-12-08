from datetime import UTC, datetime, timedelta
import json
import threading
import time

import pytest

from gateway.state_db_maintenance import StateDbMaintenancePass, housekeeping_state_db_maintenance
from gateway.runtime_ownership import process_ownership
from hermes_constants import get_hermes_home
from hermes_state_registry import acquire, release_or_close


def _verified_receipt(path, *, age_hours=1, verified=True, matching_size=True, store=None):
    """A backup receipt for the store at *store* (default: ``state.db`` beside the receipt)."""
    import sqlite3
    from hermes_state import SessionDB
    store = store or path.parent / "state.db"
    if not store.exists():
        SessionDB(store).close()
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


@pytest.mark.parametrize("gate", ["open", "stale", "missing", "unverified", "wrong_size", "low_disk",
                                  "window_closed", "default_off", "owner_missing", "standby", "startup"])
def test_scheduled_compacted_history_pass(tmp_path, monkeypatch, caplog, gate):
    import hermes_cli.config
    import hermes_cli.maintenance_window

    db_path = tmp_path / "state.db"
    receipt = tmp_path / "backup.json"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert get_hermes_home().resolve() == tmp_path.resolve()
    monkeypatch.setattr("hermes_state.DEFAULT_DB_PATH", db_path)
    monkeypatch.setattr("gateway.zero_cut_standby.is_standby", lambda: gate == "standby")
    if gate != "missing":
        _verified_receipt(receipt, age_hours=40 if gate == "stale" else 1, verified=gate != "unverified",
                          matching_size=gate != "wrong_size")
    assert not process_ownership.owns(tmp_path)
    if gate != "owner_missing":
        process_ownership.reserve([tmp_path])
    db = acquire()
    try:
        assert db.db_path.resolve() == db_path.resolve()
        monkeypatch.setattr(hermes_cli.config, "load_config", lambda: {
            "sessions": {"compacted_history_backup_receipt": None if gate == "default_off" else str(receipt)},
        })
        monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open",
                            lambda: gate != "window_closed")

        monkeypatch.setattr("hermes_state_compacted_retention._MIN_FREE_BYTES", 1 << 80 if gate == "low_disk" else 0)
        old = time.time() - 15 * 86400
        young = time.time() - 86400
        db.create_session("main", source="cli")
        db.create_session("pinned", source="cli")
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
        assert contents == {"foreground", "rewound", "recent", "held history"} | (
            set() if gate == "open" else {"deletable redotter"})
        assert matches == int(gate != "open")
        if gate == "open":
            assert caplog.text.count("rows_deleted=1") == 1
            assert "page_count=" in caplog.text
            assert "freelist_count=" in caplog.text
    finally:
        release_or_close(db)
        process_ownership.release(tmp_path)


def test_partial_pass_yields_to_foreground_writer_and_resumes(tmp_path, monkeypatch, caplog):
    from hermes_state_compacted_retention import run_compacted_history_retention
    from hermes_state_prune_budget import PruneBudgetExpired
    from hermes_state_prune_pacing import PrunePacer

    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    monkeypatch.setattr("hermes_state_compacted_retention._MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    db = acquire(tmp_path / "state.db")
    try:
        db.create_session("topic", source="cli")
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
                run_compacted_history_retention(db, receipt)
            run_compacted_history_retention(db, receipt)
        with db._read_ctx() as conn:
            assert [row[0] for row in conn.execute("SELECT content FROM messages")] == ["new foreground turn"]
        assert "outcome=partial rows_deleted=16" in caplog.text
        assert "outcome=complete rows_deleted=1" in caplog.text
    finally:
        release_or_close(db)


@pytest.mark.parametrize("blocker", ["over_ceiling", "private_session"])
def test_one_blocked_session_does_not_pin_the_sweep(tmp_path, monkeypatch, caplog, blocker):
    import hermes_state_compacted_retention as retention
    import hermes_state_incognito

    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    monkeypatch.setattr(retention, "_MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    db = acquire(tmp_path / "state.db")
    try:
        old = time.time() - 16 * 86400
        for sid in ("a-blocked", "b-later"):
            db.create_session(sid, source="cli")
            db._execute_write(lambda conn, sid=sid: conn.executemany(
                "INSERT INTO messages(session_id, role, content, timestamp, active, compacted) "
                "VALUES (?, 'user', ?, ?, 0, 1)", [(sid, f"{sid} {i}", old + i) for i in range(2)]))
        if blocker == "over_ceiling":
            # Deleting this row never finishes: the budget's progress handler interrupts it
            # at every writer ceiling, so the real shrink/defer path must step past it.
            db._write_sql(
                "CREATE TRIGGER slow_row BEFORE DELETE ON messages WHEN old.content='a-blocked 0' BEGIN "
                "SELECT count(*) FROM (WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) "
                "SELECT x FROM c); END")
            kept = {"a-blocked 0"}
        else:
            private = hermes_state_incognito.private_write
            monkeypatch.setattr(hermes_state_incognito, "private_write", lambda session_ids=(): (
                "a-blocked" in repr(session_ids)) or private(session_ids))
            kept = {"a-blocked 0", "a-blocked 1"}
        with caplog.at_level("INFO"):
            retention.run_compacted_history_retention(db, receipt)
        with db._read_ctx() as conn:
            assert {row[0] for row in conn.execute("SELECT content FROM messages")} == kept
        assert f"outcome=complete rows_deleted={4 - len(kept)}" in caplog.text
    finally:
        release_or_close(db)


@pytest.mark.parametrize("pinned_segment", ["root", "tip"])
def test_a_pin_spares_every_unpinned_segment_of_its_chat(tmp_path, monkeypatch, caplog, pinned_segment):
    import hermes_state_compacted_retention as retention

    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    monkeypatch.setattr(retention, "_MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    db = acquire(tmp_path / "state.db")
    try:
        old = time.time() - 16 * 86400
        db.create_session("keep", source="cli")
        assert db.set_session_pinned("keep", True)
        db.publish_compression_child(parent_session_id="keep", child_session_id="keep-2", source="cli",
                                     messages=[{"role": "user", "content": "[summary]", "timestamp": old}],
                                     require_compression_lease=False)
        # Stores written before pins followed compression, and row-by-row imports, can hold
        # one pinned segment beside unpinned ones of the same chat.
        unpinned = "keep-2" if pinned_segment == "root" else "keep"
        db._write_sql(f"UPDATE sessions SET pinned=0 WHERE id='{unpinned}'")
        db.create_session("other", source="cli")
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
        release_or_close(db)


@pytest.mark.parametrize("analyzed", [False, True])
def test_write_lock_queries_stay_on_primary_keys(tmp_path, analyzed):
    import hermes_state_compacted_retention as retention
    from hermes_state_media import retire_spillover

    db = acquire(tmp_path / "state.db")
    try:
        if analyzed:
            # One huge session in the stats invites the planner onto a session index range.
            db.create_session("s", source="cli")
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
        release_or_close(db)


def test_a_backup_of_another_store_does_not_open_the_gate(tmp_path, monkeypatch, caplog):
    import hermes_state_compacted_retention as retention

    (tmp_path / "other").mkdir()
    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt, store=tmp_path / "other" / "state.db")
    monkeypatch.setattr(retention, "_MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    db = acquire(tmp_path / "state.db")
    try:
        db.create_session("main", source="cli")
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
        release_or_close(db)


@pytest.mark.parametrize("readback", ["full_restore", "full_restore_other_hash", "full_restore_unverified"])
def test_a_restore_drill_receipt_opens_the_gate_only_for_the_copied_bytes(tmp_path, readback):
    """Restore-drill nights replace the byte-range samples with per-file SHA-256 of a full restore."""
    import hermes_state_compacted_retention as retention

    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    data = json.loads(receipt.read_text())
    data["state_db"]["sha256"] = "a" * 64
    data["remote_verification"] = {
        "status": "pending" if readback == "full_restore_unverified" else "verified",
        "mode": "full_restore_sha256",
        "sha256": {"state.db": "b" * 64 if readback == "full_restore_other_hash" else "a" * 64,
                   "manifest.json": "c" * 64},
    }
    receipt.write_text(json.dumps(data))
    db = acquire(tmp_path / "state.db")
    try:
        assert retention._backup_verified(receipt, retention._store_id(db)) is (readback == "full_restore")
    finally:
        release_or_close(db)


def test_delete_retires_spillover_and_keeps_display_and_search_indexes(tmp_path, monkeypatch):
    import hermes_state_compacted_retention as retention
    from hermes_state_media import SPILLOVER_PREFIX

    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    monkeypatch.setattr(retention, "_MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    db = acquire(tmp_path / "state.db")
    try:
        old = time.time() - 16 * 86400
        db.create_session("indexed", source="cli")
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
        release_or_close(db)


def test_a_crash_inside_the_delete_rolls_back_and_the_next_pass_resumes(tmp_path, monkeypatch, caplog):
    import hermes_state_compacted_retention as retention

    receipt = tmp_path / "backup.json"
    _verified_receipt(receipt)
    monkeypatch.setattr(retention, "_MIN_FREE_BYTES", 0)
    monkeypatch.setattr("hermes_cli.maintenance_window.deletion_window_open", lambda: True)
    db = acquire(tmp_path / "state.db")
    try:
        old = time.time() - 16 * 86400
        db.create_session("crash", source="cli")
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
        release_or_close(db)
