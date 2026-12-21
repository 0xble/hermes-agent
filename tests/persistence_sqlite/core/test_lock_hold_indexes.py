"""Plan and result contracts for the state.db write-lock hold indexes."""

from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from hermes_cli import maintenance_window
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.authority._admission_media import _held_media_paths as _held_media_paths_under
from persistence.sqlite.authority._admission_owner import compact_api_payloads
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence.sqlite.conversation._store.retirement import _RETIRE_ROUTES_SQL
from persistence.sqlite.conversation._store.sessions import (
    create_session, get_session, update_session_tool_names, update_system_prompt,
)
from persistence.sqlite.gateway._local_lineage import moved_receipts
from persistence.sqlite.housekeeping._settled_results import _record_mark
from persistence.sqlite.workers._context import worker_prompt
from persistence.sqlite.conversation._store.worker_lifecycle import insert_session_row_in_transaction


class _RecordingConnection:
    """Record SQL and bound parameters without expanding them like SQLite tracing does."""

    def __init__(self, conn, *, rewrite=None):
        self._conn = conn
        self.calls = []
        self._rewrite = rewrite

    def execute(self, sql, params=()):
        params = tuple(params)
        self.calls.append((sql, params))
        if self._rewrite:
            sql = self._rewrite(sql)
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _held_media_paths(conn):
    return _held_media_paths_under(conn, "/media")


def compact_settled_api_payloads(holder, *, admission_id):
    return compact_api_payloads(holder, [admission_id])


def _plan(conn, sql, params):
    return [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]


def _receipt(session_id, route, lineage=None):
    value = {"entry": {"session_id": session_id}, "route": route}
    if lineage is not None:
        value["lineage"] = lineage
    return json.dumps(value)


@pytest.mark.parametrize("fail", [False, True])
def test_startup_index_progress_ends_with_the_build(monkeypatch, fail):
    from contextlib import closing, nullcontext
    from persistence.sqlite import _schema

    leases = []
    monkeypatch.setattr(_schema, "report_startup_progress",
                        lambda seconds, *, phase: leases.append((seconds, phase)))
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE state_meta(key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE messages(session_id TEXT, message_uid TEXT)")
        conn.executemany("INSERT INTO state_meta VALUES (?, '{}')",
                         ((f"{POLICY_PREFIX}{i}",) for i in range(3000)))
        expected = pytest.raises(sqlite3.OperationalError, match="no such column") if fail else nullcontext()
        with expected, _schema._startup_index_progress(conn):
            _schema.create_state_meta_value_indexes(conn.cursor())
            assert len(leases) > 1
            assert set(leases) == {(600.0, "state_db_startup_indexes")}
            if fail:
                conn.execute("CREATE INDEX bad ON state_meta(missing_column)")
        leases.clear()
        assert conn.execute("SELECT sum(length(value)) FROM state_meta").fetchone() == (6000,)
        assert not leases


def test_moved_receipts_is_indexed_and_matches_not_indexed_for_all_target_modes(tmp_path):
    db = StoreHolder(tmp_path / "state.db")
    try:
        for sid, source in (("s1", "telegram"), ("s2", "slack"), ("s3", "cli")):
            create_session(db, sid, source, session_key=f"session:{sid}")
        create_session(db, "s-null", "telegram")
        db._conn.executemany(
            "INSERT INTO state_meta(key, value) VALUES (?, ?)",
            [
                (POLICY_PREFIX + "owner-1", _receipt("s1", "other:1")),
                (POLICY_PREFIX + "owner-2", _receipt("s2", "other:2", ["s2", "s2-parent"])),
                (POLICY_PREFIX + "owner-3", _receipt("s3", "session:s3")),
                (POLICY_PREFIX + "owner-null-session", _receipt("s-null", "other:null")),
                (POLICY_PREFIX + "owner-null", _receipt("s1", None)),
                (POLICY_PREFIX + "malformed", "not json"),
                (POLICY_PREFIX + "missing", _receipt("missing", "other")),
                ("unrelated:key", _receipt("s1", "other")),
            ],
        )
        db._conn.commit()

        for target_ids in (None, {"s2"}):
            recorder = _RecordingConnection(db._conn)
            actual = moved_receipts(recorder, target_ids)
            scans = [call for call in recorder.calls if "state_meta m" in call[0]]
            # One query, no "no query solution" fallback: SQLite cannot plan a forced partial index
            # from a bound GLOB, so the production query carries the index's literal predicate.
            assert len(scans) == 1
            sql, params = scans[0]
            index = "idx_state_meta_local_policy_route" if target_ids is None else "idx_state_meta_local_target"
            assert f"INDEXED BY {index}" in sql
            assert f"m.key GLOB '{POLICY_PREFIX}*'" in sql
            assert ("json_each(?)" in sql) is (target_ids is not None)
            plan_sql, plan_params = sql, params
            assert index in " ".join(_plan(db._conn, plan_sql, plan_params))

            reference_sql = plan_sql.replace(
                f"state_meta m INDEXED BY {index}", "state_meta m NOT INDEXED"
            )
            expected = {
                owner: (target, source)
                for owner, target, source in db._conn.execute(reference_sql, plan_params).fetchall()
            }
            assert actual == expected

        indexed = moved_receipts(db._conn)
        recorder = _RecordingConnection(db._conn)
        assert moved_receipts(recorder, owners={"owner-2"}) == {"owner-2": ("s2", "slack")}
        plan = _plan(db._conn, *recorder.calls[0])
        assert any("SEARCH m " in step and "(key=?)" in step for step in plan), plan
        db._conn.execute("DROP INDEX idx_state_meta_local_policy_route")
        db._conn.execute("DROP INDEX idx_state_meta_local_target")
        # Without the index the scan is slower but must still answer, never fail the boot heal or repoint.
        assert moved_receipts(db._conn) == indexed
        assert moved_receipts(db._conn, {"s2"}) == {k: v for k, v in indexed.items() if v[0] == "s2"}
    finally:
        db.close()


def _insert_admission(conn, seq_name, request_id, status, payload, principal_id="media-test"):
    conn.execute(
        """INSERT INTO session_admissions(
            admission_id, request_id, principal_id, target_session_id, lineage_json,
            payload_json, payload_digest, intent, status, owner_epoch, generation
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queue', ?, ?, ?)""",
        (seq_name, request_id, principal_id, "media-session", "[]", json.dumps(payload), seq_name, status,
         1 if status == "started" else None, 1 if status == "started" else None),
    )


def test_settlement_mark_uses_both_partial_indexes_and_preserves_unsettled_rows(tmp_path):
    db = StoreHolder(tmp_path / "state.db")
    try:
        create_session(db, "media-session", "cli")
        conn = db._conn
        for name in ("queued", "started", "unknown", "terminal"):
            _insert_admission(conn, name, name, name, {})
        _insert_admission(conn, "media", "media", "terminal", {"api_turn_v1": {"media": []}})
        conn.execute("UPDATE session_admissions SET outcome='steering' WHERE admission_id IN ('started','terminal')")
        expected = {str(row[0]) for row in conn.execute(
            "SELECT seq FROM session_admissions NOT INDEXED WHERE status!='terminal' OR outcome='steering'")}
        state = {"marks": [], "waiting": {}}
        recorder = _RecordingConnection(conn)
        _record_mark(recorder, state, 100)
        assert state["waiting"] == dict.fromkeys(expected)
        plan = [step for sql, params in recorder.calls for step in _plan(conn, sql, params)]
        for index in ("idx_session_admissions_held", "idx_session_admissions_steering"):
            assert any(index in step for step in plan), plan
        assert "SCAN session_admissions" not in plan
    finally:
        db.close()


def test_held_media_uses_partial_index_and_matches_not_indexed_after_mutations(tmp_path):
    db = StoreHolder(tmp_path / "state.db")
    try:
        create_session(db, "media-session", "cli")
        media = lambda name: [{"path": f"/media/{name}", "sha256": "a" * 64}]
        _insert_admission(db._conn, "terminal-no-media", "r1", "terminal", {})
        _insert_admission(
            db._conn, "terminal-api", "r2", "terminal",
            {"text": "hello", "api_turn_v1": {"media": media("api"), "history": [{"role": "user"}]}},
            principal_id="api",
        )
        _insert_admission(db._conn, "queued", "r3", "queued", {"attachments_v1": {"media": media("queued")}})
        _insert_admission(db._conn, "started", "r4", "started", {"native_text_v1": {"media": media("started")}})
        _insert_admission(db._conn, "unknown", "r5", "unknown", {"text": "unknown"})
        _insert_admission(db._conn, "hosted-text", "hosted:6", "started", {"text": "hosted"})
        db._conn.commit()

        recorder = _RecordingConnection(db._conn)
        actual = _held_media_paths(recorder)
        sql, params = next(call for call in recorder.calls if "FROM session_admissions" in call[0])
        plan = _plan(db._conn, sql, params)
        assert "idx_session_admissions_held" in " ".join(plan), plan
        reference = _RecordingConnection(
            db._conn,
            rewrite=lambda query: query.replace("FROM session_admissions", "FROM session_admissions NOT INDEXED"),
        )
        assert actual == _held_media_paths(reference)

        # SQLite maintains the partial index as rows become terminal and as compact_settled_api_payloads
        # strips API media; both transitions must preserve the exact result set.
        db._conn.execute("UPDATE session_admissions SET status='terminal' WHERE admission_id='queued'")
        compact_settled_api_payloads(db, admission_id="terminal-api")
        db._conn.execute(
            "UPDATE session_admissions SET payload_json=json_remove(payload_json, '$.api_turn_v1.media') "
            "WHERE admission_id='terminal-api'"
        )
        db._conn.commit()
        assert _held_media_paths(_RecordingConnection(db._conn)) == _held_media_paths(reference)

        db._conn.execute("DROP INDEX idx_session_admissions_held")
        db._conn.commit()
        recorder = _RecordingConnection(db._conn)
        _held_media_paths(recorder)
        sql, params = next(call for call in recorder.calls if "FROM session_admissions" in call[0])
        with sqlite3.connect(db.db_path) as probe:
            assert "idx_session_admissions_held" not in " ".join(_plan(probe, sql + " /* dropped */", params))
    finally:
        db.close()


def test_targeted_prompt_delete_plan_and_reupsert_behavior(tmp_path):
    db = StoreHolder(tmp_path / "state.db")
    try:
        original = "original prompt"
        replacement = "replacement prompt"
        create_session(db, "new-prompt-session", "cli", system_prompt="new prompt kept")
        assert db._conn.execute("SELECT COUNT(*) FROM system_prompts WHERE prompt='new prompt kept'").fetchone()[0] == 1
        create_session(db, "prompt-session", "cli", system_prompt=original)
        original_hash = hashlib.sha256(original.encode()).hexdigest()
        replacement_hash = hashlib.sha256(replacement.encode()).hexdigest()
        assert db._conn.execute("SELECT 1 FROM system_prompts WHERE hash=?", (original_hash,)).fetchone()

        recorder = _RecordingConnection(db._conn)
        insert_session_row_in_transaction(
            db, recorder, "prompt-session", "cli", system_prompt=replacement
        )
        sql, params = next(call for call in recorder.calls if call[0].startswith("DELETE FROM system_prompts WHERE hash=?"))
        plan = _plan(db._conn, sql, params)
        assert any(detail.startswith("SEARCH system_prompts") for detail in plan), plan
        assert db._conn.execute("SELECT hash FROM system_prompts WHERE hash=?", (original_hash,)).fetchone()
        assert db._conn.execute("SELECT hash FROM system_prompts WHERE hash=?", (replacement_hash,)).fetchone() is None
    finally:
        db.close()


@pytest.mark.parametrize("worker", [False, True])
def test_prompt_replacement_collects_only_its_previous_reference(tmp_path, monkeypatch, worker):
    with StoreHolder(tmp_path / "state.db") as db:
        pins = ["fixture-tool"]
        original = json.dumps(pins)
        create_session(db, "owner", "cli", system_prompt=original)
        create_session(db, "shared", "cli")
        update_session_tool_names(db, "shared", pins)
        original_hash = hashlib.sha256(original.encode()).hexdigest()
        unrelated_hash = db._store_system_prompt(db._conn, "unrelated old orphan")
        recorder = _RecordingConnection(db._conn)

        if worker:
            worker_prompt(db, recorder, "owner", {"system_prompt": "updated"})
        else:
            monkeypatch.setattr(db, "_execute_write", lambda write, **_kwargs: write(recorder))
            update_system_prompt(db, "owner", "updated")

        deletes = [(sql, params) for sql, params in recorder.calls if sql.startswith("DELETE FROM system_prompts")]
        assert len(deletes) == 1
        sql, params = deletes[0]
        assert params == (original_hash,)
        assert any(detail.startswith("SEARCH system_prompts") for detail in _plan(db._conn, sql, params))
        assert get_session(db, "owner")["system_prompt"] == "updated"
        assert db._conn.execute("SELECT hash FROM system_prompts WHERE hash=?", (original_hash,)).fetchone()

        update_session_tool_names(db, "shared", None)
        assert db._conn.execute("SELECT hash FROM system_prompts WHERE hash=?", (original_hash,)).fetchone() is None
        assert db._conn.execute("SELECT hash FROM system_prompts WHERE hash=?", (unrelated_hash,)).fetchone()


def test_route_retirement_looks_routes_up_by_target_and_matches_the_unindexed_result(
    backend, scope_a, scope_b, tmp_path, monkeypatch,
):
    """Each prune batch's route retirement uses idx_gateway_routing_entry_session instead of
    parsing every routing entry, and deletes exactly the rows the unindexed delete would."""
    def seed(conn):
        rows = [("", f"route-{i}", json.dumps({"session_id": f"s{i % 7}"}), 1.0) for i in range(60)]
        rows += [("", "malformed", "{not json", 1.0), ("", "no-target", json.dumps({"other": 1}), 1.0),
                 ("", "array", json.dumps(["s1"]), 1.0)]
        conn.executemany("INSERT INTO gateway_routing(scope, session_key, entry_json, updated_at) VALUES(?,?,?,?)", rows)

    targets = json.dumps(["s1", "s3"])
    indexed_store = backend.open(scope_a)
    indexed, reference = indexed_store.holder(), backend.open(scope_b).holder()
    index_lookup = "SELECT 1 FROM sqlite_master WHERE name = 'idx_gateway_routing_entry_session'"
    media_root = str(tmp_path / "media")
    assert not indexed._read_one(index_lookup)  # no cold-start index build
    monkeypatch.setattr(maintenance_window, "deletion_window_open", lambda: False)
    assert indexed_store.maintenance.prune_sessions(older_than_days=1, media_root=media_root).count == 0
    assert not indexed._read_one(index_lookup)  # no index build in an unwindowed pass
    monkeypatch.setattr(maintenance_window, "deletion_window_open", lambda: True)
    assert indexed_store.maintenance.prune_sessions(
        older_than_days=1, media_root=media_root, within_deletion_window=True,
    ).count == 0
    plan = [row[3] for row in indexed._conn.execute("EXPLAIN QUERY PLAN " + _RETIRE_ROUTES_SQL, (targets,))]
    assert any("USING INDEX idx_gateway_routing_entry_session" in step for step in plan), plan
    for db in (indexed, reference):
        seed(db._conn)
    indexed._conn.execute(_RETIRE_ROUTES_SQL, (targets,))
    reference._conn.execute(
        _RETIRE_ROUTES_SQL.replace("FROM gateway_routing", "FROM gateway_routing NOT INDEXED"), (targets,))
    left = [sorted(r[0] for r in db._conn.execute("SELECT session_key FROM gateway_routing"))
            for db in (indexed, reference)]
    assert left[0] == left[1]
    assert {"malformed", "no-target", "array"} <= set(left[0])
    assert len(left[0]) == 63 - len([i for i in range(60) if i % 7 in (1, 3)])
