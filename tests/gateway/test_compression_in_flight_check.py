"""#5 regression: _session_has_compression_in_flight must offload both blocking sources to thread pool."""
import threading
from unittest.mock import MagicMock

import pytest


def _make_runner(holder_value=None, record_thread=False, thread_sink=None):
    from gateway.run import GatewayRunner
    runner = GatewayRunner.__new__(GatewayRunner)

    store = MagicMock()
    store._lock = threading.Lock()
    store._loaded = True
    store._entries = {"k": MagicMock(session_id="sess-123")}
    store._ensure_loaded_locked = lambda: None
    runner.session_store = store

    raw_db = MagicMock()
    if record_thread and thread_sink is not None:
        def _holder(sid):
            thread_sink["thread"] = threading.get_ident()
            return holder_value
        raw_db.get_compression_lock_holder = _holder
    else:
        raw_db.get_compression_lock_holder = MagicMock(return_value=holder_value)

    session_db = MagicMock()
    session_db._db = raw_db
    runner._session_db = session_db
    return runner


@pytest.mark.asyncio
async def test_returns_false_when_no_session_store():
    from gateway.run import GatewayRunner
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.session_store = None
    runner._session_db = MagicMock()
    assert await runner._session_has_compression_in_flight("k") is False


@pytest.mark.asyncio
async def test_returns_false_when_holder_is_not_a_string():
    """Lock holders are session-id strings. A MagicMock auto-attr must not
    look like an in-flight compression and skip hygiene (#96953)."""
    runner = _make_runner(holder_value=MagicMock())
    assert await runner._session_has_compression_in_flight("k") is False
    runner = _make_runner(holder_value=True)
    assert await runner._session_has_compression_in_flight("k") is False
    runner = _make_runner(holder_value="")
    assert await runner._session_has_compression_in_flight("k") is False
    runner = _make_runner(holder_value="agent-1")
    assert await runner._session_has_compression_in_flight("k") is True


@pytest.mark.asyncio
async def test_db_call_runs_off_event_loop():
    """Regression core: get_compression_lock_holder MUST execute in non-event-loop thread."""
    sink = {}
    runner = _make_runner(holder_value="agent-1", record_thread=True, thread_sink=sink)
    loop_thread = threading.get_ident()
    await runner._session_has_compression_in_flight("k")
    assert "thread" in sink, "underlying db.get_compression_lock_holder was not called"
    assert sink["thread"] != loop_thread, (
        "DB call still on event loop thread — #5 NOT fixed (to_thread not applied)"
    )


@pytest.mark.asyncio
async def test_persistent_lock_read_error_holds_only_for_the_lease_window(monkeypatch, caplog):
    """An unreadable lock state is treated as held, but only for the compression lease TTL.

    A real compressor refreshes its lease or loses it within that window. Holding past it turned
    a persistent state.db read error into a silent stall (the ingress wait polls this at 10 Hz
    with no bound), with one warning per poll. Past the window the session proceeds, logging once.
    """
    import logging
    import sqlite3
    from types import SimpleNamespace

    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr("gateway.run_busy.time", SimpleNamespace(monotonic=lambda: clock.now))
    runner = _make_runner(holder_value=None)
    runner._session_db._db.get_compression_lock_holder = MagicMock(
        side_effect=sqlite3.OperationalError("disk I/O error"))

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        assert await runner._session_has_compression_in_flight("k") is True
        clock.now += 60
        assert await runner._session_has_compression_in_flight("k") is True
        clock.now += 300
        assert await runner._session_has_compression_in_flight("k") is False
        assert await runner._session_has_compression_in_flight("k") is False
    assert len([r for r in caplog.records if "Compression in-flight check" in r.getMessage()]) == 2

    # A successful read ends the episode, so a later error is fail-closed again.
    runner._session_db._db.get_compression_lock_holder = MagicMock(return_value=None)
    assert await runner._session_has_compression_in_flight("k") is False
    runner._session_db._db.get_compression_lock_holder = MagicMock(
        side_effect=sqlite3.OperationalError("database is locked"))
    assert await runner._session_has_compression_in_flight("k") is True
