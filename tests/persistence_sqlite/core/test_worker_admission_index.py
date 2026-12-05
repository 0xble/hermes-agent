"""Worker-adoption candidate lookup stays bounded by non-terminal admissions."""

from persistence.sqlite.authority._admission_store import get_session_admission
from persistence.sqlite.authority._runtime import _linked_worker_admission
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.workers._executions import adopt_worker_execution, register_worker_execution
from persistence_assembly import open_persistence, profile_scope
from tests.fakes.runtime_owner import begin_runtime_epoch
from tests.fixtures.storage_holder import raw_holder


_INDEX_NAME = "idx_session_admissions_worker_adoption"


class _RecordingConnection:
    """Record the SQL text and bound parameters exactly as the caller passes them.

    sqlite3's trace callback logs SQL with bound values expanded, which would turn a parameterized
    ``IN (?,?)`` into literals and hide a query that cannot use the partial index.
    """

    def __init__(self, conn):
        self._conn = conn
        self.calls = []

    def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        return self._conn.execute(sql, params)


def _adoption_candidate_plan(db, *, generation, owner_epoch, session_id):
    """EXPLAIN the exact candidate SQL and parameters _linked_worker_admission executes."""
    with db._read_ctx() as conn:
        recorder = _RecordingConnection(conn)
        _linked_worker_admission(recorder, session_id, generation, owner_epoch, ("started", "unknown"))
        sql, params = next(call for call in recorder.calls if "FROM session_admissions" in call[0])
        return [row["detail"] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]


def test_worker_adoption_uses_partial_index_and_ignores_terminal_history(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    db = raw_holder(store)
    try:
        create_session(db, "target", source="test")
        epoch = begin_runtime_epoch(store, instance_id="index-test")
        generation = 7
        db._execute_write(
            lambda conn: conn.execute(
                "UPDATE sessions SET runtime_generation=? WHERE id=?", (generation, "target")
            )
        )

        def seed(conn):
            rows = []
            for number in range(1_000):
                rows.append(
                    (
                        f"terminal-{number}", f"request-{number}", "history", "target", '["target"]',
                        "{}", f"digest-{number}", "queue", "terminal", "completed", epoch, generation,
                    )
                )
            rows.extend(
                [
                    (
                        "live-started", "live-request", "worker", "target", '["target"]', "{}", "live-digest",
                        "queue", "started", None, epoch, generation,
                    ),
                    (
                        "other-unknown", "other-request", "worker", "target", '["target"]', "{}", "other-digest",
                        "queue", "unknown", None, epoch, generation + 1,
                    ),
                    (
                        "queued", "queued-request", "worker", "target", '["target"]', "{}", "queued-digest",
                        "queue", "queued", None, None, None,
                    ),
                ]
            )
            conn.executemany(
                """INSERT INTO session_admissions(
                    admission_id, request_id, principal_id, target_session_id, lineage_json,
                    payload_json, payload_digest, intent, status, outcome, owner_epoch, generation
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )

        register_worker_execution(
            db,
            epoch=epoch,
            execution_id="worker",
            session_id="target",
            generation=generation,
            kind="compute",
            adoption_secret="secret",
        )
        db._execute_write(seed)

        plan = _adoption_candidate_plan(db, generation=generation, owner_epoch=epoch, session_id="target")
        assert any(_INDEX_NAME in detail for detail in plan), plan
        assert not any("SCAN session_admissions" in detail for detail in plan), plan

        adopted = adopt_worker_execution(
            db,
            epoch=epoch,
            execution_id="worker",
            session_id="target",
            generation=generation,
            adoption_secret="secret",
        )
        assert adopted["status"] == "running"
        live = get_session_admission(db, admission_id="live-started")
        other = get_session_admission(db, admission_id="other-unknown")
        queued = get_session_admission(db, admission_id="queued")
        assert live is not None and live["status"] == "started"
        assert other is not None and other["status"] == "unknown"
        assert queued is not None and queued["status"] == "queued"
        with db._read_ctx() as conn:
            terminal_count = conn.execute(
                "SELECT COUNT(*) FROM session_admissions WHERE status='terminal'"
            ).fetchone()[0]
        assert terminal_count == 1_000
    finally:
        store.close()
