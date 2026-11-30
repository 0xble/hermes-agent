"""Writer-lock holders seek instead of scanning, and searches leave read permits for ordinary reads."""

import json
import threading
import time

import pytest

import hermes_state_search_runtime as runtime
from hermes_state import SessionDB
from hermes_state_gateway import _ROUTING_BY_KEY_SQL
from hermes_state_titles import LINEAGE_TITLES_SQL, lineage_title_params, next_title_in_lineage
from tests.waiting import wait_until


@pytest.fixture
def db(tmp_path):
    store = SessionDB(db_path=tmp_path / "state.db")
    yield store
    store.close()


def _plan(conn, sql, params):
    return " | ".join(row[-1] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params))


def test_routing_by_key_seeks_every_scope(db):
    for scope in ("", "/profile/sessions", "other"):
        db.save_gateway_routing_entry("k", json.dumps({"session_id": "s1"}), scope=scope)
        db.save_gateway_routing_entry("unrelated", json.dumps({"session_id": "s2"}), scope=scope)
    sql = _ROUTING_BY_KEY_SQL.format(action="SELECT scope")
    plan = _plan(db._conn, sql, ("k",))
    assert "SCAN gateway_routing" not in plan
    assert "(scope=? AND session_key=?)" in plan
    assert sorted(r[0] for r in db._conn.execute(sql, ("k",))) == ["", "/profile/sessions", "other"]
    assert db._conn.execute(_ROUTING_BY_KEY_SQL.format(action="SELECT 1"), ("k",)).fetchall()
    assert not db._conn.execute(sql, ("missing",)).fetchall()


def test_unbind_removes_the_key_in_every_scope_only(db):
    db.create_session("s1", source="telegram")
    for scope in ("", "/profile/sessions"):
        db.save_gateway_routing_entry("k", json.dumps({"session_id": "s1"}), scope=scope)
    db.save_gateway_routing_entry("keep", json.dumps({"session_id": "s1"}), scope="")
    assert db.unbind_gateway_session_peer("k", "s1")
    assert db.load_gateway_routing_entry("k", scope="") is None
    assert db.load_gateway_routing_entry("k", scope="/profile/sessions") is None
    assert db.load_gateway_routing_entry("keep", scope="") is not None


def test_unbind_refuses_when_another_scope_routes_the_key_elsewhere(db):
    db.create_session("s1", source="telegram")
    db.save_gateway_routing_entry("k", json.dumps({"session_id": "s1"}), scope="")
    db.save_gateway_routing_entry("k", json.dumps({"session_id": "other"}), scope="z-scope")
    assert not db.unbind_gateway_session_peer("k", "s1")
    assert db.load_gateway_routing_entry("k", scope="") is not None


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
        db.create_session(f"s{i}", source="cli")
        db.set_session_title(f"s{i}", title)
    assert next_title_in_lineage(db._conn, base) == expected
    assert db.get_next_title_in_lineage(base) == expected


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
