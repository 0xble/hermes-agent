"""The embedded kanban dispatcher keeps its cadence when the loop's default pool is saturated.

The default executor is shared with turn housekeeping, which can park every worker on the
state.db writer mutex. A dispatcher hop queued there waited minutes, so exited workers piled
up unreaped. The dispatcher owns its own worker and ticks at a fixed rate.
"""

from __future__ import annotations

import asyncio
import itertools
import concurrent.futures
import subprocess
import sys
import threading
import time

import pytest

from gateway.run import GatewayRunner


def _runner_with_fake_dispatcher(monkeypatch, *, interval: float, ticks: list[float], stop_after: int):
    import hermes_cli.config as _cfg_mod
    import hermes_cli.kanban_db as _kb
    from gateway import kanban_watchers

    runner = object.__new__(GatewayRunner)
    runner._running = True
    monkeypatch.setattr(_cfg_mod, "load_config", lambda: {"kanban": {"dispatch_interval_seconds": interval}})
    monkeypatch.setattr(_kb, "list_boards", lambda include_archived=False: [{"slug": _kb.DEFAULT_BOARD}])

    def _tick_once(self):
        ticks.append(time.monotonic())
        if len(ticks) >= stop_after:
            runner._running = False
        return []

    monkeypatch.setattr(kanban_watchers._KanbanDispatcher, "tick_once", _tick_once)
    monkeypatch.setattr(kanban_watchers, "_kanban_dispatch_allowed", lambda: True)
    monkeypatch.setattr(kanban_watchers, "_resolve_auto_decompose_settings", lambda _load: (False, 0))
    return runner


def test_dispatcher_ticks_while_default_executor_is_saturated(monkeypatch):
    ticks: list[float] = []
    runner = _runner_with_fake_dispatcher(monkeypatch, interval=1, ticks=ticks, stop_after=2)
    release = threading.Event()

    async def _scenario():
        loop = asyncio.get_running_loop()
        # A tiny default pool with every worker blocked, as when turn housekeeping
        # queues on the state.db writer mutex.
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=2))
        blockers = [loop.run_in_executor(None, release.wait) for _ in range(4)]
        real_sleep = asyncio.sleep

        async def _no_boot_delay(delay, *a, **k):
            await real_sleep(0 if delay == 5 else delay, *a, **k)

        monkeypatch.setattr("gateway.kanban_watchers.asyncio.sleep", _no_boot_delay)
        try:
            await asyncio.wait_for(runner._kanban_dispatcher_watcher(), timeout=10)
        finally:
            release.set()
            await asyncio.gather(*blockers)

    asyncio.run(_scenario())
    assert len(ticks) == 2


def test_dispatcher_tick_duration_counts_toward_interval(monkeypatch):
    """A tick that takes most of the interval is followed by the next one on schedule, not a full
    interval later (fixed rate, not fixed delay)."""
    ticks: list[float] = []
    runner = _runner_with_fake_dispatcher(monkeypatch, interval=2, ticks=ticks, stop_after=3)
    from gateway import kanban_watchers

    slow_tick = kanban_watchers._KanbanDispatcher.tick_once

    def _slow(self):
        result = slow_tick(self)
        time.sleep(1.5)  # health: allow HX013 -- the slow tick IS the behaviour under test
        return result

    monkeypatch.setattr(kanban_watchers._KanbanDispatcher, "tick_once", _slow)

    async def _scenario():
        real_sleep = asyncio.sleep

        async def _no_boot_delay(delay, *a, **k):
            await real_sleep(0 if delay == 5 else delay, *a, **k)

        monkeypatch.setattr("gateway.kanban_watchers.asyncio.sleep", _no_boot_delay)
        await asyncio.wait_for(runner._kanban_dispatcher_watcher(), timeout=20)

    asyncio.run(_scenario())
    gaps = [b - a for a, b in itertools.pairwise(ticks)]
    # Fixed delay would give 1.5 + 2 = 3.5 s between tick starts.
    assert all(gap < 3.0 for gap in gaps), gaps


@pytest.mark.platforms("posix")
def test_pid_alive_reports_unreaped_worker_dead():
    from hermes_cli.kanban_db_dispatch import _pid_alive

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        deadline = time.monotonic() + 10
        while _pid_alive(proc.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _pid_alive(proc.pid), "an exited, unreaped worker must not count as alive"
    finally:
        proc.wait()
