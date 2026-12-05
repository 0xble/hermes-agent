"""Search failures are not misses, and writer load must not delay recall."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state.readpool import _READ_POOL_MAX
from persistence.sqlite.conversation._store import search as search_store
from persistence.sqlite.conversation._store import search_runtime as runtime
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.search import search_messages
from persistence.sqlite.conversation._store.sessions import create_session
from tests.persistence_sqlite.core._search_seams import intercept_reads, raising, recall


@pytest.fixture
def db(tmp_path):
    store = StoreHolder(tmp_path / "state.db")
    create_session(store, "history", source="cli", model="test")
    append_message(store, "history", role="user", content="needle remembered")
    yield store
    store.close()


@pytest.mark.parametrize("message,is_syntax", [
    ("fts5: syntax error near \"AND\"", True),
    ("unterminated string", True),
    ("database is locked", False),
    ("database table is locked", False),
    ("interrupted", False),
    ("no such table: messages_fts", False),
])
def test_only_fts_syntax_errors_are_misses(db, monkeypatch, message, is_syntax):
    intercept_reads(monkeypatch, db, lambda sql: " MATCH " in sql, raising(sqlite3.OperationalError, message))
    if is_syntax:
        assert search_messages(db, "needle") == []
    else:
        with pytest.raises(sqlite3.OperationalError, match=message):
            search_messages(db, "needle")
        result = recall(db, query="needle")
        assert result["success"] is False
        assert message in result["error"]


def test_search_and_tool_hydration_bypass_writer_at_reader_capacity(db):
    # Occupy every existing reader. The search must wait for a reader to return,
    # not fall back to the writer. Keep the writer held until ALL recall finishes.
    held = [db._checkout_read_conn() for _ in range(_READ_POOL_MAX)]
    assert all(held)
    started = threading.Event()

    def run_recall():
        started.set()
        return search_messages(db, "needle"), recall(db, query="needle")

    with ThreadPoolExecutor(max_workers=1) as executor:
        db._lock.acquire()
        try:
            future = executor.submit(run_recall)
            assert started.wait(5)
            db._read_pool.put_nowait(held.pop())
            rows, payload = future.result(timeout=5)
            assert len(rows) == 1 and rows[0]["context"]
            assert payload["success"] and payload["count"] == 1
            assert payload["results"][0]["messages"]
        finally:
            db._lock.release()
            for conn in held:
                db._read_pool.put_nowait(conn)


@pytest.mark.parametrize("query", ["needle", "查询历史", "记", "nevermatch needle"])
def test_match_routes_propagate_busy(db, monkeypatch, query):
    intercept_reads(monkeypatch, db, lambda sql: " MATCH " in sql, raising(sqlite3.OperationalError, "interrupted"))
    # Single-character CJK may choose LIKE, so force that SQL failure too.
    if query == "记":
        def like_fails(*_args, **_kwargs):
            raise sqlite3.OperationalError("interrupted")

        monkeypatch.setattr(search_store, "_like_rows", like_fails)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        search_messages(db, query)


def test_context_errors_surface_instead_of_dropping_hits(db, monkeypatch):
    with monkeypatch.context() as patch:
        intercept_reads(patch, db, lambda sql: "WITH target AS" in sql,
                        raising(sqlite3.OperationalError, "database is locked"))
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            search_messages(db, "needle")

    import persistence.sqlite.conversation.messages as messages_repository

    def fail_view(*a, **k):
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(messages_repository, "get_anchored_view", fail_view)
    payload = recall(db, query="needle")
    assert payload["success"] is False and "interrupted" in payload["error"]


@pytest.mark.parametrize("read_only", [False, True])
def test_independent_search_reader_is_read_only_without_wal_flag(db, read_only):
    from persistence.sqlite.conversation._store.search_runtime import search_operation

    reader = StoreHolder(db.db_path, read_only=True) if read_only else db
    reader._wal_active = False
    try:
        reader._lock.acquire()
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                assert executor.submit(search_messages, reader, "needle").result(timeout=5)
        finally:
            reader._lock.release()
        with search_operation(reader) as operation:
            assert operation.connection is not reader._conn
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                operation.connection.execute("DELETE FROM messages")
    finally:
        if read_only:
            reader.close()


def test_queue_exhaustion_is_explicit_and_cleans_up(db, monkeypatch):
    monkeypatch.setattr(db, "_checkout_read_conn", lambda **k: None)
    monkeypatch.setattr(runtime, "_READER_WAIT_S", 0)
    for _ in range(2):
        with pytest.raises(sqlite3.OperationalError, match="queue wait expired"):
            search_messages(db, "needle")
        assert runtime._queue_for(db).waiters == []
    monkeypatch.setattr(runtime, "_MAX_WAITERS", 0)
    payload = recall(db, query="needle")
    assert payload["success"] is False and "queue full" in payload["error"]


def test_queue_prioritizes_human_over_background_fifo(db):
    from persistence.sqlite.conversation._store.search_runtime import _queue_for, search_operation
    from gateway.session_context import set_session_vars, clear_session_vars
    from tests.waiting import wait_until

    held = [db._checkout_read_conn() for _ in range(_READ_POOL_MAX)]
    queue = _queue_for(db)
    order = []

    def run_recall(source):
        tokens = set_session_vars(source=source)
        try:
            with search_operation(db):
                order.append(source)
                assert search_messages(db, "needle")
        finally:
            clear_session_vars(tokens)

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = [executor.submit(run_recall, "cron")]
        try:
            wait_until(lambda: len(queue.waiters) == 1)
            futures.append(executor.submit(run_recall, "telegram"))
            wait_until(lambda: len(queue.waiters) == 2)
            futures.append(executor.submit(run_recall, "desktop"))
            wait_until(lambda: len(queue.waiters) == 3)
            db._read_pool.put_nowait(held.pop())
            for future in futures:
                future.result(timeout=5)
            assert order == ["telegram", "desktop", "cron"]
        finally:
            for conn in held:
                db._read_pool.put_nowait(conn)


def test_admission_timeout_never_interrupts_running_sql(db, monkeypatch):
    executing, release = threading.Event(), threading.Event()

    def hold(_sql):
        executing.set()
        assert release.wait(5)

    monkeypatch.setattr(runtime, "_READER_WAIT_S", 0)
    intercept_reads(monkeypatch, db, lambda sql: " MATCH " in sql, hold)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(search_messages, db, "needle")
        try:
            assert executing.wait(5)
        finally:
            release.set()
        assert len(future.result(timeout=5)) == 1


def test_stage_log_covers_tool_hydration_and_filters(db, monkeypatch, caplog):
    import logging
    import re

    monkeypatch.setattr(search_store, "_search_slow_ms", lambda: 0)
    with caplog.at_level(logging.INFO, logger="hermes_state"):
        result = recall(db, query="needle", sort="oldest", detail="full")
    assert result["count"] == 1
    logs = [record.getMessage() for record in caplog.records if "slow session search:" in record.getMessage()]
    assert len(logs) == 1
    line = logs[0]
    assert "caller=session_search tool" in line and "sort=oldest" in line
    assert "role_filter" in line and "limit" in line and "path=fts5" in line
    values = {key: float(value) for key, value in re.findall(r"(\w+_ms)=(\d+\.\d+)", line)}
    assert set(values) == {"reader_queue_ms", "sql_ms", "hydration_ms", "total_ms"}
    assert values["sql_ms"] > 0
    assert sum(values[key] for key in ("reader_queue_ms", "sql_ms", "hydration_ms")) <= values["total_ms"] + .01


@pytest.mark.parametrize("sort", [None, "newest", "oldest"])
def test_pagination_with_boundary_ties_is_exact(db, sort):
    for i in range(40):
        append_message(db, "history", role="user", content="identical tied needle", timestamp=100 + (i % 3))
    order = {None: "ORDER BY rank", "newest": "ORDER BY rank, m.timestamp DESC, m.id DESC",
             "oldest": "ORDER BY rank, m.timestamp ASC, m.id ASC"}[sort]
    sql, params = search_store._fts_match_sql("messages_fts", "needle", order, limit=41, offset=0,
                                              include_inactive=False, source_filter=None,
                                              exclude_sources=None, role_filter=None)
    reference = [row["id"] for row in db._read_all(sql, params)]
    actual = [row["id"] for offset in range(0, 41, 7)
              for row in search_messages(db, "needle", sort=sort, limit=7, offset=offset, fields=["id"])]
    assert actual == reference


def test_corrupt_search_never_takes_writer_for_repair(db, monkeypatch):
    import persistence.sqlite._holder as holder_module
    import persistence.sqlite._schema as schema

    intercept_reads(monkeypatch, db, lambda sql: True,
                    raising(sqlite3.DatabaseError, "fts5: corrupt structure record"))

    def writer_repair(*a, **k):
        pytest.fail("search attempted writer repair")

    monkeypatch.setattr(schema, "_enter_fts_fail_open", writer_repair)
    monkeypatch.setattr(holder_module, "_enter_fts_fail_open", writer_repair)
    with pytest.raises(sqlite3.DatabaseError, match="corrupt"):
        search_messages(db, "needle")


def test_sqlite_result_code_overrides_parser_looking_text():
    from persistence.sqlite._state.errors import is_fts_query_syntax_error

    error = sqlite3.OperationalError('fts5: syntax error near "AND"')
    error.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
    assert not is_fts_query_syntax_error(error)


def test_read_open_error_releases_permit_and_surfaces(db, monkeypatch):
    # Start with no idle readers so the independent opener is actually tested.
    while not db._read_pool.empty():
        db._close_read_conn(db._read_pool.get_nowait())
    available = db._read_permits._value

    def fail(*a, **k):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(db, "_connect_read_only", fail)
    payload = recall(db, query="needle")
    assert payload["success"] is False and "unable to open" in payload["error"]
    assert db._read_permits._value == available


def test_search_after_close_does_not_reopen_writer(db):
    db.close()
    payload = recall(db, query="needle")
    assert payload["success"] is False and "closed" in payload["error"]
    assert db._conn is None


def test_failed_admission_log_retains_query_and_filters(db, monkeypatch, caplog):
    import logging

    monkeypatch.setattr(runtime, "_READER_WAIT_S", 0)
    monkeypatch.setattr(db, "_checkout_read_conn", lambda **k: None)
    monkeypatch.setattr(search_store, "_search_slow_ms", lambda: 0)
    with caplog.at_level(logging.INFO, logger="hermes_state"):
        with pytest.raises(sqlite3.OperationalError, match="queue wait expired"):
            search_messages(db, "needle", sort="oldest", role_filter=["user"])
    line = next(r.getMessage() for r in caplog.records if "slow session search:" in r.getMessage())
    assert "query='needle'" in line and "sort=oldest" in line
    assert "'role_filter': ['user']" in line and "path=admission" in line
