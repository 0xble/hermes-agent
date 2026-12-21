"""Deletion must release the writer between bounded message/FTS batches."""
from tests.fakes.runtime_owner import begin_runtime_epoch as _begin_owned_runtime_epoch

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from tests.persistence_sqlite.core._prune_db import SessionDB, _media_root
from tests.persistence_sqlite.core._search_seams import intercept_reads, raising
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.authority import _admission_store, _mutation
from persistence.sqlite.workers import _executions


def _mutate_runtime_session(db, **kwargs):
    """The authority's mutation verb as the old store returned it: the receipt result."""
    return _mutation.mutate_runtime_session(db, **kwargs, media_root=_media_root())[0]


# The old runtime store's names, on the backend's authority verbs.
rt = SimpleNamespace(RuntimeStoreError=AuthorityRefusal, register_worker_execution=_executions.register_worker_execution,
                     admit_session_input=_admission_store.admit_session_input,
                     mutate_runtime_session=_mutate_runtime_session)

# The fork suite ran under this directory-wide fixture: admission open, no configured window.
pytestmark = pytest.mark.usefixtures("_open_auto_maintenance_window")


def _retire_without_reclaiming(db, monkeypatch, session_id):
    """Leave the committed retirement boundary as an interrupted cleaner would."""
    with monkeypatch.context() as held:
        held.setattr("persistence.sqlite.conversation._store.deletion.finish_pending_deletes", lambda *args, **kwargs: None)
        assert db.delete_session(session_id)
    assert db.get_session(session_id) is None
    assert db._read_one("SELECT id FROM sessions WHERE id=?", (session_id,)) is not None


def test_retired_session_rejects_worker_registration(tmp_path, monkeypatch):
    with closing(SessionDB(tmp_path / "state.db")) as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id="owner")
        db.create_session("retired", source="cli")
        _retire_without_reclaiming(db, monkeypatch, "retired")
        with pytest.raises(rt.RuntimeStoreError, match="not_found"):
            rt.register_worker_execution(db, epoch=epoch, execution_id="late", session_id="retired",
                generation=0, kind="compute", adoption_secret="fixture")
        assert db._read_one("SELECT COUNT(*) FROM worker_executions")[0] == 0


def test_input_admission_rechecks_retirement_after_read_probe(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    with closing(SessionDB(path)) as db, closing(SessionDB(path)) as deleter:
        epoch = _begin_owned_runtime_epoch(db, instance_id="owner")
        db.create_session("retired", source="cli")
        execute_write = db._execute_write
        raced = False

        def retire_before_write(callback, *args, **kwargs):
            nonlocal raced
            # The terminal-replay read saw a live target. Another connection retires
            # it before admission acquires the writer, with physical cleanup paused.
            if not raced:
                raced = True
                _retire_without_reclaiming(deleter, monkeypatch, "retired")
            return execute_write(callback, *args, **kwargs)

        monkeypatch.setattr(db, "_execute_write", retire_before_write)
        with pytest.raises(rt.RuntimeStoreError, match="not_found"):
            rt.admit_session_input(db, epoch=epoch, principal_id="human", session_id="retired",
                request_id="late", payload={"text": "must not be admitted"})
        assert raced
        assert db._read_one("SELECT COUNT(*) FROM session_admissions")[0] == 0


@pytest.mark.parametrize("operation", ["delete", "prune"])
@pytest.mark.parametrize("blocker", ["worker", "message_trigger"])
def test_blocked_cleanup_does_not_wedge_other_deletes(tmp_path, monkeypatch, caplog, operation, blocker):
    import persistence.sqlite.conversation._store.deletion as deletion
    from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX
    with closing(SessionDB(tmp_path / "state.db")) as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id="owner")
        db.create_session("blocked", source="cli")
        db.append_message("blocked", "user", "pending cleanup")
        _retire_without_reclaiming(db, monkeypatch, "blocked")
        if blocker == "worker":
            # Persist the old writer bug's result so recovery is tested even after
            # registration itself is fenced. Do not remove the runtime delete guard.
            db._execute_write(lambda conn: conn.execute(
                "INSERT INTO worker_executions(execution_id,session_id,kind,owner_epoch,generation,status,adoption_digest) "
                "VALUES('late','blocked','compute',?,0,'registered','fixture')", (epoch,)))
        else:
            db._conn.execute("CREATE TEMP TRIGGER block_cleanup BEFORE DELETE ON messages "
                "WHEN OLD.session_id='blocked' BEGIN SELECT RAISE(ABORT,'blocked page'); END")
        db.create_session("other", source="cli")
        db.end_session("other", "done")
        db._execute_write(lambda conn: conn.execute(
            "UPDATE sessions SET started_at=1600000000,last_activity_at=1600000000 WHERE id='other'"))
        if operation == "delete":
            assert db.delete_session("other")
        else:
            assert db.prune_sessions(older_than_days=0) == 1
        assert db._read_one("SELECT id FROM sessions WHERE id='other'") is None
        assert db._read_one("SELECT id FROM sessions WHERE id='blocked'") is not None
        assert db.get_session("blocked") is None
        assert "cleanup" in db.get_meta(RETIRED_PREFIX + "blocked")
        assert "blocked" in caplog.text
        if blocker == "worker":
            assert db._read_one("SELECT status FROM worker_executions WHERE execution_id='late'")[0] == "registered"
            db._execute_write(lambda conn: conn.execute("DELETE FROM worker_executions WHERE execution_id='late'"))
        else:
            db._conn.execute("DROP TRIGGER block_cleanup")
        deletion.finish_pending_deletes(db)
        assert db._read_one("SELECT id FROM sessions WHERE id='blocked'") is None
        assert "cleanup" not in db.get_meta(RETIRED_PREFIX + "blocked")
        assert not db._read_all("PRAGMA foreign_key_check")


def test_retired_parent_rejects_compression_publication(tmp_path, monkeypatch):
    with closing(SessionDB(tmp_path / "state.db")) as db:
        db.create_session("parent", source="cli")
        db.append_message("parent", "user", "deleted transcript")
        assert db.try_acquire_compression_lock("parent", "compressor")
        _retire_without_reclaiming(db, monkeypatch, "parent")
        with pytest.raises(ValueError):
            db.publish_compression_child(parent_session_id="parent", child_session_id="child", source="cli",
                messages=[{"role": "assistant", "content": "summary of deleted transcript"}],
                compression_lock_holder="compressor", require_compression_lease=True)
        assert db.get_session("child") is None
        assert db._read_one("SELECT id FROM sessions WHERE id='child'") is None
        assert db._read_one("SELECT COUNT(*) FROM messages WHERE session_id='child'")[0] == 0


@pytest.mark.parametrize("producer", ["compression", "branch", "reset"])
def test_retired_parent_rejects_child_row_publication(tmp_path, monkeypatch, producer):
    with closing(SessionDB(tmp_path / "state.db")) as db:
        db.create_session("parent", source="cli")
        parent = db._read_one("SELECT * FROM sessions WHERE id='parent'")
        _retire_without_reclaiming(db, monkeypatch, "parent")
        config = {} if producer == "compression" else {f"_{'branched' if producer == 'branch' else 'reset'}_from": "parent"}
        with pytest.raises(rt.RuntimeStoreError, match="not_found"):
            db._execute_write(lambda conn: db._publish_child_session_row(conn, parent,
                parent_session_id="parent", child_session_id="child", source="cli", model=None,
                model_config=config, system_prompt=None, cwd=None, profile_name=None))
        assert db._read_one("SELECT id FROM sessions WHERE id='child'") is None


@pytest.mark.parametrize("producer", ["local_reset", "branch", "reset"])
def test_retirement_refuses_local_child_producers(tmp_path, monkeypatch, producer):
    from persistence.sqlite.authority._local import reset_local_target
    from tests.persistence_sqlite.housekeeping.test_ledger_delete_consistency import _local_session
    with closing(SessionDB(tmp_path / "state.db")) as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id="owner")
        sid, entry = _local_session(db, epoch)
        before = db.get_session(sid)
        _retire_without_reclaiming(db, monkeypatch, sid)
        with pytest.raises(rt.RuntimeStoreError):
            if producer == "local_reset":
                reset_local_target(db, epoch=epoch, parent_session_id=sid, entry=entry)
            else:
                rt.mutate_runtime_session(db, epoch=epoch, principal_id="human", session_id=sid,
                    request_id="late-child", operation=producer, payload={},
                    expected_revision=before["runtime_revision"], expected_generation=before["runtime_generation"])
        assert db._read_all("SELECT id FROM sessions WHERE id!=?", (sid,)) == []
        assert db.load_gateway_routing_entries() == {}


@pytest.mark.parametrize("operation", ["single", "chain", "prune", "runtime"])
def test_large_delete_bounds_each_transaction(tmp_path, operation):
    db = SessionDB(tmp_path / "state.db")
    try:
        db.create_session("large", source="cli")
        db.append_messages_batch("large", [
            {"role": "user", "content": f"deletebatchneedle {i} 世界の記録 " + "payload " * 40,
             "timestamp": 1_600_000_000.0}
            for i in range(1025)
        ])
        db.end_session("large", "done")
        db._execute_write(lambda conn: conn.execute(
            "UPDATE sessions SET started_at=1600000000, last_activity_at=1600000000 WHERE id='large'"))
        deleted_per_transaction = []
        count = 0
        writer = sqlite3.connect(tmp_path / "state.db", timeout=1)

        def deleted():
            nonlocal count
            count += 1

        db._conn.create_function("record_deleted_message", 0, deleted)
        db._conn.execute("CREATE TEMP TRIGGER count_deleted AFTER DELETE ON messages "
                         "BEGIN SELECT record_deleted_message(); END")
        execute_write = db._execute_write

        def measured(callback, *args, **kwargs):
            nonlocal count
            count = 0
            result = execute_write(callback, *args, **kwargs)
            deleted_per_transaction.append(count)
            if count:
                # A separate gateway-style connection can commit between GC pages.
                writer.execute("INSERT OR REPLACE INTO state_meta(key,value) VALUES('writer-progress','ok')")
                writer.commit()
                assert db.get_session("large") is None
                assert db.search_messages("deletebatchneedle") == []
            return result

        db._execute_write = measured
        if operation == "single":
            assert db.delete_session("large")
        elif operation == "chain":
            assert db.delete_sessions(["large"], include_compression_chain=True) == 1
        elif operation == "prune":
            assert db.prune_sessions(older_than_days=1) == 1
        else:
            mutate_runtime_session = _mutate_runtime_session
            from tests.fakes.runtime_owner import begin_runtime_epoch
            epoch = begin_runtime_epoch(db, instance_id="delete-test")
            snap = db.get_session("large")
            assert snap is not None
            result = mutate_runtime_session(
                db, epoch=epoch, principal_id="human", session_id="large", request_id="delete",
                expected_revision=snap["runtime_revision"], expected_generation=snap["runtime_generation"],
                operation="delete", payload={})
            assert result["deleted_ids"] == ["large"]
        writer.close()
        assert sum(deleted_per_transaction) == 1025
        assert max(deleted_per_transaction) <= 64, deleted_per_transaction
        assert db.get_session("large") is None
        assert db.search_messages("deletebatchneedle") == []
        assert db._read_one("SELECT COUNT(*) FROM messages")[0] == 0
        for table in ("messages_fts", "messages_fts_trigram", "messages_fts_cjk"):
            if db._read_one("SELECT 1 FROM sqlite_master WHERE name=?", (table,)):
                db._execute_write(lambda conn, table=table: conn.execute(
                    f"INSERT INTO {table}({table}, rank) VALUES('integrity-check', 1)"))
    finally:
        db.close()


@pytest.mark.parametrize("phase", ["retirement", "batch"])
def test_interrupted_delete_is_invisible_and_next_prune_resumes(tmp_path, monkeypatch, phase):
    from persistence.sqlite.conversation._store.deletion import finish_pending_deletes
    RuntimeStoreError = AuthorityRefusal
    from persistence.sqlite.conversation._store.timeline import get_session_timeline

    path = tmp_path / "state.db"
    db = SessionDB(path)
    db.create_session("doomed", source="cli")
    db.create_session("keep", source="cli")
    db._execute_write(lambda conn: conn.execute("UPDATE sessions SET title='Doomed', session_key='doomed-key' WHERE id='doomed'"))
    db.append_messages_batch("doomed", [
        {"role": "user", "content": f"pendingdeletionneedle {i}"} for i in range(200)
    ])
    execute_write = db._execute_write
    chunks = 0

    def interrupt(callback, *args, **kwargs):
        nonlocal chunks
        before = db._read_one("SELECT COUNT(*) FROM messages WHERE session_id='doomed'")[0]
        result = execute_write(callback, *args, **kwargs)
        after = db._read_one("SELECT COUNT(*) FROM messages WHERE session_id='doomed'")[0]
        pending = db._read_one("SELECT 1 FROM state_meta WHERE json_valid(value) "
                               "AND json_type(value, '$.cleanup')='object'")
        if chunks == 0 and ((phase == "batch" and after < before) or (phase == "retirement" and pending)):
            chunks += 1
            raise RuntimeError("simulated process interruption after committed chunk")
        return result

    monkeypatch.setattr(db, "_execute_write", interrupt)
    with pytest.raises(RuntimeError, match="simulated process interruption"):
        db.delete_session("doomed")
    assert chunks == 1
    remaining = db._read_one("SELECT COUNT(*) FROM messages WHERE session_id='doomed'")[0]
    assert 0 < remaining <= 200
    assert remaining == 200 if phase == "retirement" else remaining < 200
    assert db.get_session("doomed") is None
    assert db.get_session_list_row("doomed") is None
    assert db.get_session_by_title("Doomed") is None
    assert db.get_session_title("doomed") is None
    assert db.resolve_session_by_title("Doomed") is None
    assert get_session_timeline(db, "doomed")["entries"] == []
    assert db.list_gateway_sessions(active_only=False) == []
    assert db.get_messages("doomed", include_inactive=True) == []
    assert db.get_messages("doomed", include_compacted=True) == []
    assert db.display_message_count("doomed") == 0
    assert db.search_messages("pendingdeletionneedle") == []
    with monkeypatch.context() as fallback:
        fallback.setattr(db, "_fts_stale", True)
        assert db.search_messages("pendingdeletionneedle") == []
        intercept_reads(fallback, db, lambda sql: "FROM messages m" in sql and " LIKE ?" in sql,
                        raising(sqlite3.DatabaseError, "injected read failure"))
        with pytest.raises(sqlite3.DatabaseError, match="injected read failure"):
            db.search_messages("pendingdeletionneedle")
    assert all(row["id"] != "doomed" for row in db.list_sessions_rich(include_hidden=True, include_archived=True))
    with pytest.raises(sqlite3.IntegrityError):
        db.append_message("doomed", "user", "must not resurrect")
    survivor = db._read_one("SELECT id FROM messages WHERE session_id='doomed' LIMIT 1")[0]
    assert db.set_user_message_content("doomed", survivor, "changed after retirement") == 0
    with pytest.raises(RuntimeStoreError, match="not_found"):
        db.create_session("doomed", source="cli")
    with pytest.raises(RuntimeStoreError, match="not_found"):
        db.create_session("late-child", source="cli", parent_session_id="doomed")
    from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX
    from persistence.sqlite.housekeeping._retirement import prune_retired_tombstones
    execute_write(lambda conn: conn.execute(
        "UPDATE state_meta SET value=json_set(value, '$.expires', json('true'), '$.retired_at', 1) WHERE key=?",
        (RETIRED_PREFIX + "doomed",)))
    execute_write(lambda conn: prune_retired_tombstones(conn))
    assert db._read_one("SELECT 1 FROM state_meta WHERE key=?", (RETIRED_PREFIX + "doomed",))
    db.close()

    reopened = SessionDB(path)
    try:
        assert reopened.get_session("doomed") is None
        assert reopened.prune_sessions(older_than_days=1) == 0
        finish_pending_deletes(reopened)  # idempotent, also safe after another cleaner won
        assert reopened._read_one("SELECT 1 FROM sessions WHERE id='doomed'") is None
        assert reopened._read_one("SELECT 1 FROM messages WHERE session_id='doomed'") is None
        assert reopened.get_session("keep") is not None
        assert reopened._read_one("PRAGMA foreign_key_check") is None
        reopened._execute_write(lambda conn: conn.execute(
            "INSERT INTO messages_fts(messages_fts, rank) VALUES('integrity-check', 1)"))
    finally:
        reopened.close()


def test_tool_payload_bytes_bound_each_transaction(tmp_path):
    from persistence.sqlite.conversation._store.deletion import DELETE_BYTES

    db = SessionDB(tmp_path / "state.db")
    try:
        db.create_session("tools", source="cli")
        db.append_messages_batch("tools", [
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": str(i), "type": "function", "function": {"name": "payload", "arguments": "x" * (DELETE_BYTES // 2 + 1024)},
            }]} for i in range(6)
        ])
        sizes = dict(db._read_all("SELECT id,length(CAST(tool_calls AS BLOB)) FROM messages"))
        deleted = []
        pages = []
        db._conn.create_function("record_deleted_payload", 1, deleted.append)
        db._conn.execute("CREATE TEMP TRIGGER count_payload AFTER DELETE ON messages "
                         "BEGIN SELECT record_deleted_payload(old.id); END")
        execute_write = db._execute_write

        def measured(callback, *args, **kwargs):
            deleted.clear()
            result = execute_write(callback, *args, **kwargs)
            if deleted:
                pages.append(sum(sizes[row_id] for row_id in deleted))
            return result

        db._execute_write = measured
        assert db.delete_session("tools")
        assert len(pages) >= 3
        assert max(pages) <= DELETE_BYTES
        assert sum(pages) == sum(sizes.values())
    finally:
        db.close()


def test_chain_snapshot_fences_are_checked_before_retirement(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    try:
        db.create_session("root", source="cli")
        db.end_session("root", "compression")
        db.create_session("tip", source="cli", parent_session_id="root")
        assert not db.delete_session("tip", include_compression_chain=True, expected_delete_ids=["tip"])
        assert db.get_session("root") is not None
        assert db.get_session("tip") is not None
        assert db.delete_session("tip", include_compression_chain=True,
                                 expected_delete_ids=["root", "tip"], expected_display_messages={"root": [], "tip": []})
        assert db.get_session("root") is None
        assert db.get_session("tip") is None
    finally:
        db.close()


def test_failed_page_rolls_back_and_a_later_delete_recovers(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    try:
        db.create_session("failed", source="cli")
        db.append_messages_batch("failed", [{"role": "user", "content": "rollbackneedle"}] * 70)
        db._conn.execute("CREATE TEMP TRIGGER refuse_delete BEFORE DELETE ON messages "
                         "BEGIN SELECT RAISE(ABORT, 'injected page failure'); END")
        with pytest.raises(sqlite3.IntegrityError, match="injected page failure"):
            db.delete_session("failed")
        assert db.get_session("failed") is None
        assert db._read_one("SELECT COUNT(*) FROM messages WHERE session_id='failed'")[0] == 70
        assert db.search_messages("rollbackneedle") == []
        db._conn.execute("DROP TRIGGER refuse_delete")
        assert not db.delete_session("missing")  # entrypoint resumes the failed page first
        assert db._read_one("SELECT 1 FROM messages WHERE session_id='failed'") is None
        db._execute_write(lambda conn: conn.execute(
            "INSERT INTO messages_fts(messages_fts, rank) VALUES('integrity-check', 1)"))
    finally:
        db.close()
