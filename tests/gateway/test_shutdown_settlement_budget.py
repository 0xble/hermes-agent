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
        from hermes_state_runtime import RuntimeStoreError
        raise RuntimeStoreError('managed_worker_lost')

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
