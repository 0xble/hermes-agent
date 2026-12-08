"""Tests for #60432: the gateway shutdown drain was structurally blind to
in-flight cron work. Cron jobs run through cron/scheduler.py's own thread
pool, entirely outside ``GatewayRunner._running_agents`` -- the dict every
other active-work check on this class reads. A shutdown (``/update``,
``/restart``, SIGUSR1 -- they all funnel through the same ``stop()``) could
report ``active_at_start=0`` and immediately kill tool subprocesses while a
cron job's terminal command was still running.

These tests cover the gateway side of the fix:
  - _active_cron_job_count() reads cron.scheduler's in-flight job set
  - _drain_active_agents() waits for cron work the same way it already
    waits for chat sessions
  - the final tool-subprocess kill marks any still-in-flight cron job
    interrupted

See tests/cron/test_shutdown_interrupt.py for the cron-side primitives
this relies on (get_running_job_ids, mark_running_jobs_interrupted).
"""

import asyncio
from unittest.mock import patch

import pytest

from tests.gateway.restart_test_helpers import make_restart_runner
from browser import session_lifecycle as bt_lifecycle


@pytest.fixture(autouse=True)
def _reset_cron_running_set():
    import cron.scheduler as sched

    sched._running_job_ids.clear()
    sched._running_fire_owners.clear()
    sched._interrupted_job_ids.clear()
    sched._restart_safe_waiter_job_ids.clear()
    sched._restart_safe_external_worker_job_ids.clear()
    sched._external_worker_modes.clear()
    yield
    sched._running_job_ids.clear()
    sched._running_fire_owners.clear()
    sched._interrupted_job_ids.clear()
    sched._restart_safe_waiter_job_ids.clear()
    sched._restart_safe_external_worker_job_ids.clear()
    sched._external_worker_modes.clear()


def _make_async_noop():
    async def _noop(*args, **kwargs):
        return None

    return _noop




class TestDrainWaitsForCronWork:

    @pytest.mark.asyncio
    async def test_drain_waits_for_in_flight_cron_job(self):
        """Before this fix, a cron-only workload made active_at_start=0
        and the drain returned instantly -- this is the exact repro from
        the issue (a `sleep 1800` cron job in flight during /update)."""
        import cron.scheduler as sched

        runner, _adapter = make_restart_runner()
        sched._running_job_ids.add(sched._inflight_key("job-1"))

        async def finish_job():
            await asyncio.sleep(0.12)
            sched._running_job_ids.discard(sched._inflight_key("job-1"))

        task = asyncio.create_task(finish_job())
        _snapshot, timed_out = await runner._drain_active_agents(2.0)
        await task

        assert timed_out is False, (
            "drain must wait for the cron job to finish, not report "
            "active_at_start=0 and return instantly"
        )


class TestKillToolSubprocessesMarksCronInterrupted:
    @pytest.mark.asyncio
    async def test_in_flight_cron_job_marked_interrupted_on_forced_kill(self, monkeypatch):
        import cron.scheduler as sched
        import terminal_backends.process_registry as _pr
        import tools.terminal_tool as _tt
        from terminal_backends import lifecycle as terminal_tool_lifecycle

        runner, adapter = make_restart_runner()
        runner._restart_drain_timeout = 0.01  # force the timeout path
        runner._cron_drain_timeout = 0.01  # ...past the cron floor too (#82161)
        runner._restart_shutdown_bound = lambda: 0.05
        adapter.disconnect = _make_async_noop()

        sched._running_job_ids.add(sched._inflight_key("job-1"))
        sched._running_fire_owners[sched._inflight_key("job-1")] = {
            object(): ("owner-1", sched._get_hermes_home().resolve())
        }

        def _blocking_kill_all(task_id=None, **kwargs):
            kwargs["stop_event"].wait(30)
            return 1

        monkeypatch.setattr(_pr.process_registry, "kill_all", _blocking_kill_all)
        monkeypatch.setattr(_tt, "cleanup_all_environments", lambda: None)
        monkeypatch.setattr(terminal_tool_lifecycle, "cleanup_all_environments", lambda: None)
        monkeypatch.setattr(bt_lifecycle, "cleanup_all_browsers", lambda: None)

        marked_calls = []
        real_mark = sched.mark_running_jobs_interrupted

        def _spy(reason):
            result = real_mark(reason)
            marked_calls.append((reason, result))
            return result

        monkeypatch.setattr(sched, "mark_running_jobs_interrupted", _spy)

        with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"), \
             patch("cron.scheduler.mark_job_run"):
            await runner.stop()

        assert marked_calls, "mark_running_jobs_interrupted was never called during shutdown"
        assert any(result == ["job-1"] for _reason, result in marked_calls)
        for reason, _result in marked_calls:
            assert "stopped before finishing" in reason
            for cause in ("restart", "shutdown", "killed"):
                assert cause not in reason.lower()



def test_degraded_external_worker_remains_active_during_shutdown():
    """External does not imply restart-safe: degraded workers stay in the drain set."""
    import cron.scheduler as sched

    key = sched._inflight_key("degraded-worker")
    with sched._running_lock:
        sched._running_job_ids.add(key)
        sched._running_worker_pids[key] = 4321
    try:
        assert sched.get_running_job_ids() == frozenset({"degraded-worker"})
        assert sched.get_running_job_details() == [
            {"job_id": "degraded-worker", "elapsed_s": None, "worker_pid": 4321,
             "restart_safe": False}
        ]
    finally:
        with sched._running_lock:
            sched._running_job_ids.discard(key)
            sched._running_worker_pids.pop(key, None)


def test_acknowledged_restart_safe_worker_remains_in_ids_and_details():
    import cron.scheduler as sched

    key = sched._inflight_key("restart-safe")
    with sched._running_lock:
        sched._running_job_ids.add(key)
        # The production acknowledgement path registers both sets together.
        sched._restart_safe_waiter_job_ids.add(key)
        sched._restart_safe_external_worker_job_ids.add(key)
        sched._running_worker_pids[key] = 4321
    try:
        assert sched.get_running_job_ids() == frozenset({"restart-safe"})
        assert sched.get_running_job_details() == [
            {"job_id": "restart-safe", "elapsed_s": None, "worker_pid": 4321,
             "restart_safe": False}
        ]
    finally:
        with sched._running_lock:
            sched._running_job_ids.discard(key)
            sched._restart_safe_waiter_job_ids.discard(key)
            sched._restart_safe_external_worker_job_ids.discard(key)
            sched._running_worker_pids.pop(key, None)
