"""Regression: a closed managed worker or a stuck API listener must not abort or stall shutdown settlement."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from gateway import run_runtime


class _ClosedWorker:
    """An adopted managed worker whose process already exited (ManagedWorker.control raises once closed)."""
    def __init__(self):
        self.closed = threading.Event()
        self.closed.set()
        self.stop = threading.Event()

    def control(self, frame):
        from persistence.core.errors import AuthorityRefusal
        raise AuthorityRefusal('managed_worker_lost')

    def interrupt(self):
        self.control({'type': 'stop'})


def test_stop_authority_turns_skips_adopted_worker_that_already_closed():
    worker = _ClosedWorker()
    live = SimpleNamespace(event_stream=SimpleNamespace(execution={'execution_generation': 3}), route='r')
    authority = SimpleNamespace(
        sessions={'s': live}, adopted={'s': (3, worker)}, pending_stops={}, _managed_workers={},
        runner=SimpleNamespace(_running_agents={}))
    assert run_runtime.stop_authority_turns(authority, in_process=True) == 0
    assert authority.pending_stops == {}


@pytest.mark.asyncio
async def test_settle_cancels_api_listener_that_never_completes():
    async def listener():
        await asyncio.Event().wait()

    task = asyncio.create_task(listener())
    server = SimpleNamespace(should_exit=False)
    authority = SimpleNamespace(sessions={})
    runner = SimpleNamespace(session_authority=authority, session_api=SimpleNamespace(server=server, task=task))
    authority.runner = runner
    loop = asyncio.get_running_loop()
    start = loop.time()
    await asyncio.wait_for(
        run_runtime.settle_gateway_runtime(runner, budget=run_runtime.STOP_TAIL_RESERVE_SECONDS), 10)
    assert loop.time() - start < 2
    assert server.should_exit and task.cancelled()


class _HangingScheduler:
    async def close(self):
        await asyncio.Event().wait()


def _replay_scheduler():
    from gateway.replay_scheduler import ReplayScheduler
    scheduler = ReplayScheduler.__new__(ReplayScheduler)
    scheduler.close = _HangingScheduler().close
    return scheduler


@pytest.mark.asyncio
async def test_replay_close_bounded_returns_when_close_hangs():
    loop = asyncio.get_running_loop()
    start = loop.time()
    await asyncio.wait_for(_replay_scheduler().close_bounded(limit=0.05), 5)
    assert loop.time() - start < 2


@pytest.mark.asyncio
async def test_finalize_reaches_adapter_teardown_when_replay_close_hangs_and_task_is_cancelled(monkeypatch):
    from gateway import run_shutdown

    started = asyncio.Event()
    scheduler = _replay_scheduler()
    hang = scheduler.close

    async def signalling_close():
        started.set()
        await hang()

    scheduler.close = signalling_close
    stop_event = threading.Event()
    calls = []

    def persist(_runner):
        calls.append(1)
        if len(calls) == 2:  # second spool runs only after the scheduler step returned
            stop_event.set()

    monkeypatch.setattr(run_shutdown, '_persist_shutdown_pending_messages', persist)
    runner = SimpleNamespace(
        _replay_scheduler=scheduler, _restart_requested=False, _restart_detached=False,
        adapters={}, _profile_adapters={})
    ctx = SimpleNamespace(active_agents={}, timed_out=False)
    task = asyncio.ensure_future(run_shutdown.GatewayShutdownMixin._stop_finalize_agents_and_adapters(
        runner, ctx, stop_event=stop_event))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()  # the bounded restart cancels finalize before the scheduler limit elapses
    await asyncio.wait_for(task, 5)
    assert len(calls) == 2
