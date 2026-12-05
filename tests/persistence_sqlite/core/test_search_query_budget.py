"""Broad recall must fail explicitly, without losing full-body tool-tail recall."""

import logging
import sqlite3
from contextlib import contextmanager

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import search as search_store
from persistence.sqlite.conversation._store import search_runtime as runtime
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.search import search_messages
from persistence.sqlite.conversation._store.sessions import create_session
from tests.persistence_sqlite.core._search_seams import intercept_reads, recall


@pytest.fixture
def corpus(tmp_path):
    db = StoreHolder(tmp_path / "state.db")
    create_session(db, "history", source="cli", model="test")
    # Common identifier tokens and sparse matches force more than one progress interval.
    # The writer is autocommit; corpus setup needs one durable commit, not 4000.
    db._conn.execute("BEGIN")
    db._conn.executemany(
        "INSERT INTO messages(session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
        [("history", "tool", f"proc common recovery_context fixture {i}", i) for i in range(4000)],
    )
    db._conn.commit()
    yield db
    db.close()


@pytest.mark.parametrize("query,roles,detail", [
    ("proc_58b8d12db05f", "tool", "full"),
    ('"deleg_def0dbfd" "recovery_context"', "tool", "adaptive"),
    ('"fix/resume-admission-fixture"', "assistant,tool", "adaptive"),
    ("common", "tool", "full"),
    ("common", "user,assistant", "adaptive"),
])
def test_broad_query_is_an_error_and_reader_is_reusable(corpus, monkeypatch, query, roles, detail):
    clock = [runtime.time.monotonic()]
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    statements, after_interrupt = [], []

    def expire_at_search(sql):
        operation = runtime.current_search(corpus)
        after_interrupt.append(operation is not None and operation.query_budget_expired)
        statements.append(sql)
        clock[0] += 31.0

    intercept_reads(monkeypatch, corpus,
                    lambda sql: (" LIKE " in sql and "FROM messages m" in sql) or " MATCH " in sql, expire_at_search)
    returned = []
    original_return = corpus._return_read_conn

    def check_return(conn):
        # This exact recycled connection must have its interrupt callback removed.
        assert conn.execute(
            "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<2000) "
            "SELECT sum(x) FROM n"
        ).fetchone()[0] == 2001000
        returned.append(conn)
        original_return(conn)

    monkeypatch.setattr(corpus, "_return_read_conn", check_return)
    result = recall(corpus, query=query, role_filter=roles, detail=detail)
    assert result["success"] is False, result
    assert "search too broad" in result["error"].lower()
    assert "refine" in result["error"].lower()
    assert "results" not in result
    # No fallback scan or partial success after interruption.
    assert statements and not any(after_interrupt)
    if "user" in roles or roles == "tool":
        assert len(statements) == 1
    # With both conversation and tool roles the tool searches the word index first (a phrase lookup that
    # finishes within one progress interval, then its trigram retry) and the tool rows by substring, where the
    # budget interrupts; nothing runs after that.
    assert returned


def test_nested_searches_share_budget_and_keep_tail_hits(corpus, monkeypatch, caplog):
    from persistence.sqlite._schema_ddl import FTS_TOOL_CONTENT_PREFIX_CHARS

    append_message(corpus, "history", role="tool", content="x" * FTS_TOOL_CONTENT_PREFIX_CHARS + " tailneedle")
    clock = [runtime.time.monotonic()]
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(search_store, "_search_slow_ms", lambda: 0)
    with caplog.at_level(logging.INFO, logger="hermes_state"):
        with runtime.search_operation(corpus):
            # The queryless outer scope must acquire a budget when a query starts.
            assert search_messages(corpus, "tailneedle", role_filter=["tool"], fields=["id"])
            clock[0] += 31.0
            with pytest.raises(sqlite3.OperationalError, match="search too broad"):
                search_messages(corpus, "common", role_filter=["tool"], fields=["id"])
    lines = [r.getMessage() for r in caplog.records if "slow session search:" in r.getMessage()]
    assert len(lines) == 1
    assert "path=like_scan" in lines[0]
    assert "rows=err" in lines[0]


@pytest.mark.parametrize("ignored_query", ["", "common"])
def test_browse_and_transcript_shapes_never_install_a_deadline(corpus, monkeypatch, ignored_query):
    original = corpus._checkout_read_conn

    class Reader:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def set_progress_handler(self, handler, steps):
            assert handler is None, "queryless recall must not install a search deadline"

    @contextmanager
    def no_deadline():
        def checkout(**kwargs):
            conn = original(**kwargs)
            return Reader(conn) if conn is not None else None

        original_return = corpus._return_read_conn
        monkeypatch.setattr(corpus, "_checkout_read_conn", checkout)
        monkeypatch.setattr(corpus, "_return_read_conn", lambda reader: original_return(reader.conn))
        yield

    with no_deadline():
        assert recall(corpus)["success"]
        # A session_id with a query searches inside that session, which is query-bearing recall and takes the
        # deadline by design; the whole-session read is the queryless shape.
        assert recall(corpus, session_id="history")["success"]
        assert recall(corpus, session_id="history", around_message_id=1, query=ignored_query)["success"]
