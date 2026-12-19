"""The file's bounded search queue reserves capacity for ordinary reads, including across holders."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import search_runtime as runtime
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.search import search_messages
from persistence.sqlite.conversation._store.sessions import create_session
from tests.waiting import wait_until


def _store(tmp_path, **kw):
    holder = StoreHolder(tmp_path / "state.db", **kw)
    create_session(holder, "s1", "cli", model="m")
    append_message(holder, "s1", role="user", content="needle in the haystack")
    return holder


@pytest.mark.requires_wal
def test_nested_search_reuses_the_outer_reader_without_another_slot(tmp_path, monkeypatch):
    holder = _store(tmp_path)
    monkeypatch.setattr(runtime, "_MAX_ACTIVE_SEARCHES", 1)
    monkeypatch.setattr(runtime, "_READER_WAIT_S", 0)
    try:
        with runtime.search_operation(holder) as outer:
            assert runtime.active_searches(holder) == 1
            with holder._read_ctx():
                assert search_messages(holder, "needle")[0]["session_id"] == "s1"
                assert runtime.current_search(holder) is outer
        assert runtime.active_searches(holder) == 0
    finally:
        holder.close()


@pytest.mark.requires_wal
@pytest.mark.parametrize("read_only", [False, True])
def test_search_waits_for_another_holder_and_never_falls_back_to_the_writer(tmp_path, monkeypatch, read_only):
    holder = _store(tmp_path)
    other = StoreHolder(holder.db_path, read_only=read_only)
    monkeypatch.setattr(runtime, "_MAX_ACTIVE_SEARCHES", 1)
    queue = runtime._queue_for(holder)
    try:
        assert runtime._queue_for(other) is queue
        with ThreadPoolExecutor(max_workers=1) as pool:
            with runtime.search_operation(holder):
                future = pool.submit(search_messages, other, "needle")
                wait_until(lambda: len(queue.waiters) == 1, timeout=3, what="search waiting for admission")
                assert not future.done() and queue.active == 1
            assert future.result(timeout=5)[0]["session_id"] == "s1"
        assert not queue.waiters and queue.active == 0
    finally:
        other.close()
        holder.close()


@pytest.mark.requires_wal
def test_search_admission_expires_without_taking_an_ordinary_reader(tmp_path, monkeypatch):
    holder = _store(tmp_path)
    monkeypatch.setattr(runtime, "_MAX_ACTIVE_SEARCHES", 1)
    monkeypatch.setattr(runtime, "_READER_WAIT_S", 0.05)
    queue = runtime._queue_for(holder)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool, runtime.search_operation(holder):
            with pytest.raises(sqlite3.OperationalError, match="queue wait expired"):
                pool.submit(search_messages, holder, "needle").result(timeout=3)
            assert queue.active == 1 and not queue.waiters
        assert search_messages(holder, "needle")[0]["session_id"] == "s1"
    finally:
        holder.close()
