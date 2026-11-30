"""#5 regression: _session_has_compression_in_flight must offload both blocking sources to thread pool."""
import threading
from types import SimpleNamespace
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

    coordination = MagicMock()
    if record_thread and thread_sink is not None:
        def _holder(*, session_id):
            thread_sink["thread"] = threading.get_ident()
            return holder_value
        coordination.get_compression_lock_holder = _holder
    else:
        coordination.get_compression_lock_holder = MagicMock(return_value=holder_value)

    # The runner's storage handle is borrowed from its session store.
    store.persistence = SimpleNamespace(coordination=coordination)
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


def _clock(monkeypatch):
    from types import SimpleNamespace
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr("gateway.compression_probe.monotonic", lambda: clock.now)
    return clock


async def _poll_for(runner, clock, seconds, step=10.0):
    """Re-probe the way the ingress wait does: continuously, never pausing for an episode gap."""
    results = []
    for _ in range(int(seconds / step)):
        clock.now += step
        results.append(await runner._session_has_compression_in_flight("k"))
    return results


def _probe_warnings(caplog):
    return [r for r in caplog.records if "Compression in-flight check" in r.getMessage()]


@pytest.mark.asyncio
async def test_persistent_lock_read_error_holds_only_for_the_lease_window(monkeypatch, caplog):
    """Unreadable lock state is treated as held, but a continuous outage only for one lease TTL.

    Holding forever turned a persistent state.db read error into a silent stall (the ingress wait
    polls this at 10 Hz with no bound), with one warning per poll. Past the window the session
    proceeds, logging once when the episode starts and once when it gives up.
    """
    import logging
    import sqlite3
    from gateway.compression_probe import UNREADABLE_LOCK_HOLD_S

    clock = _clock(monkeypatch)
    runner = _make_runner(holder_value=None)
    runner.session_store.persistence.coordination.get_compression_lock_holder = MagicMock(
        side_effect=sqlite3.OperationalError("disk I/O error"))

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        assert await runner._session_has_compression_in_flight("k") is True
        held = await _poll_for(runner, clock, UNREADABLE_LOCK_HOLD_S - 10)
        released = await _poll_for(runner, clock, 30)
    assert all(held) and released == [False, False, False]
    assert len(_probe_warnings(caplog)) == 2

    # A successful read ends the episode, so a later error is fail-closed again.
    runner.session_store.persistence.coordination.get_compression_lock_holder = MagicMock(return_value=None)
    assert await runner._session_has_compression_in_flight("k") is False
    runner.session_store.persistence.coordination.get_compression_lock_holder = MagicMock(
        side_effect=sqlite3.OperationalError("database is locked"))
    assert await runner._session_has_compression_in_flight("k") is True


@pytest.mark.asyncio
async def test_an_old_single_error_does_not_shorten_a_later_episode(monkeypatch, caplog):
    """Most callers probe once, so an error is often never followed by a successful read. An
    unrelated error much later is a new episode: fail closed, logged as a new start."""
    import logging
    import sqlite3

    clock = _clock(monkeypatch)
    runner = _make_runner(holder_value=None)
    runner.session_store.persistence.coordination.get_compression_lock_holder = MagicMock(
        side_effect=sqlite3.OperationalError("database is locked"))
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        assert await runner._session_has_compression_in_flight("k") is True
        clock.now += 3600
        assert await runner._session_has_compression_in_flight("k") is True
        clock.now += 1
        assert await runner._session_has_compression_in_flight("k") is True
    assert ["treating compression as active" in r.getMessage() for r in _probe_warnings(caplog)] == [True, True]


@pytest.mark.asyncio
async def test_persistent_session_lookup_error_is_bounded_the_same_way(monkeypatch):
    """The session-id lookup is the other read that fails closed; it shares the bounded episode."""
    clock = _clock(monkeypatch)
    runner = _make_runner(holder_value=None)
    runner.session_store._ensure_loaded_locked = MagicMock(
        side_effect=RuntimeError("routing index temporarily unavailable"))
    from gateway.compression_probe import UNREADABLE_LOCK_HOLD_S

    assert await runner._session_has_compression_in_flight("k") is True
    assert all(await _poll_for(runner, clock, UNREADABLE_LOCK_HOLD_S - 10))
    assert await _poll_for(runner, clock, 20) == [False, False]
