"""Writer-lock holders seek instead of scanning, and searches leave read permits for ordinary reads."""

import json
import threading
import time
from types import SimpleNamespace

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema import LINEAGE_TITLES_SQL, lineage_title_params, next_title_in_lineage
from persistence.sqlite.conversation._store import search_runtime as runtime
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.titles import get_next_title_in_lineage, set_session_title
from persistence.sqlite.gateway.routing import _ROUTING_BY_KEY_SQL
from tests.waiting import wait_until


@pytest.fixture
def db(tmp_path):
    store = StoreHolder(tmp_path / "state.db")
    yield store
    store.close()


def _save(db, key, entry_json, scope=""):
    db._execute_write(lambda conn: conn.execute(
        "INSERT INTO gateway_routing (scope, session_key, entry_json, updated_at) VALUES (?, ?, ?, 0)",
        (scope, key, entry_json)))


def _load(db, key, scope=""):
    row = db._conn.execute("SELECT entry_json FROM gateway_routing WHERE scope = ? AND session_key = ?",
                           (scope, key)).fetchone()
    return row[0] if row else None


def _unbind(db, key, session_id):
    from persistence.sqlite.gateway.routing import SQLiteRoutingRepository
    return SQLiteRoutingRepository.unbind_session_peer(SimpleNamespace(_store=SimpleNamespace(holder=lambda: db)),
                                                       key, session_id)


def _plan(conn, sql, params):
    return " | ".join(row[-1] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params))


def test_routing_by_key_seeks_every_scope(db):
    for scope in ("", "/profile/sessions", "other"):
        _save(db, "k", json.dumps({"session_id": "s1"}), scope=scope)
        _save(db, "unrelated", json.dumps({"session_id": "s2"}), scope=scope)
    sql = _ROUTING_BY_KEY_SQL.format(action="SELECT scope")
    for action in ("SELECT scope", "SELECT entry_json", "DELETE"):
        plan = _plan(db._conn, _ROUTING_BY_KEY_SQL.format(action=action), ("k",))
        assert "SCAN gateway_routing" not in plan
        assert "(scope=? AND session_key=?)" in plan
    assert sorted(r[0] for r in db._conn.execute(sql, ("k",))) == ["", "/profile/sessions", "other"]
    assert db._conn.execute(_ROUTING_BY_KEY_SQL.format(action="SELECT 1"), ("k",)).fetchall()
    assert not db._conn.execute(sql, ("missing",)).fetchall()


def test_unbind_removes_the_key_in_every_scope_only(db):
    create_session(db, "s1", "telegram")
    for scope in ("", "/profile/sessions"):
        _save(db, "k", json.dumps({"session_id": "s1"}), scope=scope)
    _save(db, "keep", json.dumps({"session_id": "s1"}), "")
    assert _unbind(db, "k", "s1")
    assert _load(db, "k", "") is None
    assert _load(db, "k", "/profile/sessions") is None
    assert _load(db, "keep", "") is not None


def test_unbind_refuses_when_another_scope_routes_the_key_elsewhere(db):
    create_session(db, "s1", "telegram")
    _save(db, "k", json.dumps({"session_id": "s1"}), "")
    _save(db, "k", json.dumps({"session_id": "other"}), "z-scope")
    assert not _unbind(db, "k", "s1")
    assert _load(db, "k", "") is not None


def test_lineage_titles_use_the_unique_title_index(db):
    plan = _plan(db._conn, f"SELECT title FROM sessions WHERE {LINEAGE_TITLES_SQL}", lineage_title_params("x"))
    assert "SCAN sessions" not in plan
    assert "idx_sessions_title_unique" in plan


@pytest.mark.parametrize("existing,base,expected", [
    ([], "Plan", "Plan"),
    (["Plan"], "Plan", "Plan #2"),
    (["Plan", "Plan #2", "Plan #7"], "Plan #3", "Plan #8"),
    (["Plan", "Planning #4", "Plan#9", "Plan #x"], "Plan", "Plan #2"),
    # LIKE wildcards in the base are literal.
    (["50% off_now", "50% off_now #3", "50X offXnow #9"], "50% off_now", "50% off_now #4"),
])
def test_next_title_in_lineage_numbers(db, existing, base, expected):
    for i, title in enumerate(existing):
        create_session(db, f"s{i}", "cli")
        set_session_title(db, f"s{i}", title)
    assert next_title_in_lineage(db._conn, base) == expected
    assert get_next_title_in_lineage(db, base) == expected


class _FakeDb:
    """Counts permits like the real pool, without SQLite."""

    def __init__(self, permits):
        self.permits = permits
        self.lock = threading.Lock()
        self.out = 0

    def _checkout_read_conn(self, *, independent=False):
        with self.lock:
            if self.out >= self.permits:
                return None
            self.out += 1
            return object()

    def _return_read_conn(self, conn):
        with self.lock:
            self.out -= 1


def test_searches_hold_at_most_half_the_read_permits(monkeypatch):
    monkeypatch.setattr(runtime, "_READER_WAIT_S", 0.3)
    queue = runtime._ReaderQueue()
    db = _FakeDb(permits=runtime._READ_POOL_MAX)
    held = [queue.checkout(db, 0) for _ in range(runtime._MAX_ACTIVE_SEARCHES)]
    assert queue.active == runtime._MAX_ACTIVE_SEARCHES
    # Permits remain for ordinary reads, but another search waits instead of taking one.
    assert db.out < db.permits
    started = time.monotonic()
    with pytest.raises(Exception, match="queue wait expired"):
        queue.checkout(db, 0)
    assert time.monotonic() - started >= 0.25
    assert db.out == len(held)


def test_released_search_slot_admits_the_next_search(monkeypatch):
    monkeypatch.setattr(runtime, "_READER_WAIT_S", 2.0)
    db = _FakeDb(permits=runtime._READ_POOL_MAX)
    monkeypatch.setattr(runtime, "_queue_for", lambda _db: queue)
    monkeypatch.setattr(runtime, "_priority", lambda: 0)
    queue = runtime._ReaderQueue()
    gate = threading.Event()
    done = []

    def hold():
        with runtime.search_operation(db, caller="test"):
            gate.wait(2)

    holders = [threading.Thread(target=hold) for _ in range(runtime._MAX_ACTIVE_SEARCHES)]
    for t in holders:
        t.start()
    wait_until(lambda: queue.active == runtime._MAX_ACTIVE_SEARCHES, timeout=2, what="search slots filled")

    def waiter():
        with runtime.search_operation(db, caller="test"):
            done.append(True)

    t = threading.Thread(target=waiter)
    t.start()
    wait_until(lambda: queue.waiters, timeout=2, what="search queued")
    assert not done and queue.active == runtime._MAX_ACTIVE_SEARCHES
    gate.set()
    t.join(3)
    for h in holders:
        h.join(3)
    assert done == [True]
    assert queue.active == 0 and db.out == 0
