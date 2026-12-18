"""Gateway shutdown must not run process teardown on the event loop (#116327).

``ProcessRegistry.kill_all()`` is synchronous and blocking (per-target
``kill_process`` does disk I/O via ``_write_checkpoint`` and may spawn
``subprocess.run`` up to 15 s via ``_stop_systemd_unit``). Driving it inline
from ``_stop_interrupt_remaining_work`` monopolizes the asyncio loop. These
tests pin the invariant: the kill sweep runs off-loop, in phase order.
"""

import asyncio
import os
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.run_shutdown import GatewayShutdownMixin
from tests.gateway.restart_test_helpers import make_restart_runner


def _make_phase_runner(monkeypatch, events):
    runner, _adapter = make_restart_runner()
    runner._restart_drain_timeout = 0.01

    loop_thread = threading.current_thread()

    def _fake_kill_all(task_id=None, **kwargs):
        # kwargs carry kill_all's keyword-only args (source, consume_output);
        # the shutdown sweep passes source="gateway_shutdown" so a
        # persist_on_release job (#41225) is still reached on host exit.
        assert kwargs.get("source") == "gateway_shutdown", kwargs
        events.append(("kill_all", threading.current_thread()))
        return 2

    import terminal_backends.process_registry as _pr

    monkeypatch.setattr(_pr.process_registry, "kill_all", _fake_kill_all)
    monkeypatch.setattr(
        "cron.scheduler.mark_running_jobs_interrupted", lambda *a, **k: []
    )
    monkeypatch.setattr("agent.subagents.background.interrupt_all", lambda *a, **k: 0)
    monkeypatch.setattr(
        "terminal_backends.lifecycle.cleanup_all_environments",
        lambda: events.append(("cleanup_envs", threading.current_thread())),
    )
    monkeypatch.setattr(
        "browser.session_lifecycle.cleanup_all_browsers",
        lambda: events.append(("cleanup_browsers", threading.current_thread())),
    )
    return runner, loop_thread


def _make_ctx():
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
    ctx.started_at = time.monotonic()
    return ctx


@pytest.mark.asyncio
async def test_post_interrupt_kill_runs_off_event_loop(monkeypatch):
    """kill_all must execute on a worker thread, not the loop thread (#116327)."""
    events: list = []
    runner, loop_thread = _make_phase_runner(monkeypatch, events)

    await runner._stop_interrupt_remaining_work(_make_ctx())

    kill_threads = [t for name, t in events if name == "kill_all"]
    assert kill_threads, f"expected kill_all to run, got events: {events}"
    for t in kill_threads:
        assert t is not loop_thread, (
            "kill_all ran on the event-loop thread; it must be offloaded "
            "via asyncio.to_thread (#116327)"
        )


@pytest.mark.asyncio
async def test_graceful_kill_uses_parent_first_registry_path(monkeypatch):
    """An unbounded stop must not opt the registry into the bounded sweep."""
    import terminal_backends.process_registry as _pr

    observed = {}

    def _fake_kill_all(**kwargs):
        observed.update(kwargs)
        return 1

    monkeypatch.setattr(_pr.process_registry, "kill_all", _fake_kill_all)

    assert await GatewayShutdownMixin._stop_kill_tool_subprocesses_off_loop("graceful") == []
    assert "deadline" not in observed
    assert "stop_event" not in observed


def test_foreground_processes_are_killed_after_shared_deadline(monkeypatch):
    """The fast foreground-process sweep is unconditional after kill_all expires."""
    events = []
    _runner, _loop_thread = _make_phase_runner(monkeypatch, events)
    import terminal_backends.environment_foreground as _base

    monkeypatch.setattr(_base, "kill_live_foreground_processes", lambda **_kw: events.append(("foreground", None)))
    stop_event = threading.Event()
    stop_event.set()

    GatewayShutdownMixin._stop_kill_tool_subprocesses(
        "expired", deadline=time.monotonic() - 1.0, stop_event=stop_event,
    )

    assert [name for name, _thread in events] == ["foreground"]


@pytest.mark.asyncio
async def test_mark_running_cron_jobs_runs_off_event_loop(monkeypatch):
    """The cron jobs-store write must not block the shutdown event loop."""
    events = []
    runner, loop_thread = _make_phase_runner(monkeypatch, events)

    monkeypatch.setattr(
        "cron.scheduler.mark_running_jobs_interrupted",
        lambda *args, **kwargs: events.append(("mark_cron", threading.current_thread())) or [],
    )
    await runner._stop_interrupt_remaining_work(_make_ctx())

    mark_threads = [thread for name, thread in events if name == "mark_cron"]
    assert mark_threads
    assert all(thread is not loop_thread for thread in mark_threads)


@pytest.mark.asyncio
async def test_restart_mark_running_cron_jobs_is_bounded(monkeypatch):
    """A held cron fire fence cannot consume the whole bounded restart handoff."""
    events: list = []
    runner, _loop_thread = _make_phase_runner(monkeypatch, events)
    runner._restart_requested = True
    runner._restart_shutdown_bound = lambda: 0.05

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def _blocked_mark(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=5)
        finished.set()
        return ["late-job"]

    monkeypatch.setattr("cron.scheduler.mark_running_jobs_interrupted", _blocked_mark)

    started = time.monotonic()
    await runner._stop_interrupt_remaining_work(_make_ctx())
    elapsed = time.monotonic() - started

    try:
        assert entered.wait(timeout=0.2)
        assert elapsed < 0.5
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(timeout=1)


@pytest.mark.asyncio
async def test_nonrestart_mark_running_cron_jobs_is_bounded(monkeypatch):
    """The initial cron mark has its own bound, independent of the graceful tool sweep."""
    events: list = []
    runner, _loop_thread = _make_phase_runner(monkeypatch, events)
    runner._restart_requested = False
    runner._stop_requested_by_signal = False
    runner._signal_initiated_shutdown = True
    runner._signal_interrupt_grace_timeout = 0.0
    bound = 0.1
    runner._restart_shutdown_bound = lambda: bound

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def _blocked_mark(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=8)
        finished.set()
        return ["late-job"]

    monkeypatch.setattr("cron.scheduler.mark_running_jobs_interrupted", _blocked_mark)
    monkeypatch.setattr(
        "gateway.run.GatewayRunner._stop_kill_tool_subprocesses_off_loop",
        staticmethod(AsyncMock(return_value=[])),
    )
    started = time.monotonic()
    operation = asyncio.create_task(runner._stop_interrupt_remaining_work(_make_ctx()))
    # Isolate the initial marker's bound from the ordinary unbounded tool sweep.
    done, _pending = await asyncio.wait({operation}, timeout=bound + 2.0)
    elapsed = time.monotonic() - started

    try:
        assert operation in done
        assert bound / 2 <= elapsed < bound + 2.0
        assert entered.wait(timeout=0.2)
        assert not finished.is_set()
    finally:
        release.set()
        await asyncio.wait({operation}, timeout=0.5)
        assert finished.wait(timeout=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_requested", [False, True])
async def test_held_cron_mark_reserves_time_for_bounded_tool_sweep(monkeypatch, restart_requested):
    runner, _ = _make_phase_runner(monkeypatch, [])
    runner._restart_requested = restart_requested
    runner._stop_requested_by_signal = True
    bound = 0.1
    runner._restart_shutdown_bound = lambda: bound
    release = threading.Event()
    finished = threading.Event()
    observed = []

    def mark(*_args, **_kwargs):
        try:
            release.wait(5)
            return ["late-job"]
        finally:
            finished.set()

    async def sweep(phase, *, timeout=None, restart=False):
        observed.append((phase, timeout, restart))
        # A held fire fence must leave the sweep enough budget to run, not detach immediately.
        assert timeout is not None and bound / 4 < timeout <= bound
        release.set()
        return []

    monkeypatch.setattr("cron.scheduler.mark_running_jobs_interrupted", mark)
    monkeypatch.setattr(
        "gateway.run.GatewayRunner._stop_kill_tool_subprocesses_off_loop", staticmethod(sweep),
    )
    try:
        await runner._stop_interrupt_remaining_work(_make_ctx())
        assert len(observed) == 1
        assert observed[0][0] == "post-interrupt"
        assert observed[0][2] is restart_requested
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_requested", [False, True])
async def test_post_interrupt_sweep_is_bounded_only_for_restart(
    monkeypatch, restart_requested
):
    """Only restart cleanup opts the post-interrupt registry sweep into hard-kill mode."""
    events: list = []
    runner, _loop_thread = _make_phase_runner(monkeypatch, events)
    runner._restart_requested = restart_requested
    runner._restart_shutdown_bound = lambda: 1.0
    observed = []

    async def _fake_sweep(phase, *, timeout=None, restart=False):
        observed.append((phase, timeout))
        return []

    monkeypatch.setattr(
        "gateway.run.GatewayRunner._stop_kill_tool_subprocesses_off_loop",
        staticmethod(_fake_sweep),
    )

    await runner._stop_interrupt_remaining_work(_make_ctx())

    assert len(observed) == 1
    assert observed[0][0] == "post-interrupt"
    if restart_requested:
        assert 0 < observed[0][1] <= 1.0
    else:
        assert observed[0][1] is None


def _first_caller_wins_mark(job_id, first_called):
    """Model mark_job_run(expected_fire_owner=...): only the first marker claims the job."""
    lock = threading.Lock()
    claimed = []

    def _mark(*_args, **_kwargs):
        with lock:
            first = not claimed
            claimed.append(threading.current_thread().name)
        first_called.set()
        if not first:
            return []
        time.sleep(0.05)  # the jobs-store write
        return [job_id]

    return _mark


def _stuck_agent_runner(monkeypatch, events):
    runner, _loop_thread = _make_phase_runner(monkeypatch, events)
    runner._restart_requested = False
    # The interrupted agent never unwinds, so it outlives the post-interrupt grace.
    runner._running_agents = {"stuck-session": MagicMock()}
    runner._post_interrupt_grace_timeout = lambda: 0.05
    monkeypatch.setattr(
        GatewayShutdownMixin, "_mark_running_sessions_resume_pending", AsyncMock(return_value=[]),
    )
    runner._notify_interrupted_cron_jobs = AsyncMock(return_value=1)
    return runner


@pytest.mark.asyncio
async def test_nonrestart_cron_notice_survives_agent_outliving_grace(monkeypatch):
    """A stuck agent past grace must not zero the mark wait and drop the #82232 notice."""
    events: list = []
    runner = _stuck_agent_runner(monkeypatch, events)
    first_called = threading.Event()
    monkeypatch.setattr(
        "cron.scheduler.mark_running_jobs_interrupted", _first_caller_wins_mark("job-1", first_called),
    )
    import terminal_backends.process_registry as _pr

    def _kill_all(**_kwargs):
        # Production order: the detached post-interrupt mark starts before the sweep's own mark.
        first_called.wait(timeout=1)
        return 0

    monkeypatch.setattr(_pr.process_registry, "kill_all", _kill_all)

    await runner._stop_interrupt_remaining_work(_make_ctx())

    runner._notify_interrupted_cron_jobs.assert_awaited_once()
    assert runner._notify_interrupted_cron_jobs.await_args.args[0] == ["job-1"]


@pytest.mark.asyncio
async def test_nonrestart_late_detached_mark_is_merged_before_notice(monkeypatch):
    """A mark finishing after its bound but during the sweep still reaches the notice."""
    events: list = []
    runner = _stuck_agent_runner(monkeypatch, events)
    first_called = threading.Event()
    lock = threading.Lock()
    claimed = []

    def _slow_first_mark(*_args, **_kwargs):
        with lock:
            first = not claimed
            claimed.append(True)
        first_called.set()
        if not first:
            return []
        time.sleep(0.8)  # held fire fence: longer than the non-restart mark bound
        return ["job-late"]

    monkeypatch.setattr("cron.scheduler.mark_running_jobs_interrupted", _slow_first_mark)
    import terminal_backends.process_registry as _pr

    def _kill_all(**_kwargs):
        first_called.wait(timeout=1)
        time.sleep(0.6)  # the sweep outlasts the detached mark
        return 0

    monkeypatch.setattr(_pr.process_registry, "kill_all", _kill_all)

    await runner._stop_interrupt_remaining_work(_make_ctx())

    runner._notify_interrupted_cron_jobs.assert_awaited_once()
    assert runner._notify_interrupted_cron_jobs.await_args.args[0] == ["job-late"]


def test_graceful_sweep_keeps_term_wait_kill_for_foreground_processes(monkeypatch):
    """An ordinary (unbounded) stop must not SIGKILL foreground trees without SIGTERM."""
    events = []
    _make_phase_runner(monkeypatch, events)
    import terminal_backends.environment_foreground as _base

    calls = []
    monkeypatch.setattr(_base, "kill_live_foreground_processes", lambda **kw: calls.append(kw) or 0)

    GatewayShutdownMixin._stop_kill_tool_subprocesses("final-cleanup")

    assert calls == [{}]


@pytest.mark.parametrize("bound", ["deadline", "stop_event"])
def test_bounded_sweep_hard_kills_foreground_processes(monkeypatch, bound):
    """The bounded restart sweep keeps the non-blocking hard foreground kill."""
    events = []
    _make_phase_runner(monkeypatch, events)
    import terminal_backends.environment_foreground as _base

    calls = []
    monkeypatch.setattr(_base, "kill_live_foreground_processes", lambda **kw: calls.append(kw) or 0)
    kwargs = (
        {"deadline": time.monotonic() + 5.0} if bound == "deadline"
        else {"stop_event": threading.Event()}
    )

    GatewayShutdownMixin._stop_kill_tool_subprocesses("post-interrupt", **kwargs)

    assert calls == [{"now": True}]


@pytest.mark.asyncio
async def test_interrupt_phase_captures_agent_admitted_after_drain_snapshot(monkeypatch):
    """Late admission is finalized/flushed instead of being cleared as unowned state."""
    events: list = []
    runner, _loop_thread = _make_phase_runner(monkeypatch, events)
    runner._restart_requested = False
    runner._post_interrupt_grace_timeout = lambda: 0.0
    late_agent = MagicMock()
    runner._running_agents = {"late-session": late_agent}
    monkeypatch.setattr(
        GatewayShutdownMixin,
        "_mark_running_sessions_resume_pending",
        AsyncMock(return_value=[]),
    )
    ctx = _make_ctx()
    ctx.active_agents = {}

    await runner._stop_interrupt_remaining_work(ctx)

    assert ctx.active_agents["late-session"] is late_agent


@pytest.mark.asyncio
async def test_post_interrupt_kill_preserves_phase_order(monkeypatch):
    """Offloading must not reorder the teardown sequence within the phase."""
    events: list = []
    runner, _loop_thread = _make_phase_runner(monkeypatch, events)

    await runner._stop_interrupt_remaining_work(_make_ctx())

    names = [name for name, _t in events]
    assert "kill_all" in names
    assert names.index("kill_all") < names.index("cleanup_envs")
    assert names.index("cleanup_envs") < names.index("cleanup_browsers")
    # The loop must still be responsive while the sweep runs: a callback
    # scheduled during teardown fires without waiting for the phase.
    probe = asyncio.Event()
    asyncio.get_running_loop().call_soon(probe.set)
    await asyncio.wait_for(probe.wait(), timeout=5)


@pytest.mark.asyncio
async def test_blocking_kill_sweep_is_detached_without_late_registry_cleanup(monkeypatch):
    """A stuck kill worker cannot hold restart or mutate the registry after its deadline."""
    events: list[tuple[str, float]] = []
    runner, _loop_thread = _make_phase_runner(monkeypatch, events)
    import terminal_backends.process_registry as _pr

    def _blocking_kill_all(**kwargs):
        deadline = kwargs["deadline"]
        stop_event = kwargs["stop_event"]
        events.append(("kill_started", time.monotonic()))
        # Model a kill_all implementation blocked in registry/systemd I/O. It is
        # cooperative at the shutdown boundary, so no later target/checkpoint can run.
        while time.monotonic() < deadline + 30:
            if stop_event.is_set():
                events.append(("kill_stopped", time.monotonic()))
                return 0
            time.sleep(0.01)
        events.append(("late_kill", time.monotonic()))
        return 0

    monkeypatch.setattr(_pr.process_registry, "kill_all", _blocking_kill_all)
    started = time.monotonic()
    await runner._stop_kill_tool_subprocesses_off_loop("post-interrupt", timeout=0.1)
    elapsed = time.monotonic() - started
    await asyncio.sleep(0.2)  # let the detached worker observe stop_event

    assert elapsed < 0.5
    assert [name for name, _when in events] == ["kill_started", "kill_stopped"]


@pytest.mark.skipif(os.name == "nt", reason="uses POSIX sleep")
def test_real_kill_all_stop_event_kills_spawned_process():
    """The sweep's stop_event must not leak into kill_process()."""
    from terminal_backends.process_registry import ProcessRegistry

    registry = ProcessRegistry()
    session = registry.spawn_local("exec sleep 30", task_id="shutdown-test", owner_task_id="shutdown-test")
    try:
        killed = registry.kill_all(
            source="gateway_shutdown",
            deadline=time.monotonic() + 2.0,
            stop_event=threading.Event(),
        )
        assert killed == 1
        assert session.process is not None
        assert session.process.returncode is not None
    finally:
        registry.kill_all(source="test-cleanup")


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="uses POSIX sleep")
async def test_real_shutdown_kill_sweep_kills_spawned_process(monkeypatch):
    """The off-loop shutdown path must exercise the real registry kill path."""
    import terminal_backends.process_registry as _pr
    from terminal_backends.process_registry import ProcessRegistry

    registry = ProcessRegistry()
    session = registry.spawn_local("exec sleep 30", task_id="shutdown-test", owner_task_id="shutdown-test")
    monkeypatch.setattr(_pr, "process_registry", registry)
    monkeypatch.setattr("cron.scheduler.mark_running_jobs_interrupted", lambda *a, **k: [])
    monkeypatch.setattr("agent.subagents.background.interrupt_all", lambda *a, **k: 0)
    monkeypatch.setattr("terminal_backends.lifecycle.cleanup_all_environments", lambda: None)
    monkeypatch.setattr("tools.browser_tool_lifecycle.cleanup_all_browsers", lambda: None)
    try:
        await GatewayShutdownMixin._stop_kill_tool_subprocesses_off_loop("test", timeout=2.0)
        assert session.process is not None
        deadline = time.monotonic() + 6.0
        while session.process.returncode is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert session.process.returncode is not None
    finally:
        registry.kill_all(source="test-cleanup")
