# health: allow FILE_LINES -- file carries upstream v0.23.5 plus retained fork code from the sync; the folder extraction lands as follow-up, not inside the merge
"""Lifecycle-scoped gateway delivery regressions for terminal completions.

The gateway contract here is deliberately narrower than exactly-once: one live
GatewayRunner suppresses concurrent/replayed copies after successful adapter
injection, failed injection remains retryable, and durable async-delegation
state (when available) is acknowledged through its authoritative SQLite API.
"""

import asyncio
import json
import logging
import queue
from collections import OrderedDict
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway import run_notifications
from gateway.config import Platform
from gateway.restart_when_idle import queued_notice_units
from gateway.run import GatewayRunner
from tests.module_clock import install_module_clock
from terminal_backends.process_registry import ProcessRegistry, ProcessSession


class AdmittingHandler(AsyncMock):
    """Fake transport whose successful insertion issues the production receipt."""

    async def _execute_mock_call(self, event, *args, **kwargs):
        result = await super()._execute_mock_call(event, *args, **kwargs)
        event._gateway_accepted = True
        return result


@pytest.fixture(autouse=True)
def isolated_registry(tmp_path, monkeypatch):
    """Any current/future durable compatibility path must stay in tmp state."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    import terminal_backends.process_registry as pr_module

    monkeypatch.setattr(pr_module, "_checkpoint_path", lambda: tmp_path / "processes.json")
    registry = pr_module.ProcessRegistry()
    monkeypatch.setattr(pr_module, "process_registry", registry)
    return registry


def _runner(adapter, *, origins=None):
    runner = object.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = SimpleNamespace(
        _ensure_loaded=lambda: None,
        _entries=origins or {},
    )
    runner._session_source_cache = {}
    runner._completion_delivery_lock = __import__("threading").Lock()
    runner._completion_deliveries_inflight = set()
    runner._completion_deliveries_delivered = OrderedDict()
    runner._completion_delivery_retention = 2048
    runner._background_tasks = set()
    return runner


def _async_event(delegation_id="deleg_duplicate"):
    return {
        "type": "async_delegation",
        "delegation_id": delegation_id,
        "session_key": "agent:main:telegram:dm:12345:678",
        "goal": "Investigate flaky test",
        "status": "completed",
        "summary": "Found it",
        "api_calls": 1,
        "duration_seconds": 12.0,
        "dispatched_at": 1000.0,
        "completed_at": 1012.0,
        # PR #62479 stamps these on gateway-owned events. They must not
        # change the producer identity used for queue replay.
        "origin_profile": "default",
        "origin_hermes_home": "/tmp/hermes-default",
    }


def _completion_event(*, started_at, session_id="proc_reused"):
    return {
        "type": "completion",
        "session_id": session_id,
        "session_key": "agent:main:telegram:dm:123",
        "platform": "telegram",
        "chat_type": "dm",
        "chat_id": "123",
        "started_at": started_at,
        "command": "echo done",
        "exit_code": 0,
        "completion_reason": "exited",
        "output": "done\n",
    }


def _stop_after_sleeps(monkeypatch, runner, count, *, minutes_apart=False):
    """``minutes_apart``: each watcher tick is a minute later, so a refused retry's backoff is due."""
    sleep_calls = 0
    clock = install_module_clock(
        monkeypatch, run_notifications, now=run_notifications.time.monotonic(),
    ) if minutes_apart else None

    async def _bounded_sleep(_delay):
        nonlocal sleep_calls
        sleep_calls += 1
        if clock is not None:
            # A simulated minute between ticks lets the prior delivery finish before the retry.
            delivery = getattr(runner, "_async_delivery_task", None)
            if delivery is not None and delivery is not asyncio.current_task():
                await asyncio.wait_for(asyncio.shield(delivery), timeout=5)
            clock.now += 60
        # These ticks count delivery opportunities. A concurrent orphan sweep can
        # requeue a batch without an attempt. Separate tests exercise that overlap.
        runner._orphan_sweep_finished_at = run_notifications.time.monotonic()
        if sleep_calls >= count:
            runner._running = False

    monkeypatch.setattr(asyncio, "sleep", _bounded_sleep)


def test_restart_counts_completion_during_watcher_handoff(monkeypatch, isolated_registry):
    event = _distinct_async_event("deleg_restart_handoff")
    _persist_pending_completion(event)
    isolated_registry.completion_queue.put(dict(event))
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)
    snapshots = []
    drain = runner._drain_watch_notifications

    async def drain_and_schedule_idle_check(pending):
        await drain(pending)
        # A ready restart poll runs at the watcher's next yield, before the new delivery task.
        asyncio.get_running_loop().call_soon(lambda: snapshots.append(queued_notice_units(runner)))

    monkeypatch.setattr(runner, "_drain_watch_notifications", drain_and_schedule_idle_check)
    asyncio.run(runner._async_delegation_watcher(interval=0))

    assert [[unit["id"] for unit in units] for units in snapshots] == [[event["delegation_id"]]]
    adapter.handle_message.assert_awaited_once()
    assert queued_notice_units(runner) == []


def test_duplicate_async_queue_replay_injects_once(monkeypatch, isolated_registry):
    """Byte-identical queue replays produce one turn in one gateway lifecycle."""
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    isolated.put(dict(_async_event()))
    isolated.put(dict(_async_event()))

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_watcher_keeps_draining_while_orphan_sweep_holds_ledger_lock(
    monkeypatch, isolated_registry,
):
    from agent.subagents import background as async_delegation
    from contextlib import contextmanager
    from tests.waiting import async_wait_until

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    pending = isolated_registry.completion_queue
    events = [_distinct_async_event(f"deleg_while_locked_{i}") for i in range(2)]
    for event in events:
        _persist_pending_completion(event)
        pending.put(dict(event))
    monkeypatch.setenv("HERMES_BACKGROUND_NOTIFICATIONS", "all")
    monkeypatch.setattr(async_delegation, "ORPHAN_SWEEP_INTERVAL_S", 0)

    entered, release = Event(), Event()
    transaction = async_delegation._transaction

    @contextmanager
    def stall_first_sweep(**kwargs):
        with transaction(**kwargs) as conn:
            if not entered.is_set() and async_delegation._DB_LOCK.locked():
                entered.set()
                assert release.wait(15), "test did not release the ledger lock"
            yield conn

    sweeps = []
    sweep = runner._sweep_orphaned_completion_ledgers

    def count_sweeps():
        sweeps.append(None)
        sweep()

    ticks = 0
    drain = runner._drain_watch_notifications

    async def observe_drains(completion_queue):
        nonlocal ticks
        await drain(completion_queue)
        ticks += 1
        if ticks == 1:
            # This event can only be delivered on a later tick, after the watcher saw the durable batch.
            pending.put({"type": "watch_match", "session_id": "proc_ledger_test",
                         "session_key": "agent:main:telegram:dm:123:42", "pattern": "READY"})

    monkeypatch.setattr(async_delegation, "_transaction", stall_first_sweep)
    monkeypatch.setattr(runner, "_sweep_orphaned_completion_ledgers", count_sweeps)
    monkeypatch.setattr(runner, "_drain_watch_notifications", observe_drains)

    watcher = asyncio.create_task(runner._async_delegation_watcher(interval=0.01))
    try:
        await async_wait_until(lambda: entered.is_set(), what="sweep inside the ledger lock")
        await async_wait_until(lambda: ticks >= 3, timeout=5, what="watcher ticks while ledger is locked")
        assert async_delegation._DB_LOCK.locked()
        adapter.handle_message.assert_awaited_once()
        assert 'watch pattern "READY"' in adapter.handle_message.await_args.args[0].text
        # Each tick hands the requeued batch to a fresh delivery task, live until its first step runs;
        # a loaded loop can wake this poll before that step. Only work that STAYS live counts.
        await async_wait_until(lambda: not runner._scale_to_zero_has_live_background_work(),
                               what="no background work left live while the sweep holds the ledger lock")

        watcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watcher
        before_restart = ticks
        watcher = asyncio.create_task(runner._async_delegation_watcher(interval=0.01))
        await async_wait_until(lambda: ticks >= before_restart + 2, what="restarted watcher ticks")
        assert async_delegation._DB_LOCK.locked()
        assert len(sweeps) == 1
        adapter.handle_message.assert_awaited_once()

        monkeypatch.setattr(async_delegation, "ORPHAN_SWEEP_INTERVAL_S", 60)
        release.set()
        await async_wait_until(lambda: adapter.handle_message.await_count == 2, what="durable batch admission")
        runner._running = False
        await asyncio.wait_for(watcher, timeout=5)  # let the acceptance settle both ledger claims
    finally:
        release.set()
        watcher.cancel()
        await asyncio.gather(watcher, *runner._background_tasks, return_exceptions=True)

    assert len(sweeps) == 1
    assert pending.empty()
    delivered = adapter.handle_message.await_args.args[0].text
    for event in events:
        delegation_id = event["delegation_id"]
        assert delegation_id in delivered
        row = async_delegation.get_durable_delegation(delegation_id)
        assert row is not None
        assert (row["delivery_state"], row["delivery_attempts"]) == ("delivered", 1)
        # A fresh runner has no in-memory dedupe; the durable claim itself must reject a replay.
        assert await _runner(adapter)._deliver_async_delegation_group([dict(event)]) is None
    assert adapter.handle_message.await_count == 2



@pytest.mark.asyncio
async def test_watcher_keeps_draining_when_the_ledger_lock_is_taken_between_sweeps(
    monkeypatch, isolated_registry,
):
    """#160366: a stalled file read held the SQLite registry lock after a sweep had finished, so the
    durable claim blocked and every later notice waited for the lock."""
    from agent.subagents import background as async_delegation
    from hermes_cli import sqlite_safe_read
    from tests.waiting import async_wait_until

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    pending = isolated_registry.completion_queue
    event = _distinct_async_event("deleg_between_sweeps")
    _persist_pending_completion(event)
    monkeypatch.setenv("HERMES_BACKGROUND_NOTIFICATIONS", "all")
    monkeypatch.setattr(async_delegation, "ORPHAN_SWEEP_INTERVAL_S", 60)

    def texts():
        return [call.args[0].text for call in adapter.handle_message.await_args_list]

    held, release = Event(), Event()

    def stalled_read():
        with sqlite_safe_read._live_lock:
            held.set()
            release.wait(15)

    holder = Thread(target=stalled_read, daemon=True)
    watcher = asyncio.create_task(runner._async_delegation_watcher(interval=0.01))
    try:
        await async_wait_until(lambda: getattr(runner, "_orphan_sweep_finished_at", None) is not None,
                               what="first orphan sweep finished")
        holder.start()
        assert held.wait(5)
        pending.put(dict(event))
        pending.put({"type": "watch_match", "session_id": "proc_between_sweeps",
                     "session_key": "agent:main:telegram:dm:123:42", "pattern": "READY"})
        await async_wait_until(lambda: any('watch pattern "READY"' in t for t in texts()),
                               what="first notice")
        pending.put({"type": "watch_match", "session_id": "proc_between_sweeps",
                     "session_key": "agent:main:telegram:dm:123:42", "pattern": "LATER"})
        await async_wait_until(lambda: any('watch pattern "LATER"' in t for t in texts()), timeout=5,
                               what="a notice queued while the durable claim is blocked")
        assert not any("deleg_between_sweeps" in t for t in texts())
        assert runner._scale_to_zero_has_live_background_work()  # the blocked batch keeps the gateway awake

        release.set()
        await async_wait_until(lambda: any("deleg_between_sweeps" in t for t in texts()),
                               what="durable completion after the lock is released")
        runner._running = False
        await asyncio.wait_for(watcher, timeout=5)
    finally:
        release.set()
        watcher.cancel()
        await asyncio.gather(watcher, *runner._background_tasks, return_exceptions=True)

    row = async_delegation.get_durable_delegation("deleg_between_sweeps")
    assert (row["delivery_state"], row["delivery_attempts"]) == ("delivered", 1)


@pytest.mark.asyncio
async def test_cancelled_claim_stops_waiting_and_defers_the_late_claim():
    """A cancelled caller does not wait for a ledger claim stuck behind a held lock; the claim that
    lands later is deferred so its row does not sit claimed until the lease expires."""
    from gateway import run_notifications_ledger as ledger
    from tests.waiting import async_wait_until

    started, unblock, settled, daemon = Event(), Event(), [], []
    scope = __import__("contextvars").ContextVar("profile_scope", default="launch")
    scope.set("secondary")

    def blocked_claim():
        daemon.append(__import__("threading").current_thread().daemon)
        started.set()
        unblock.wait(10)
        return "claim-1"

    task = asyncio.create_task(ledger.claim(lambda *op: settled.append((*op, scope.get())), blocked_claim,
                                            "deleg_late"))
    await async_wait_until(started.is_set, what="claim running on the pool")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert settled == []

    unblock.set()
    await async_wait_until(lambda: settled, what="late claim deferred")
    assert settled == [("defer", "deleg_late", "claim-1", "secondary")]  # the claim's profile scope
    assert daemon == [True]  # a wedged op cannot hold process exit open


@pytest.mark.asyncio
async def test_a_second_cancel_still_defers_the_late_claim_once():
    from gateway import run_notifications_ledger as ledger
    from tests.waiting import async_wait_until

    started, unblock, settled = Event(), Event(), []

    def blocked_claim():
        started.set()
        unblock.wait(10)
        return "claim-2"

    task = asyncio.create_task(ledger.claim(lambda *op: settled.append(op), blocked_claim, "deleg_twice"))
    await async_wait_until(started.is_set, what="claim running on the pool")
    task.cancel()
    for _ in range(5):
        await asyncio.sleep(0)  # let the first cancel unwind
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    unblock.set()
    await async_wait_until(lambda: settled, what="late claim deferred")
    await asyncio.sleep(0.1)  # health: allow HX013 -- the absence of a second defer is the behaviour under test
    assert settled == [("defer", "deleg_twice", "claim-2")]  # deferred exactly once




def test_shutdown_keeps_state_db_open_while_a_ledger_op_runs(caplog):
    """A ledger write still on the pool when shutdown reaches the close keeps the SessionDB open,
    as a live executor worker does (#101093)."""
    import time

    from gateway import run_notifications_ledger as ledger
    from gateway.run_shutdown import GatewayShutdownMixin

    started, unblock = Event(), Event()

    def wedged_settle():
        started.set()
        unblock.wait(10)

    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    runner._session_db = MagicMock()
    runner._active_cron_job_count = lambda: 0
    runner._active_api_worker_count = lambda: 0
    ledger._submit_op(wedged_settle)
    assert started.wait(5)
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0, started_at=time.monotonic())
    try:
        with caplog.at_level(logging.WARNING, logger="gateway.run"), \
                patch("gateway.run._EXECUTOR_QUIESCE_TIMEOUT", 0.2):
            GatewayRunner._stop_quiesce_and_close_session_dbs(runner, 3.0, ctx)
    finally:
        unblock.set()

    assert "1 deferred/authority/ledger worker(s) still running" in caplog.text
    runner._session_db.close.assert_not_called()
    assert ledger.quiesce(5) == 0



@pytest.mark.asyncio
async def test_a_batch_off_the_queue_still_counts_as_queued_for_the_orphan_sweep(isolated_registry):
    """From the drain until its delivery ends, a batch is held, so the sweep never re-offers it as lost."""
    from agent.subagents import background as async_delegation
    from gateway import run_notifications_ledger as ledger

    event = _distinct_async_event("deleg_held_batch")
    isolated_registry.completion_queue.put(dict(event))
    queued = lambda: async_delegation._queued_completion_ids(isolated_registry.completion_queue)
    proceed = asyncio.Event()
    runner = SimpleNamespace(_async_notices_in_delivery=[])

    async def blocked_delivery(*_args):
        await proceed.wait()

    from agent.completion_notices.awaiting import take_ready

    batch = take_ready(isolated_registry.completion_queue, 0)
    assert isolated_registry.completion_queue.empty()
    assert queued() == {"deleg_held_batch"}
    with patch.object(ledger, "deliver_async_events", blocked_delivery):
        task = ledger.start_async_delivery(runner, batch, isolated_registry, lambda: 0.0)
        await asyncio.sleep(0)
        assert queued() == {"deleg_held_batch"}
        proceed.set()
        await task
    await asyncio.sleep(0)  # done callbacks
    assert queued() == set()



@pytest.mark.asyncio
async def test_a_ledger_op_cancelled_before_it_runs_leaves_nothing_counted():
    """A queued sweep whose task is cancelled before a worker picks it up is no longer counted, so
    later shutdowns can still close state.db."""
    from gateway import run_notifications_ledger as ledger

    started, unblock = Event(), Event()

    def busy():
        started.set()
        unblock.wait(10)

    ledger._submit_op(busy, ledger._SWEEP_POOL)
    assert started.wait(5)
    runner = SimpleNamespace(_sweep_orphaned_completion_ledgers=lambda: None)
    sweep = asyncio.create_task(ledger.run_orphan_sweep(runner, lambda: 0.0))
    await asyncio.sleep(0)
    sweep.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sweep
    unblock.set()
    assert ledger.quiesce(5) == 0


def test_a_late_claim_is_deferred_even_after_its_event_loop_closes():
    """Shutdown can close the loop while a claim is still stuck behind the lock; the claim that lands
    afterwards is still deferred, by the worker that made it."""
    from gateway import run_notifications_ledger as ledger

    started, unblock, deferred, settled = Event(), Event(), Event(), []

    def blocked_claim():
        started.set()
        unblock.wait(10)
        return "claim-4"

    def settle(*op):
        settled.append(op)
        deferred.set()

    async def cancelled_delivery():
        task = asyncio.create_task(ledger.claim(settle, blocked_claim, "deleg_closed"))
        while not started.is_set():
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancelled_delivery())  # the loop is closed from here on
    unblock.set()
    assert deferred.wait(5)
    assert settled == [("defer", "deleg_closed", "claim-4")]


@pytest.mark.asyncio
async def test_settling_on_the_way_out_of_a_cancel_waits_only_the_bound(monkeypatch):
    """A batch whose later claim got stuck settles its earlier claims in a finally; that settle sits
    behind the same held lock, so it must not hold the cancelled task (and shutdown) open."""
    from gateway import run_notifications_ledger as ledger

    monkeypatch.setattr(ledger, "CANCEL_LAND_TIMEOUT_S", 0.2)
    unblock, entered = Event(), asyncio.Event()

    def blocked_settle(*_op):
        unblock.wait(10)

    async def delivery():
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            await ledger.settle_claims(blocked_settle, [("defer", "deleg_sibling", "claim-3")])

    task = asyncio.create_task(delivery())
    await entered.wait()
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
    finally:
        unblock.set()


def test_unroutable_async_event_remains_retryable(
    monkeypatch, isolated_registry,
):
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    event = _async_event("deleg_desktop_or_cli")
    event["session_key"] = "20260711_unparseable_ui_session"
    isolated.put(event)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_not_awaited()
    assert not isolated.empty()


def test_concurrent_claims_share_the_same_narrow_delivery_seam():
    """Concurrent consumers in one runner cannot both enter the adapter."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _blocked_injection(_event):
        entered.set()
        await release.wait()

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=_blocked_injection))
    runner = _runner(adapter)
    event = _async_event()
    text = "completion"
    identity_checked = asyncio.Event()
    real_identity_state = runner._completion_identity_state

    def _identity_state(identity, *, claim=False):
        state = real_identity_state(identity, claim=claim)
        if claim and state == "inflight":
            identity_checked.set()
        return state

    runner._completion_identity_state = _identity_state

    async def _exercise():
        first = asyncio.create_task(runner._deliver_completion_notification(text, dict(event)))
        await entered.wait()
        second = asyncio.create_task(runner._deliver_completion_notification(text, dict(event)))
        await identity_checked.wait()
        release.set()
        return await asyncio.gather(first, second)

    assert sorted(asyncio.run(_exercise()), key=str) == [None, True]
    adapter.handle_message.assert_awaited_once()


def test_failed_async_injection_is_retried_and_only_success_is_acked(
    monkeypatch, isolated_registry,
):
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    isolated.put(_async_event())

    adapter = SimpleNamespace(
        handle_message=AdmittingHandler(side_effect=[RuntimeError("temporary"), None])
    )
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=3, minutes_apart=True)

    from agent.subagents import background as async_delegation

    acknowledgements = []
    monkeypatch.setattr(
        async_delegation,
        "complete_completion_delivery",
        lambda delegation_id, _claim_id: acknowledgements.append(delegation_id) or True,
        raising=False,
    )

    asyncio.run(runner._async_delegation_watcher(interval=0))

    assert adapter.handle_message.await_count == 2
    assert acknowledgements == ["deleg_duplicate"]


def _persist_pending_completion(event):
    from agent.subagents import background as async_delegation

    async_delegation._persist_dispatch({
        "delegation_id": event["delegation_id"],
        "session_key": event["session_key"],
        "origin_ui_session_id": "",
        "parent_session_id": event.get("parent_session_id"),
        "dispatched_at": event["dispatched_at"],
    })
    async_delegation._persist_completion(event, {
        "status": "completed",
        "summary": event["summary"],
    })


def test_explicit_kill_returns_output_before_consuming_notification(monkeypatch):
    import terminal_backends.process_registry as pr_module

    registry = ProcessRegistry()
    session = ProcessSession(
        id="proc_kill_consumed",
        command="sleep 999",
        task_id="task",
        started_at=1.0,
        output_buffer="important terminal output\n",
        notify_on_complete=True,
    )
    session.process = MagicMock()
    session.process.pid = 4242
    registry._running[session.id] = session
    monkeypatch.setattr(registry, "_terminate_host_pid", lambda *_a, **_kw: None)
    monkeypatch.setattr(registry, "_write_checkpoint", lambda: None)
    monkeypatch.setattr(pr_module, "process_registry", registry)

    result = registry.kill_process(session.id)
    assert result["status"] == "killed"
    assert result["output"] == "important terminal output\n"
    assert registry.is_completion_consumed(session.id)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    async def _instant_sleep(*_a, **_kw):
        pass

    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)
    asyncio.run(runner._run_process_watcher({
        "session_id": session.id,
        "check_interval": 0,
        "session_key": "agent:main:telegram:dm:123",
        "platform": "telegram",
        "chat_type": "dm",
        "chat_id": "123",
        "notify_on_complete": True,
    }))

    adapter.handle_message.assert_not_awaited()


def test_process_tool_redacts_explicit_kill_output(monkeypatch):
    from tools import process_manage_tool
    from terminal_backends import process_registry as pr_module

    registry = ProcessRegistry()
    session = ProcessSession(
        id="proc_kill_redacted",
        command="printenv",
        task_id="task",
        started_at=1.0,
        output_buffer="PRIVATE_TOKEN=opaque-value\n",
        exited=True,
        exit_code=0,
    )
    registry._finished[session.id] = session
    monkeypatch.setattr(pr_module, "process_registry", registry)
    monkeypatch.setattr(process_manage_tool, "process_registry", registry)

    def _redact(result):
        assert result["output"] == "PRIVATE_TOKEN=opaque-value\n"
        result["output"] = "PRIVATE_TOKEN=<redacted>\n"
        return result

    monkeypatch.setattr(pr_module, "_redact_process_result", _redact)

    result = json.loads(process_manage_tool._handle_process({
        "action": "kill",
        "session_id": session.id,
    }))
    assert result["output"] == "PRIVATE_TOKEN=<redacted>\n"


def test_autonomous_completion_redacts_real_command_and_output_secrets(monkeypatch):
    import agent.redact as redact_module
    import terminal_backends.process_registry as pr_module

    secret = "abc123randomopaquetokenvalue999"
    registry = ProcessRegistry()
    session = ProcessSession(
        id="proc_autonomous_redaction",
        command=f"printenv MY_SERVICE_TOKEN={secret}",
        task_id="task",
        started_at=1234.5,
        output_buffer=f"MY_SERVICE_TOKEN={secret}\nHOME=/home/user\n",
        exited=True,
        exit_code=0,
        notify_on_complete=True,
    )
    registry._finished[session.id] = session
    monkeypatch.setattr(pr_module, "process_registry", registry)
    monkeypatch.setattr(redact_module, "_REDACT_ENABLED", True)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    async def _instant_sleep(*_a, **_kw):
        pass

    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)
    asyncio.run(runner._run_process_watcher({
        "session_id": session.id,
        "check_interval": 0,
        "session_key": "agent:main:telegram:dm:123",
        "platform": "telegram",
        "chat_type": "dm",
        "chat_id": "123",
        "notify_on_complete": True,
    }))

    delivered = adapter.handle_message.await_args.args[0]
    assert secret not in delivered.text
    assert "HOME=/home/user" in delivered.text


def test_concurrent_process_watchers_coalesce_one_session_completion_turn(monkeypatch):
    """Concurrent terminal watchers for one session must re-enter the agent once."""
    import terminal_backends.process_registry as pr_module

    registry = ProcessRegistry()
    watchers = []
    for index in range(3):
        session = ProcessSession(
            id=f"proc_batch_{index}",
            command=f"printf batch-{index}",
            task_id=f"task-{index}",
            started_at=1000.0 + index,
            output_buffer=f"batch-{index}\n",
            exited=True,
            exit_code=0,
            notify_on_complete=True,
        )
        registry._finished[session.id] = session
        watchers.append({
            "session_id": session.id,
            "check_interval": 0,
            "session_key": "agent:main:telegram:dm:123",
            "platform": "telegram",
            "chat_type": "dm",
            "chat_id": "123",
            "notify_on_complete": True,
        })
    monkeypatch.setattr(pr_module, "process_registry", registry)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    async def _exercise():
        await asyncio.gather(*(
            runner._run_process_watcher(watcher)
            for watcher in watchers
        ))

    asyncio.run(_exercise())

    adapter.handle_message.assert_awaited_once()
    delivered = adapter.handle_message.await_args.args[0]
    assert "3 background processes completed" in delivered.text
    for index in range(3):
        assert f"proc_batch_{index}" in delivered.text


def test_completion_arriving_during_batch_delivery_schedules_next_flush():
    """A new event cannot be stranded behind an in-flight batch for its route."""
    first_delivery_entered = asyncio.Event()
    release_first_delivery = asyncio.Event()
    delivery_count = 0

    async def _deliver(_event):
        nonlocal delivery_count
        delivery_count += 1
        if delivery_count == 1:
            first_delivery_entered.set()
            await release_first_delivery.wait()

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=_deliver))
    runner = _runner(adapter)

    async def _exercise():
        first = asyncio.create_task(runner._enqueue_process_completion_notification(
            "first completion",
            _completion_event(started_at=1.0, session_id="proc_first"),
        ))
        await first_delivery_entered.wait()
        second = asyncio.create_task(runner._enqueue_process_completion_notification(
            "second completion",
            _completion_event(started_at=2.0, session_id="proc_second"),
        ))
        release_first_delivery.set()
        assert await first is True
        assert await asyncio.wait_for(second, timeout=1.0) is True

    asyncio.run(_exercise())

    assert adapter.handle_message.await_count == 2


def test_completion_batches_do_not_cross_conversation_routes():
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    first = _completion_event(started_at=1.0, session_id="proc_route_a")
    second = _completion_event(started_at=2.0, session_id="proc_route_b")
    second["session_key"] = "agent:main:telegram:dm:456"
    second["chat_id"] = "456"

    async def _exercise():
        return await asyncio.gather(
            runner._enqueue_process_completion_notification("first", first),
            runner._enqueue_process_completion_notification("second", second),
        )

    assert asyncio.run(_exercise()) == [True, True]
    assert adapter.handle_message.await_count == 2


def test_failed_coalesced_delivery_retries_all_entries():
    attempts = 0

    async def _deliver(_event):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary adapter failure")

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=_deliver))
    runner = _runner(adapter)
    events = [
        _completion_event(started_at=float(index), session_id=f"proc_retry_{index}")
        for index in range(2)
    ]

    async def _enqueue_all():
        return await asyncio.gather(*(
            runner._enqueue_process_completion_notification(f"event-{index}", event)
            for index, event in enumerate(events)
        ))

    async def _exercise():
        assert await _enqueue_all() == [False, False]
        assert await _enqueue_all() == [True, True]

    asyncio.run(_exercise())
    assert adapter.handle_message.await_count == 2


def test_coalesced_success_records_every_completion_identity():
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    events = [
        _completion_event(started_at=float(index), session_id=f"proc_ledger_{index}")
        for index in range(3)
    ]

    async def _exercise():
        return await asyncio.gather(*(
            runner._enqueue_process_completion_notification(f"event-{index}", event)
            for index, event in enumerate(events)
        ))

    assert asyncio.run(_exercise()) == [True, True, True]
    for event in events:
        identity = runner._completion_delivery_identity(event)
        assert identity in runner._completion_deliveries_delivered


def test_coalesced_format_bounds_details_and_reports_omitted_count():
    async def _format():
        loop = asyncio.get_running_loop()
        entries = [
            (
                f"event-{index}",
                _completion_event(
                    started_at=float(index), session_id=f"proc_bound_{index}"
                ),
                loop.create_future(),
            )
            for index in range(12)
        ]
        return GatewayRunner._format_coalesced_process_completions(entries)

    text = asyncio.run(_format())

    for index in range(10):
        assert f"proc_bound_{index}" in text
    assert "proc_bound_10" not in text
    assert "proc_bound_11" not in text
    assert "and 2 more completion(s)" in text


def test_coalesced_format_force_redacts_output_when_redaction_disabled(monkeypatch):
    """A user setting cannot disable the gateway's outbound secret floor."""
    import agent.redact as redact_module

    secret = "abc123randomopaquetokenvalue999"
    monkeypatch.setattr(redact_module, "_REDACT_ENABLED", False)

    async def _format():
        loop = asyncio.get_running_loop()
        first = _completion_event(started_at=1.0, session_id="proc_secret")
        first["output"] = (
            f"MY_SERVICE_TOKEN={secret}\n"
            "HOME=/home/user\n"
        )
        second = _completion_event(started_at=2.0, session_id="proc_control")
        return GatewayRunner._format_coalesced_process_completions([
            ("first", first, loop.create_future()),
            ("second", second, loop.create_future()),
        ])

    text = asyncio.run(_format())

    assert secret not in text
    assert "HOME=/home/user" in text


def test_coalesced_format_redacts_before_truncating_output(monkeypatch):
    """Truncation cannot remove the prefix needed to recognize a secret."""
    import agent.redact as redact_module

    marker = "SHOULD_NOT_SURVIVE"
    monkeypatch.setattr(redact_module, "_REDACT_ENABLED", False)

    async def _format():
        loop = asyncio.get_running_loop()
        first = _completion_event(started_at=1.0, session_id="proc_long_secret")
        first["output"] = f"MY_SERVICE_TOKEN={'x' * 900}{marker}\n"
        second = _completion_event(started_at=2.0, session_id="proc_control")
        return GatewayRunner._format_coalesced_process_completions([
            ("first", first, loop.create_future()),
            ("second", second, loop.create_future()),
        ])

    text = asyncio.run(_format())

    assert marker not in text


@pytest.mark.parametrize("primary", ["duplicate", "fresh"])
def test_duplicate_primary_does_not_discard_fresh_batch_sibling(primary):
    """An already-delivered copy, as primary or sibling, never swallows a fresh completion."""
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    events = {
        "duplicate": _completion_event(started_at=1.0, session_id="proc_duplicate"),
        "fresh": _completion_event(started_at=2.0, session_id="proc_fresh"),
    }
    runner._completion_deliveries_delivered[runner._completion_delivery_identity(events["duplicate"])] = None

    async def _hold(_evt, *, session_busy=False):
        return 0.0

    runner._completion_hold_seconds = _hold
    order = [primary, "fresh" if primary == "duplicate" else "duplicate"]

    async def _exercise():
        runner._ensure_completion_batch_state()
        tasks = {}
        for name in order:
            tasks[name] = asyncio.create_task(
                runner._enqueue_process_completion_notification(f"{name}-completion-text", events[name])
            )
            # Wait until this entry is queued so the batch order is exactly ``order``.
            while sum(map(len, runner._completion_notification_batches.values())) < len(tasks):
                await asyncio.sleep(0)
        queued = next(iter(runner._completion_notification_batches.values()))
        assert [evt["session_id"] for _text, evt, _future in queued] == [
            events[name]["session_id"] for name in order
        ]
        return [await tasks["duplicate"], await tasks["fresh"]]

    assert asyncio.run(_exercise()) == [True, True]
    adapter.handle_message.assert_awaited_once()
    payload = adapter.handle_message.await_args.args[0].text
    assert "fresh-completion-text" in payload
    assert "duplicate-completion-text" not in payload and "proc_duplicate" not in payload
    assert runner._completion_delivery_identity(events["fresh"]) in runner._completion_deliveries_delivered
    assert not runner._completion_deliveries_inflight


def test_batch_format_failure_resolves_waiters_for_retry(monkeypatch):
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    monkeypatch.setattr(
        runner,
        "_format_coalesced_process_completions",
        MagicMock(side_effect=ValueError("bad batch")),
    )
    events = [
        _completion_event(started_at=float(index), session_id=f"proc_format_{index}")
        for index in range(2)
    ]

    async def _exercise():
        pending = asyncio.gather(*(
            runner._enqueue_process_completion_notification(f"event-{index}", event)
            for index, event in enumerate(events)
        ))
        return await asyncio.wait_for(pending, timeout=1.0)

    assert asyncio.run(_exercise()) == [False, False]
    adapter.handle_message.assert_not_awaited()


def test_shutdown_releases_batch_held_in_window_for_delivery():
    """A held routine completion has no durable copy: shutdown delivers it instead of dropping it."""
    import time as _time

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    runner._completion_notification_batch_window = 3600
    runner._session_state("agent:main:telegram:dm:123").conversation.last_turn_started_at = _time.time()
    event = _completion_event(started_at=1.0, session_id="proc_cancel_window")

    async def _exercise():
        pending = asyncio.create_task(
            runner._enqueue_process_completion_notification("completion", event)
        )
        await asyncio.sleep(0.2)
        adapter.handle_message.assert_not_awaited()
        flush_task = next(iter(runner._completion_notification_batch_tasks.values()))
        assert flush_task in runner._background_tasks

        await runner._cancel_process_completion_batch_tasks()

        assert await asyncio.wait_for(pending, timeout=1.0) is True
        assert flush_task.done() and not flush_task.cancelled()
        assert flush_task not in runner._background_tasks
        assert runner._completion_notification_batches == {}
        assert runner._completion_notification_batch_tasks == {}

    asyncio.run(_exercise())
    adapter.handle_message.assert_awaited_once()


def _spooled_texts(runner):
    """Completions preserved for the next boot through the drain-spool seam."""
    return list(getattr(runner, "_spooled", []))


def _capture_spool(runner):
    runner._spooled = []

    def _preserve(session_key, event):
        runner._spooled.append(event.text)
        return True

    runner._preserve_drain_event = _preserve


def test_shutdown_cancels_blocked_batch_delivery_and_spools_it():
    delivery_entered = asyncio.Event()

    async def _blocked_delivery(_event):
        delivery_entered.set()
        await asyncio.Event().wait()

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=_blocked_delivery))
    runner = _runner(adapter)
    runner._completion_notification_batch_window = 0
    runner._COMPLETION_SHUTDOWN_FLUSH_S = 0.2
    event = _completion_event(started_at=1.0, session_id="proc_cancel_delivery")
    _capture_spool(runner)

    async def _exercise():
        pending = asyncio.create_task(
            runner._enqueue_process_completion_notification("completion", event)
        )
        await delivery_entered.wait()
        flush_task = next(iter(runner._completion_notification_batch_flush_tasks))

        await runner._cancel_process_completion_batch_tasks()

        # The watcher stops retrying at shutdown, so the result goes to the drain spool instead.
        assert await asyncio.wait_for(pending, timeout=1.0) is True
        assert len(_spooled_texts(runner)) == 1 and "completion" in _spooled_texts(runner)[0]
        assert flush_task.cancelled()
        assert runner._completion_delivery_identity(event) not in runner._completion_deliveries_inflight
        assert runner._completion_delivery_identity(event) not in runner._completion_deliveries_delivered
        assert runner._completion_notification_batches == {}
        assert runner._completion_notification_batch_tasks == {}

    asyncio.run(_exercise())
    adapter.handle_message.assert_awaited_once()


def test_completion_enqueued_after_shutdown_starts_is_spooled():
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _capture_spool(runner)

    async def _exercise():
        await runner._cancel_process_completion_batch_tasks()
        return await runner._enqueue_process_completion_notification(
            "completion",
            _completion_event(started_at=1.0, session_id="proc_after_shutdown"),
        )

    assert asyncio.run(_exercise()) is True
    assert len(_spooled_texts(runner)) == 1
    assert runner._completion_notification_batches == {}
    assert runner._completion_notification_batch_tasks == {}
    adapter.handle_message.assert_not_awaited()


def test_successful_batch_releases_all_lifecycle_task_references():
    adapter = SimpleNamespace(handle_message=AdmittingHandler(return_value=None))
    runner = _runner(adapter)
    runner._completion_notification_batch_window = 0

    async def _exercise():
        result = await runner._enqueue_process_completion_notification(
            "completion",
            _completion_event(started_at=1.0, session_id="proc_success_cleanup"),
        )
        await asyncio.sleep(0)
        return result

    assert asyncio.run(_exercise()) is True
    assert runner._completion_notification_batch_tasks == {}
    assert runner._completion_notification_batch_flush_tasks == set()
    assert runner._background_tasks == set()


def test_shutdown_cancels_overlapping_flushes_for_same_route():
    delivery_entered = asyncio.Event()

    async def _blocked_delivery(_event):
        delivery_entered.set()
        await asyncio.Event().wait()

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=_blocked_delivery))
    runner = _runner(adapter)
    runner._completion_notification_batch_window = 0
    runner._COMPLETION_SHUTDOWN_FLUSH_S = 0.2
    _capture_spool(runner)
    first_event = _completion_event(started_at=1.0, session_id="proc_old_flush")
    second_event = _completion_event(started_at=2.0, session_id="proc_new_flush")

    async def _exercise():
        first = asyncio.create_task(
            runner._enqueue_process_completion_notification("first", first_event)
        )
        await delivery_entered.wait()

        # The first task has detached from the route index while blocked in
        # adapter delivery.  A new completion for the same route must create a
        # second flush; shutdown releases it, and cancels both once they stay blocked.
        assert runner._completion_notification_batch_tasks == {}
        runner._completion_notification_batch_window = 3600
        second = asyncio.create_task(
            runner._enqueue_process_completion_notification("second", second_event)
        )
        for _ in range(200):
            if len(runner._completion_notification_batch_flush_tasks) == 2:
                break
            await asyncio.sleep(0.01)
        flush_tasks = set(runner._completion_notification_batch_flush_tasks)
        assert len(flush_tasks) == 2

        await runner._cancel_process_completion_batch_tasks()

        assert await asyncio.gather(first, second) == [True, True]
        assert len(_spooled_texts(runner)) == 2
        assert all(task.cancelled() for task in flush_tasks)
        assert runner._completion_notification_batches == {}
        assert runner._completion_notification_batch_tasks == {}
        assert runner._completion_notification_batch_flush_tasks == set()
        assert runner._background_tasks == set()

    asyncio.run(_exercise())
    assert adapter.handle_message.await_count == 2


# ---------------------------------------------------------------------------
# Async-delegation same-tick coalescing (#70300)
# ---------------------------------------------------------------------------


def _distinct_async_event(delegation_id, session_key="agent:main:telegram:dm:12345:678"):
    event = _async_event(delegation_id)
    event["session_key"] = session_key
    event["summary"] = f"Result for {delegation_id}"
    return event


def test_same_tick_async_batch_coalesces_into_one_turn_and_acks_all_rows(
    monkeypatch, isolated_registry,
):
    """Three same-session async completions in one drain -> one synthetic turn.

    All three durable delegation rows must be honestly acknowledged only
    after the single consolidated injection was accepted by the adapter.
    """
    from agent.subagents import background as async_delegation

    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    events = [_distinct_async_event(f"deleg_batch_{i}") for i in range(3)]
    for event in events:
        _persist_pending_completion(event)
        isolated.put(dict(event))

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_awaited_once()
    delivered = adapter.handle_message.await_args.args[0]
    assert "3 background subagent delegations" in delivered.text
    from plugins.memory.hindsight.retention import filter_retain_messages
    request = "Remember the review decision."
    assert filter_retain_messages(delivered.text, "[SILENT]") == (None, None)
    assert filter_retain_messages(delivered.text + "\n\n" + request, "[SILENT]") == (request, None)
    for i in range(3):
        assert f"Result for deleg_batch_{i}" in delivered.text
    for event in events:
        row = async_delegation.get_durable_delegation(event["delegation_id"])
        assert row is not None
        assert row["delivery_state"] == "delivered"
    assert isolated.empty()


def test_same_tick_async_events_for_different_sessions_do_not_coalesce(
    monkeypatch, isolated_registry,
):
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    isolated.put(_distinct_async_event("deleg_route_a"))
    isolated.put(_distinct_async_event(
        "deleg_route_b", session_key="agent:main:telegram:dm:99999:678",
    ))

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    assert adapter.handle_message.await_count == 2
    texts = [call.args[0].text for call in adapter.handle_message.await_args_list]
    assert not any("background subagent delegations" in text for text in texts)
    assert any("deleg_route_a" in text for text in texts)
    assert any("deleg_route_b" in text for text in texts)


def test_single_async_event_latency_and_text_are_unchanged(
    monkeypatch, isolated_registry,
):
    """A lone completion keeps the plain per-event formatter output."""
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    isolated.put(_distinct_async_event("deleg_single"))

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_awaited_once()
    delivered = adapter.handle_message.await_args.args[0]
    assert "background subagent delegations" not in delivered.text
    assert "deleg_single" in delivered.text


# The running gateway holds a profile store across claims, refunds and acknowledgements.
@pytest.mark.usefixtures("owner")
def test_failed_coalesced_async_batch_releases_claims_and_retries(
    monkeypatch, isolated_registry,
):
    """A rejected consolidated injection leaves every durable row pending."""
    from agent.subagents import background as async_delegation

    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    events = [_distinct_async_event(f"deleg_retry_{i}") for i in range(2)]
    for event in events:
        _persist_pending_completion(event)
        isolated.put(dict(event))

    adapter = SimpleNamespace(
        handle_message=AdmittingHandler(side_effect=[RuntimeError("temporary"), None])
    )
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=3, minutes_apart=True)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    # First tick fails as one batch, second tick delivers the same batch.
    assert adapter.handle_message.await_count == 2
    for event in events:
        row = async_delegation.get_durable_delegation(event["delegation_id"])
        assert row is not None
        assert row["delivery_state"] == "delivered"
    assert isolated.empty()


def test_sibling_claimed_by_other_consumer_is_not_double_delivered(
    monkeypatch, isolated_registry,
):
    """A sibling owned elsewhere is excluded from the consolidated turn."""
    from agent.subagents import background as async_delegation

    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    events = [_distinct_async_event(f"deleg_owned_{i}") for i in range(2)]
    for event in events:
        _persist_pending_completion(event)
        isolated.put(dict(event))
    # Simulate another live consumer holding the second row's claim.
    assert async_delegation.claim_completion_delivery(
        events[1]["delegation_id"], "other-consumer:claim",
    )

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_awaited_once()
    delivered = adapter.handle_message.await_args.args[0]
    assert "Result for deleg_owned_0" in delivered.text
    assert "Result for deleg_owned_1" not in delivered.text
    row = async_delegation.get_durable_delegation(events[1]["delegation_id"])
    assert row["delivery_state"] == "pending"


def test_async_delegation_ledger_io_stays_off_the_event_loop(
    monkeypatch, isolated_registry,
):
    """A same-session batch claims and acks every row from a worker thread.

    Each ledger op opens state.db under the process lock and waits out the busy
    timeout. On the gateway loop that freezes adapter heartbeats.
    """
    from agent.subagents import background as async_delegation

    on_loop = []

    def _watch(name, fn):
        def wrapped(*args, **kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                on_loop.append(name)
            return fn(*args, **kwargs)
        return wrapped

    for name in (
        "claim_completion_delivery",
        "claim_event_delivery",
        "complete_completion_delivery",
        "defer_completion_delivery",
        "release_completion_delivery",
        "drop_completion_delivery",
    ):
        monkeypatch.setattr(async_delegation, name, _watch(name, getattr(async_delegation, name)))

    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    events = [_distinct_async_event(f"deleg_offloop_{i}") for i in range(3)]
    for event in events:
        _persist_pending_completion(event)
        isolated.put(dict(event))

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    assert on_loop == []
    adapter.handle_message.assert_awaited_once()
    delivered = adapter.handle_message.await_args.args[0]
    assert "3 background subagent delegations" in delivered.text
    for event in events:
        assert f"Result for {event['delegation_id']}" in delivered.text
        row = async_delegation.get_durable_delegation(event["delegation_id"])
        assert row is not None
        assert row["delivery_state"] == "delivered"
    assert isolated.empty()


# The running gateway holds a profile store across claims, refunds and acknowledgements.
@pytest.mark.usefixtures("owner")
def test_sibling_claim_lock_defers_claimed_rows_for_retry(
    monkeypatch, isolated_registry,
):
    """A locked state.db on a later sibling must not leave earlier siblings claimed.

    The next watcher tick delivers the whole batch, every row ends delivered, and
    the rolled-back claim spends no delivery attempt.
    """
    import sqlite3

    from agent.subagents import background as async_delegation

    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    events = [_distinct_async_event(f"deleg_lock_{i}") for i in range(3)]
    for event in events:
        _persist_pending_completion(event)
        isolated.put(dict(event))

    real_claim = async_delegation.claim_event_delivery
    calls = {"n": 0}

    def claim_then_lock_once(evt, consumer):
        calls["n"] += 1
        if calls["n"] == 2:
            raise sqlite3.OperationalError("database is locked")
        return real_claim(evt, consumer)

    monkeypatch.setattr(async_delegation, "claim_event_delivery", claim_then_lock_once)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=3, minutes_apart=True)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_awaited_once()
    delivered = adapter.handle_message.await_args.args[0]
    assert "3 background subagent delegations" in delivered.text
    for event in events:
        assert f"Result for {event['delegation_id']}" in delivered.text
        row = async_delegation.get_durable_delegation(event["delegation_id"])
        assert row is not None
        assert row["delivery_state"] == "delivered"
        assert row["delivery_attempts"] == 1
    assert isolated.empty()


def test_cancel_during_off_loop_settle_leaves_no_row_claimed(isolated_registry):
    """Shutdown cancelling a failed batch mid-settle still settles every claim before it unwinds.

    Off the loop, the settle is an await a cancel can land in; an abandoned settle would leave the
    remaining rows claimed until their lease ends.
    """
    import threading

    from agent.subagents import background as async_delegation

    events = [_distinct_async_event(f"deleg_cancel_{i}") for i in range(3)]
    for event in events:
        _persist_pending_completion(event)
    settling, proceed = threading.Event(), threading.Event()
    real_release = async_delegation.release_completion_delivery

    def slow_release(delegation_id, claim_id):
        settling.set()
        proceed.wait(timeout=5)
        return real_release(delegation_id, claim_id)

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=RuntimeError("temporary")))
    runner = _runner(adapter)

    async def _exercise():
        task = asyncio.create_task(runner._deliver_async_delegation_group([dict(e) for e in events]))
        await asyncio.to_thread(settling.wait, 5)
        task.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    with patch.object(async_delegation, "release_completion_delivery", slow_release):
        asyncio.run(_exercise())

    adapter.handle_message.assert_awaited_once()
    for event in events:
        assert async_delegation.claim_completion_delivery(event["delegation_id"], "next-consumer:claim")



def test_cancel_after_the_durable_claim_during_preflight_leaves_no_row_claimed(isolated_registry):
    """A cancel landing in the owner check, after the row is claimed, still settles that claim."""
    from agent.subagents import background as async_delegation

    event = _distinct_async_event("deleg_preflight_cancel")
    event["parent_session_id"] = "parent-session"
    _persist_pending_completion(event)
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    runner._completion_delivery_ready = AsyncMock(return_value=True)
    runner._classify_completion_owner = AsyncMock(side_effect=asyncio.CancelledError)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner._deliver_completion_notification("result", dict(event)))

    runner._classify_completion_owner.assert_awaited_once()
    adapter.handle_message.assert_not_awaited()
    assert async_delegation.claim_completion_delivery(event["delegation_id"], "next-consumer:claim")



def test_a_cancelled_delivery_leaves_a_late_claim_to_its_defer(isolated_registry):
    """The caller's settle must not release a claim still in flight: that would spend the attempt
    the late defer refunds."""
    import threading

    from agent.subagents import background as async_delegation
    from gateway import run_notifications_ledger as ledger

    event = _distinct_async_event("deleg_inflight_claim")
    _persist_pending_completion(event)
    committed, unblock, deferred = threading.Event(), threading.Event(), threading.Event()
    real_claim = async_delegation.claim_completion_delivery

    def slow_claim(delegation_id, claim_id):
        claimed = real_claim(delegation_id, claim_id)  # committed, but the call has not returned yet
        committed.set()
        unblock.wait(10)
        return claimed

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    real_defer = async_delegation.defer_completion_delivery

    def defer(delegation_id, claim_id):
        result = real_defer(delegation_id, claim_id)
        if delegation_id:
            deferred.set()
        return result

    async def cancelled_delivery():
        task = asyncio.create_task(runner._deliver_completion_notification("result", dict(event)))
        await asyncio.to_thread(committed.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with (patch.object(async_delegation, "claim_completion_delivery", slow_claim),
          patch.object(async_delegation, "defer_completion_delivery", defer)):
        asyncio.run(cancelled_delivery())
        unblock.set()
        assert deferred.wait(5)

    adapter.handle_message.assert_not_awaited()
    row = async_delegation.get_durable_delegation(event["delegation_id"])
    assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)


@pytest.mark.parametrize("unavailable", ["raw_adapter", "transport", "owner_db", "api_db"])
@pytest.mark.parametrize("batch_size", [1, 2])
def test_unavailable_delivery_preserves_budget_across_restarts(tmp_path, unavailable, batch_size):
    """Unavailable owners/transports cannot consume any sibling's durable attempts."""
    from tests.fixtures.storage_read import transcript_rows
    from tests.fixtures.storage_seed import seed_session
    from agent.subagents import background as async_delegation

    events = [_async_event(f"deleg_unavailable_{i}") for i in range(batch_size)]
    raw = unavailable in {"raw_adapter", "api_db"}
    for event in events:
        if raw:
            event["session_key"] = "opaque-client-session"
        if unavailable == "owner_db":
            event["parent_session_id"] = "parent-session"
        _persist_pending_completion(event)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    api = SimpleNamespace(supports_async_delivery=False, _ensure_store=lambda: None)
    for _restart in range(3):
        runner = _runner(adapter)
        runner.adapters = {Platform.API_SERVER: api} if unavailable == "api_db" else {}
        if unavailable == "owner_db":
            runner.adapters = {Platform.TELEGRAM: adapter}
        assert asyncio.run(runner._deliver_async_delegation_group(events)) is False
        for event in events:
            row = async_delegation.get_durable_delegation(event["delegation_id"])
            assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)

    from persistence_assembly import open_persistence, profile_scope
    runner = _runner(adapter)
    store = open_persistence(profile_scope(home=tmp_path / "owner"))
    try:
        if raw:
            seed_session(store, "opaque-client-session", "api_server")
            api._ensure_store, api._store_beside = (lambda: store), (lambda _db: store)
            runner.adapters = {Platform.API_SERVER: api}
        if unavailable == "owner_db":
            live = SimpleNamespace(ended_at=None, end_reason=None, source=None, created_source=None, model_config={})
            runner.session_store.persistence = SimpleNamespace(
                aio=SimpleNamespace(sessions=SimpleNamespace(get=AsyncMock(return_value=live))))
        assert asyncio.run(runner._deliver_async_delegation_group(events)) is True
        for event in events:
            row = async_delegation.get_durable_delegation(event["delegation_id"])
            assert (row["delivery_state"], row["delivery_attempts"]) == ("delivered", 1)
        if raw:
            rows = transcript_rows(store, "opaque-client-session")
            assert len(rows) == 1
            assert rows[0]["display_kind"] == "async_delegation_complete"
            adapter.handle_message.assert_not_awaited()
        else:
            adapter.handle_message.assert_awaited_once()
    finally:
        store.close()


@pytest.mark.parametrize("available", [False, True])
def test_completion_profile_transport_never_falls_back(monkeypatch, isolated_registry, available):
    primary = SimpleNamespace(handle_message=AdmittingHandler(), send=AsyncMock())
    secondary = SimpleNamespace(handle_message=AdmittingHandler(), send=AsyncMock())
    runner = _runner(primary)
    runner._profile_adapters = {"research": {Platform.TELEGRAM: secondary}} if available else {}
    evt = dict(_completion_event(started_at=1), session_key="agent:research:telegram:dm:12345")
    result = asyncio.run(runner._inject_watch_notification("private result", evt))
    assert result is available
    asyncio.run(runner._send_watcher_message("telegram", "12345", None, "raw result", evt))
    primary.send.assert_not_awaited()
    assert secondary.send.await_count == int(available)
    primary.handle_message.assert_not_awaited()
    assert secondary.handle_message.await_count == int(available)
    if available:
        assert secondary.handle_message.await_args.args[0].source.profile == "research"


@pytest.mark.parametrize("event_type", ["watch_match", "watch_disabled"])
@pytest.mark.parametrize("mode", ["concise", "off"])
def test_idle_watch_drain_respects_notify_mode(monkeypatch, isolated_registry, event_type, mode):
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    runner._load_background_notifications_mode = lambda: mode
    evt = dict(_completion_event(started_at=1), type=event_type,
               pattern="READY", output="READY", message="Watch patterns disabled")
    isolated_registry.completion_queue.put(evt)
    _stop_after_sleeps(monkeypatch, runner, count=2)
    asyncio.run(runner._async_delegation_watcher(interval=0))
    assert adapter.handle_message.await_count == (0 if mode == "off" else 1)
    assert isolated_registry.completion_queue.empty()


def test_watch_drain_retries_transport_failure(monkeypatch, isolated_registry):
    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=[RuntimeError("offline"), None]))
    runner = _runner(adapter)
    runner._load_background_notifications_mode = lambda: "concise"
    evt = dict(_completion_event(started_at=1), type="watch_match", pattern="READY", output="READY")
    isolated_registry.completion_queue.put(evt)
    _stop_after_sleeps(monkeypatch, runner, count=3)
    # The refused event backs off (#140899): each watcher tick is a minute later, so the retry is due.
    clock = install_module_clock(monkeypatch, run_notifications)
    bounded_sleep = asyncio.sleep

    async def minute_later(delay):
        clock.now += 60
        await bounded_sleep(delay)
    monkeypatch.setattr(asyncio, "sleep", minute_later)
    asyncio.run(runner._async_delegation_watcher(interval=0))
    assert adapter.handle_message.await_count == 2
    assert isolated_registry.completion_queue.empty()


def test_slow_ledger_transaction_does_not_block_the_event_loop(monkeypatch, isolated_registry):
    """A state.db commit/close that checkpoints a large WAL can block for tens of seconds. Every
    durable claim and settle on the delivery path must run off the loop, so the loop keeps
    answering liveness probes while the ledger is slow."""
    import contextlib

    from hermes_cli import sqlite_util
    from tests.loop_progress import LoopProgressProbe
    import agent.subagents.background as async_delegation

    events = [_distinct_async_event(f"deleg_slow_{i}") for i in range(2)]
    for event in events:
        _persist_pending_completion(event)

    real_transaction = sqlite_util.transaction
    probes = []

    @contextlib.contextmanager
    def _slow_transaction(conn, **kwargs):
        with real_transaction(conn, **kwargs) as inner:
            yield inner
        probes[0].hold("a slow ledger transaction")  # the blocking close/checkpoint seen in the gateway freeze

    monkeypatch.setattr(sqlite_util, "transaction", _slow_transaction)
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    async def _exercise():
        probes.append(LoopProgressProbe())
        return await runner._deliver_async_delegation_group([dict(e) for e in events])

    result = asyncio.run(_exercise())
    # The loop is gone: the ledger reads below verify the outcome and are not the stall under test.
    monkeypatch.setattr(sqlite_util, "transaction", real_transaction)

    assert result is True
    adapter.handle_message.assert_awaited_once()
    for event in events:
        assert async_delegation.get_durable_delegation(event["delegation_id"])["delivery_state"] == "delivered"
    probes[0].assert_kept_serving("a slow ledger transaction")


@pytest.mark.parametrize("siblings", [False, True])
def test_cancelled_claim_refunds_during_executor_shutdown(monkeypatch, siblings):
    """asyncio.run teardown must refund claims without keeping the loop alive for release."""
    import concurrent.futures
    import threading

    from gateway.run_notifications_ledger import claim_off_loop, claim_siblings_off_loop
    import agent.subagents.background as async_delegation

    events = [_distinct_async_event(f"deleg_shutdown_{i}") for i in range(2 if siblings else 1)]
    for event in events:
        _persist_pending_completion(event)
    entered, shutting_down = threading.Event(), threading.Event()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    real_shutdown = pool.shutdown
    real_claim = async_delegation.claim_event_delivery

    def _shutdown(*args, **kwargs):
        # asyncio has forbidden new executor submissions before it calls shutdown.
        shutting_down.set()
        return real_shutdown(*args, **kwargs)

    def _slow_claim(event, consumer):
        entered.set()
        assert shutting_down.wait(5)
        return real_claim(event, consumer)

    monkeypatch.setattr(pool, "shutdown", _shutdown)
    monkeypatch.setattr(async_delegation, "claim_event_delivery", _slow_claim)

    async def _exercise():
        asyncio.get_running_loop().set_default_executor(pool)
        if siblings:
            claiming = claim_siblings_off_loop([(event, "result") for event in events], "old")
        else:
            claiming = claim_off_loop(
                lambda: _slow_claim(events[0], "old"),
                lambda claim_id: async_delegation.defer_completion_delivery(
                    events[0]["delegation_id"], claim_id,
                ),
            )
        task = asyncio.create_task(claiming)
        while not entered.is_set():
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Return immediately; only asyncio.run's executor teardown unblocks the claim.

    asyncio.run(_exercise())
    for event in events:
        row = async_delegation.get_durable_delegation(event["delegation_id"])
        assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)
        assert async_delegation.claim_event_delivery(event, "next-consumer")


def test_cancelled_finished_claim_refunds_after_executor_shutdown(monkeypatch):
    """A finished worker whose result is not consumed needs an executor-independent refund."""
    import concurrent.futures
    import contextvars
    import threading

    from gateway.run_notifications_ledger import claim_off_loop
    import agent.subagents.background as async_delegation

    event = _distinct_async_event("deleg_finished_shutdown")
    _persist_pending_completion(event)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    real_submit = pool.submit
    submitted = []
    released = threading.Event()
    release_contexts = []
    scope = contextvars.ContextVar("claim_release_scope", default=None)

    def _submit(*args, **kwargs):
        future = real_submit(*args, **kwargs)
        submitted.append(future)
        return future

    def _release(claim_id):
        async_delegation.defer_completion_delivery(event["delegation_id"], claim_id)
        release_contexts.append((scope.get(), threading.current_thread().daemon))
        released.set()

    monkeypatch.setattr(pool, "submit", _submit)

    async def _exercise():
        asyncio.get_running_loop().set_default_executor(pool)
        scope.set("owning-profile")
        task = asyncio.create_task(claim_off_loop(
            lambda: async_delegation.claim_event_delivery(event, "old"), _release,
        ))
        await asyncio.sleep(0)  # The claimant submits and suspends at its await.
        # Block this test's loop so the worker finishes before its result can be consumed.
        assert submitted[0].result(timeout=5)
        pool.shutdown(wait=True)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_exercise())
    assert released.wait(5), "finished claim was not refunded after executor shutdown"
    assert release_contexts == [("owning-profile", False)]
    row = async_delegation.get_durable_delegation(event["delegation_id"])
    assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)
    assert async_delegation.claim_event_delivery(event, "next-consumer")


def test_cancelled_sibling_claim_releases_its_lease(monkeypatch, isolated_registry):
    """A claim taken in a worker thread must not strand its lease when the awaiting task is
    cancelled (shutdown): the row stays immediately claimable instead of waiting out the lease."""
    import threading

    import agent.subagents.background as async_delegation

    events = [_distinct_async_event(f"deleg_cancel_{i}") for i in range(2)]
    for event in events:
        _persist_pending_completion(event)
    entered, proceed = threading.Event(), threading.Event()
    real_claim = async_delegation.claim_event_delivery

    def _gated_claim(evt, consumer):
        entered.set()
        proceed.wait(5)
        return real_claim(evt, consumer)

    monkeypatch.setattr(async_delegation, "claim_event_delivery", _gated_claim)
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))

    async def _exercise():
        task = asyncio.create_task(runner._deliver_async_delegation_group([dict(e) for e in events]))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        proceed.set()
        for _ in range(300):
            await asyncio.sleep(0.01)
            if async_delegation.claim_completion_delivery(events[1]["delegation_id"], "next-consumer"):
                return True
        return False

    assert asyncio.run(_exercise()), "cancelled sibling claim stranded its lease"


def test_cancelled_primary_claim_is_refunded_not_released(monkeypatch, isolated_registry):
    """A shutdown that cancels delivery after the primary claim commits must refund the attempt
    exactly once; releasing it as a failed delivery would spend the budget on every restart."""
    import threading

    import agent.subagents.background as async_delegation

    event = _distinct_async_event("deleg_cancel_primary")
    _persist_pending_completion(event)
    committed, proceed = threading.Event(), threading.Event()
    real_claim = async_delegation.claim_completion_delivery

    def _claim_then_stall(delegation_id, claim_id):
        result = real_claim(delegation_id, claim_id)
        committed.set()
        proceed.wait(5)
        return result

    monkeypatch.setattr(async_delegation, "claim_completion_delivery", _claim_then_stall)
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))

    async def _exercise():
        task = asyncio.create_task(runner._deliver_async_delegation_group([dict(event)]))
        while not committed.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        proceed.set()
        for _ in range(300):
            await asyncio.sleep(0.01)
            if real_claim(event["delegation_id"], "next-consumer"):
                return True
        return False

    assert asyncio.run(_exercise()), "cancelled primary claim stranded its lease"
    row = async_delegation.get_durable_delegation(event["delegation_id"])
    assert row["delivery_attempts"] == 1, f"cancellation spent an attempt: {row['delivery_attempts']}"


@pytest.mark.parametrize(("verdict", "expected_operation"), [("terminal", "drop"), ("retry", "defer")])
def test_cancelled_preflight_settle_is_not_duplicated(
    monkeypatch, isolated_registry, verdict, expected_operation,
):
    """Cancellation during terminal or deferred pre-flight handling must settle only once."""
    import threading

    from gateway import run_notifications

    entered = threading.Event()
    unblock = threading.Event()
    operations = []

    async def _settle(ops):
        def _settle_in_worker():
            for operation in ops:
                operations.append(operation)
                if operation[0] == expected_operation:
                    entered.set()
                    assert unblock.wait(5)

        await asyncio.to_thread(_settle_in_worker)

    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    runner._completion_delivery_ready = AsyncMock(return_value=True)
    runner._classify_completion_owner = AsyncMock(return_value=(verdict, "owner-session", "proven-session"))
    runner._settle_durable_claims = _settle
    monkeypatch.setattr(run_notifications, "claim_off_loop", AsyncMock(return_value=True))
    event = _async_event("deleg_terminal_drop_race")
    event["parent_session_id"] = "gone-session"

    async def _exercise():
        task = asyncio.create_task(
            runner._deliver_completion_notification_scoped("completion", event)
        )
        while not entered.is_set():
            if task.done():
                await task
                raise AssertionError(f"expected {expected_operation} settle, got {operations!r}")
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        unblock.set()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if not any(operation[0] == expected_operation for operation in operations):
                continue
            if len(operations) == 1:
                return
        raise AssertionError(f"terminal claim was settled more than once: {operations!r}")

    asyncio.run(_exercise())
    assert [operation[0] for operation in operations] == [expected_operation]


@pytest.mark.parametrize("event_kind", ["task_failure", "terminal_fallback"])
def test_gateway_main_path_acknowledges_exact_outbox_event_and_restart_does_not_replay(
    monkeypatch, isolated_registry, event_kind,
):
    """Gateway admission settles the outbox event, not the delegation lifecycle row."""
    import agent.subagents.background as async_delegation

    event = _async_event(f"deleg_outbox_{event_kind}")
    if event_kind == "task_failure":
        event.update(
            task_failure_notice=True,
            is_batch=True,
            status="running",
            results=[{"task_index": 0, "status": "error", "error": "worker failed"}],
        )
        result = None
    else:
        event.update(summary="fallback result")
        result = {"status": "completed", "summary": event["summary"]}
    _persist_pending_completion(event)
    async_delegation._persist_outbox_event(event, result, event_kind=event_kind)

    isolated_registry.completion_queue.put(dict(event))
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    runner._completion_notification_batch_window = 0
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_awaited_once()
    with async_delegation._DB_LOCK, async_delegation._transaction() as conn:
        assert conn.execute(
            "SELECT delivery_state FROM async_delegation_events WHERE event_id=?",
            (event["_delivery_event_id"],),
        ).fetchone() == ("delivered",)
        assert conn.execute(
            "SELECT delivery_state FROM async_delegations WHERE delegation_id=?",
            (event["delegation_id"],),
        ).fetchone() == ("pending",)

    restart_queue = queue.Queue()
    assert async_delegation.restore_undelivered_completions(restart_queue) == 0
    assert restart_queue.empty()


def test_cancelled_settle_waits_for_queued_worker():
    """Cancellation cannot cancel a durable settle that is queued behind a busy worker."""
    import concurrent.futures
    import threading

    from gateway.run_notifications_ledger import settle_durable_claims

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    entered = threading.Event()
    unblock = threading.Event()
    submitted = threading.Event()
    settled = threading.Event()
    operations = []

    async def _exercise():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(pool)
        blocker = loop.run_in_executor(None, lambda: (entered.set(), unblock.wait(5)))
        while not entered.is_set():
            await asyncio.sleep(0)

        real_run_in_executor = loop.run_in_executor
        calls = 0

        def _track_submission(executor, func, *args):
            nonlocal calls
            calls += 1
            if calls == 1:
                submitted.set()
            return real_run_in_executor(executor, func, *args)

        def _settle(*operation) -> None:
            operations.append(operation)
            settled.set()

        loop.run_in_executor = _track_submission
        task = asyncio.create_task(
            settle_durable_claims(
                [("drop", "delegation", "claim")],
                _settle,
            )
        )
        while not submitted.is_set():
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        unblock.set()
        await asyncio.shield(blocker)
        while not settled.is_set():
            await asyncio.sleep(0)

    try:
        asyncio.run(_exercise())
    finally:
        pool.shutdown(wait=True)
    assert operations == [("drop", "delegation", "claim")]


def test_unresolvable_async_event_is_consumed_once_and_dropped(
    monkeypatch, isolated_registry, caplog,
):
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    event = _async_event("deleg_unresolvable")
    event["session_key"] = ""
    _persist_pending_completion(event)
    isolated.put(event)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    with caplog.at_level("WARNING", logger="gateway.run"):
        asyncio.run(runner._async_delegation_watcher(interval=0))

    import agent.subagents.background as async_delegation

    adapter.handle_message.assert_not_awaited()
    assert isolated.empty()
    assert async_delegation.get_durable_delegation("deleg_unresolvable")["delivery_state"] == "dropped"
    warnings = [record.message for record in caplog.records if "Dropping async delegation deleg_unresolvable" in record.message]
    assert len(warnings) == 1


def test_unresolvable_async_drop_settles_off_the_event_loop(
    monkeypatch, isolated_registry,
):
    """The terminal drop settle writes state.db, so it must run in a worker thread."""
    import threading

    import agent.subagents.background as async_delegation

    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    event = _async_event("deleg_unresolvable_off_loop")
    event["session_key"] = ""
    _persist_pending_completion(event)
    isolated.put(event)

    loop_threads: list[int] = []
    drop_threads: list[int] = []
    real_drop = async_delegation.drop_completion_delivery

    def _recording_drop(delegation_id, claim_id):
        drop_threads.append(threading.get_ident())
        return real_drop(delegation_id, claim_id)

    monkeypatch.setattr(async_delegation, "drop_completion_delivery", _recording_drop)
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    _stop_after_sleeps(monkeypatch, runner, count=2)

    async def _run() -> None:
        loop_threads.append(threading.get_ident())
        await runner._async_delegation_watcher(interval=0)

    asyncio.run(_run())

    assert drop_threads, "the unresolvable completion was never settled"
    assert loop_threads[0] not in drop_threads
    assert async_delegation.get_durable_delegation("deleg_unresolvable_off_loop")["delivery_state"] == "dropped"


def test_resolvable_async_event_without_adapter_remains_retryable(
    monkeypatch, isolated_registry,
):
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    event = _async_event("deleg_transient_route")
    _persist_pending_completion(event)
    isolated.put(event)

    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    runner.adapters = {}
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    import agent.subagents.background as async_delegation

    assert not isolated.empty()
    row = async_delegation.get_durable_delegation("deleg_transient_route")
    assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)


def test_raw_api_session_async_event_routes_to_api_dispatcher(
    monkeypatch, isolated_registry,
):
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    event = _async_event("deleg_raw_api")
    event["session_key"] = "raw-api-session-42"
    event.pop("origin_profile", None)
    isolated.put(event)

    api_adapter = SimpleNamespace(handle_message=AdmittingHandler(), _ensure_store=lambda: object())
    runner = _runner(api_adapter)
    runner.adapters = {Platform.API_SERVER: api_adapter}
    runner._self_post_api_server = AsyncMock(return_value=True)
    monkeypatch.setattr("gateway.wake.adapter_supports_push", lambda _adapter: False)
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    runner._self_post_api_server.assert_awaited_once()
    assert runner._self_post_api_server.await_args.args[2] == "raw-api-session-42"
    assert isolated.empty()


@pytest.mark.parametrize(
    ("session_key", "store_fails"),
    [
        # Platform plugin disabled or not loaded yet: Platform()/is_registered rejects it.
        ("agent:main:unregistered_plugin_platform:dm:12345", False),
        # Resolvable only through the session store, which failed this tick.
        ("agent:main:store-only-session", True),
    ],
    ids=["unregistered-platform", "session-store-failure"],
)
def test_routed_async_event_with_unresolved_source_remains_retryable(
    monkeypatch, isolated_registry, session_key, store_fails,
):
    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    event = _async_event("deleg_unresolved_source")
    event["session_key"] = session_key
    _persist_pending_completion(event)
    isolated.put(event)

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    if store_fails:
        def _store_down():
            raise OSError("session store unavailable")

        runner.session_store = SimpleNamespace(_ensure_loaded=_store_down, _entries={})
    _stop_after_sleeps(monkeypatch, runner, count=2)

    asyncio.run(runner._async_delegation_watcher(interval=0))

    import agent.subagents.background as async_delegation

    adapter.handle_message.assert_not_awaited()
    assert [isolated.get_nowait()["delegation_id"]] == ["deleg_unresolved_source"]
    row = async_delegation.get_durable_delegation("deleg_unresolved_source")
    assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["route-free", "closed-parent"])
@pytest.mark.parametrize("event_kind", ["lifecycle", "task_failure", "terminal_fallback"])
async def test_terminal_drop_sql_failure_retries_exact_event(monkeypatch, isolated_registry, route, event_kind):
    """A real SQL rejection is not a terminal receipt, and must preserve the queue copy."""
    import agent.subagents.background as ad

    evt = _async_event("drop_sql_failure")
    if route == "route-free":
        evt["session_key"] = ""
    else:
        evt["parent_session_id"] = "closed-parent"
    _persist_pending_completion(evt)
    if event_kind != "lifecycle":
        if event_kind == "task_failure":
            evt.update(task_failure_notice=True, is_batch=True, status="running")
        ad._persist_outbox_event(evt, None, event_kind=event_kind)
    table = "async_delegations" if event_kind == "lifecycle" else "async_delegation_events"
    key = "delegation_id" if event_kind == "lifecycle" else "event_id"
    identity = evt["delegation_id"] if event_kind == "lifecycle" else evt["_delivery_event_id"]
    with ad._DB_LOCK, ad._transaction() as conn:
        conn.execute(f"""CREATE TRIGGER reject_terminal_drop BEFORE UPDATE ON {table}
            WHEN NEW.delivery_state='dropped'
            BEGIN SELECT RAISE(ABORT, 'temporary ledger write failure'); END""")

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    if route == "closed-parent":
        runner.session_store.persistence = SimpleNamespace(
            aio=SimpleNamespace(sessions=SimpleNamespace(get=AsyncMock(return_value=None))))
    isolated_registry.completion_queue.put(evt)
    _stop_after_sleeps(monkeypatch, runner, count=2, minutes_apart=True)
    await runner._async_delegation_watcher(interval=0)
    with ad._DB_LOCK, ad._transaction() as conn:
        state = conn.execute(f"SELECT delivery_state, delivery_attempts, delivery_claim FROM {table} WHERE {key}=?", (identity,)).fetchone()
        conn.execute("DROP TRIGGER reject_terminal_drop")
    assert state == ("pending", 0, None)
    assert list(isolated_registry.completion_queue.queue) == [evt]
    adapter.handle_message.assert_not_awaited()

    runner._running = True
    _stop_after_sleeps(monkeypatch, runner, count=2, minutes_apart=True)
    await runner._async_delegation_watcher(interval=0)
    assert isolated_registry.completion_queue.empty()
    with ad._DB_LOCK, ad._transaction() as conn:
        assert conn.execute(f"SELECT delivery_state FROM {table} WHERE {key}=?", (identity,)).fetchone() == ("dropped",)
        if event_kind != "lifecycle":
            assert conn.execute("SELECT delivery_state FROM async_delegations WHERE delegation_id=?", (evt["delegation_id"],)).fetchone() == ("pending",)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["drop-sql", "claim-sql"])
async def test_mixed_group_retains_only_unsettled_real_delivery(monkeypatch, isolated_registry, failure):
    """Settled siblings leave the mutable retry group even when another drop cannot finish."""
    import agent.subagents.background as ad

    unsettled, delivered, settled = [_async_event(name) for name in ("unsettled", "delivered", "settled")]
    unsettled["session_key"] = settled["session_key"] = ""
    for evt in (unsettled, delivered, settled):
        _persist_pending_completion(evt)
    if failure == "drop-sql":
        when = "NEW.delivery_state='dropped'"
    else:
        when = "NEW.delivery_claim IS NOT NULL"
    with ad._DB_LOCK, ad._transaction() as conn:
        conn.execute(f"""CREATE TRIGGER reject_unsettled BEFORE UPDATE ON async_delegations
            WHEN NEW.delegation_id='unsettled' AND {when}
            BEGIN SELECT RAISE(ABORT, 'temporary ledger write failure'); END""")
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    group = [unsettled, delivered, settled]
    assert await runner._deliver_async_delegation_group_scoped(group) is False
    assert group == [unsettled]
    assert [ad.get_durable_delegation(evt["delegation_id"])["delivery_state"] for evt in (unsettled, delivered, settled)] == ["pending", "delivered", "dropped"]
    adapter.handle_message.assert_awaited_once()
    with ad._DB_LOCK, ad._transaction() as conn:
        conn.execute("DROP TRIGGER reject_unsettled")
    assert await runner._deliver_async_delegation_group_scoped(group) is None
    assert group == []
    assert ad.get_durable_delegation("unsettled")["delivery_state"] == "dropped"
    adapter.handle_message.assert_awaited_once()


@pytest.mark.parametrize("field,value", [
    ("session_key", "agent:broken"), ("parent_session_id", "owner-unavailable"),
    ("platform", "telegram"), ("chat_id", "123"), ("user_id", "456"),
])
def test_partial_route_hints_are_not_terminal(monkeypatch, isolated_registry, field, value):
    import agent.subagents.background as ad

    evt = _async_event("partial_route")
    evt["session_key"] = ""
    evt[field] = value
    _persist_pending_completion(evt)
    isolated_registry.completion_queue.put(evt)
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    _stop_after_sleeps(monkeypatch, runner, count=3)
    asyncio.run(runner._async_delegation_watcher(interval=0))
    row = ad.get_durable_delegation(evt["delegation_id"])
    assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)
    assert list(isolated_registry.completion_queue.queue) == [evt]


def test_route_free_outbox_siblings_drop_exact_rows_without_restart_replay(monkeypatch, isolated_registry):
    import agent.subagents.background as ad

    lifecycle = _async_event("route_free_outbox")
    lifecycle["session_key"] = ""
    _persist_pending_completion(lifecycle)
    events = []
    for kind in ("task_failure", "terminal_fallback"):
        evt = dict(lifecycle)
        if kind == "task_failure":
            evt.update(task_failure_notice=True, is_batch=True, status="running",
                       results=[{"task_index": 0, "status": "error", "error": "failed"}])
        ad._persist_outbox_event(evt, None, event_kind=kind)
        events.append(evt)
        isolated_registry.completion_queue.put(evt)
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    _stop_after_sleeps(monkeypatch, runner, count=3)
    asyncio.run(runner._async_delegation_watcher(interval=0))
    assert isolated_registry.completion_queue.empty()
    with ad._DB_LOCK, ad._transaction() as conn:
        assert conn.execute("SELECT event_id, delivery_state FROM async_delegation_events ORDER BY event_id").fetchall() == sorted((evt["_delivery_event_id"], "dropped") for evt in events)
    assert ad.get_durable_delegation(lifecycle["delegation_id"])["delivery_state"] == "pending"
    restored = queue.Queue()
    ad.restore_undelivered_completions(restored)
    # The lifecycle is independently pending, but neither dropped outbox identity may replay.
    assert not any(evt.get("_delivery_event_id") in {e["_delivery_event_id"] for e in events} for evt in restored.queue)


@pytest.mark.asyncio
async def test_primary_claim_failure_defers_already_claimed_batch_siblings(isolated_registry, monkeypatch):
    """A batch whose primary loses its claim must refund sibling claims before replaying them."""
    primary = _async_event("deleg_primary_lost")
    sibling = _async_event("deleg_sibling_claimed")
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    claim = runner._CompletionClaim(delegation_id=primary["delegation_id"], proceed=False)
    monkeypatch.setattr(runner, "_preflight_completion_delivery", AsyncMock(return_value=claim))
    settled = []

    async def _settle(operations, **_kwargs):
        settled.extend(operations)

    runner._settle_durable_claims = _settle
    assert await runner._deliver_completion_notification_scoped(
        "completion", primary, sibling_claims=[(sibling, "sibling-claim")],
    ) is None
    assert settled == [
        ("release", primary["delegation_id"], ""),
        ("defer", sibling["delegation_id"], "sibling-claim"),
    ]


@pytest.mark.asyncio
async def test_failed_batch_injection_still_releases_delivered_sibling_claims(isolated_registry, monkeypatch):
    """Only an unattempted primary refunds siblings; a failed injection still spends their attempt."""
    primary = _async_event("deleg_primary_failed")
    sibling = _async_event("deleg_sibling_failed")
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    claim = runner._CompletionClaim(delegation_id=primary["delegation_id"], claim_id="primary-claim")
    monkeypatch.setattr(runner, "_preflight_completion_delivery", AsyncMock(return_value=claim))
    runner._inject_watch_notification = AsyncMock(return_value=False)
    settled = []

    async def _settle(operations, **_kwargs):
        settled.extend(operations)

    runner._settle_durable_claims = _settle
    assert await runner._deliver_completion_notification_scoped(
        "completion", primary, sibling_claims=[(sibling, "sibling-claim")],
    ) is False
    assert settled == [
        ("release", primary["delegation_id"], "primary-claim"),
        ("release", sibling["delegation_id"], "sibling-claim"),
    ]


def test_sibling_claim_failure_refunds_prior_partial_claims(monkeypatch):
    """A later claim error must not strand claims already taken in the same worker hop."""
    from gateway import run_notifications_ledger as ledger
    import agent.subagents.background as async_delegation

    events = [_async_event("deleg_partial_0"), _async_event("deleg_partial_1")]
    refunded = []
    calls = 0

    def _claim(evt, _consumer):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("later sibling claim failed")
        return "claim-0"

    monkeypatch.setattr(async_delegation, "claim_event_delivery", _claim)
    monkeypatch.setattr(
        async_delegation, "defer_completion_delivery",
        lambda delegation_id, claim_id: refunded.append((delegation_id, claim_id)) or True,
    )

    async def _exercise():
        with pytest.raises(RuntimeError, match="later sibling claim failed"):
            await ledger.claim_siblings_off_loop(
                [(events[0], "first"), (events[1], "second")], "batch",
            )

    asyncio.run(_exercise())
    assert refunded == [("deleg_partial_0", "claim-0")]


def test_cancelled_primary_delivery_refunds_all_claimed_batch_rows(monkeypatch, isolated_registry):
    """Cancellation after sibling and primary claims are held refunds every row without spending attempts."""
    import agent.subagents.background as async_delegation

    events = [_distinct_async_event(f"deleg_cancel_batch_{i}") for i in range(2)]
    for event in events:
        _persist_pending_completion(event)

    entered = asyncio.Event()
    blocked = asyncio.Event()

    async def _blocked_injection(_event):
        entered.set()
        await blocked.wait()

    adapter = SimpleNamespace(handle_message=AdmittingHandler(side_effect=_blocked_injection))
    runner = _runner(adapter)

    async def _exercise():
        task = asyncio.create_task(
            runner._deliver_async_delegation_group([dict(event) for event in events])
        )
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_exercise())

    for event in events:
        row = async_delegation.get_durable_delegation(event["delegation_id"])
        assert row is not None
        assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)
        assert async_delegation.claim_completion_delivery(
            event["delegation_id"], f"next-consumer:{event['delegation_id']}",
        )


def test_lost_primary_claim_refunds_requeued_batch_siblings(monkeypatch, isolated_registry):
    """Ledger-backed: siblings requeued because the primary lost its claim keep their attempts."""
    import agent.subagents.background as async_delegation

    events = [_distinct_async_event(f"deleg_lost_primary_{i}") for i in range(2)]
    for event in events:
        _persist_pending_completion(event)
    assert async_delegation.claim_completion_delivery(events[0]["delegation_id"], "other-consumer")
    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    runner._completion_delivery_ready = AsyncMock(return_value=True)

    group = [dict(e) for e in events]
    # The fork's batch returns False with the unattempted sibling left as the watcher's retry payload.
    assert asyncio.run(runner._deliver_async_delegation_group(group)) is False
    assert [evt["delegation_id"] for evt in group] == [events[1]["delegation_id"]]

    adapter.handle_message.assert_not_awaited()
    row = async_delegation.get_durable_delegation(events[1]["delegation_id"])
    assert row is not None
    assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 0)
    assert async_delegation.claim_completion_delivery(events[1]["delegation_id"], "next-consumer")


@pytest.mark.parametrize("outcome", ["refused", "unrouted", "failed", "cancelled"])
def test_unadmitted_delivery_unpublishes_its_admission_claim(monkeypatch, isolated_registry, outcome):
    """Admission claims are published before injection; every non-admitted exit (refusal, no route,
    transport failure, cancellation mid-injection) must still forget them once its refund settles,
    or a later owner retry could reopen a row this delivery no longer holds."""
    from gateway.wake import WakeNotAccepted
    import agent.subagents.background as async_delegation

    event = _distinct_async_event(f"deleg_unpublish_{outcome}")
    _persist_pending_completion(event)
    entered = asyncio.Event()

    async def _inject(evt, *_args, **_kwargs):
        with runner._completion_delivery_lock:
            assert evt["delegation_id"] in runner._pending_completion_acks()
        entered.set()
        if outcome == "refused":
            raise WakeNotAccepted("busy")
        if outcome == "cancelled":
            await asyncio.Event().wait()
        return None if outcome == "unrouted" else False

    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    runner._completion_delivery_ready = AsyncMock(return_value=True)
    runner._inject_watch_notification = lambda _text, evt, **kw: _inject(evt, **kw)

    async def _exercise():
        task = asyncio.create_task(runner._deliver_completion_notification_scoped("completion", dict(event)))
        await entered.wait()
        if outcome == "cancelled":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            for _ in range(300):
                with runner._completion_delivery_lock:
                    if not runner._pending_completion_acks():
                        return
                await asyncio.sleep(0.01)
        else:
            await task

    asyncio.run(_exercise())
    with runner._completion_delivery_lock:
        assert runner._pending_completion_acks() == {}
    row = async_delegation.get_durable_delegation(event["delegation_id"])
    spent = 1 if outcome in ("unrouted", "failed") else 0  # release spends; defer refunds
    assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", spent)


def test_settle_callback_runs_after_worker_even_if_settle_raises_or_caller_cancels():
    """``on_settled`` fires once, from the worker, after the last settle, never at cancellation."""
    import threading

    from gateway.run_notifications_ledger import settle_durable_claims

    entered, proceed = threading.Event(), threading.Event()
    trace = []

    def _settle(kind, delegation_id, claim_id):
        entered.set()
        assert proceed.wait(5)
        trace.append(claim_id)
        raise RuntimeError("settle blew up")

    async def _exercise():
        task = asyncio.create_task(settle_durable_claims(
            [("complete", "d1", "c1")], _settle, on_settled=lambda: trace.append("settled"),
        ))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert trace == []  # cancellation alone must not run the callback
        proceed.set()
        for _ in range(300):
            if trace == ["c1", "settled"]:
                return
            await asyncio.sleep(0.01)

    asyncio.run(_exercise())
    assert trace == ["c1", "settled"]


def test_settle_callback_runs_when_no_claims_need_settling():
    from gateway.run_notifications_ledger import settle_durable_claims

    calls = []

    async def _exercise():
        await settle_durable_claims([("complete", "d", "")], on_settled=lambda: calls.append("empty"))

    asyncio.run(_exercise())
    assert calls == ["empty"]


def test_settle_callback_follows_fallback_settle_when_executor_is_gone():
    """A shut-down executor must still durably settle claims before the callback unpublishes them."""
    import concurrent.futures
    import threading

    from gateway.run_notifications_ledger import settle_durable_claims

    calls = []
    done = threading.Event()

    def _on_settled() -> None:
        calls.append("gone")
        done.set()

    async def _exercise():
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        asyncio.get_running_loop().set_default_executor(pool)
        pool.shutdown(wait=True)
        await settle_durable_claims(
            [("complete", "d", "c")], lambda *_: calls.append("ran"), on_settled=_on_settled,
        )

    asyncio.run(_exercise())
    assert done.wait(5)
    assert calls == ["ran", "gone"]


def test_settle_callback_does_not_run_when_no_settle_can_start(monkeypatch):
    """A worker that cannot start has not settled anything, so it must not unpublish claims."""
    import threading

    from gateway import run_notifications_ledger as ledger

    calls = []

    def _no_thread(*_args, **_kwargs):
        thread = threading.Thread(target=lambda: None)
        thread.start = MagicMock(side_effect=RuntimeError("can't start new thread"))
        return thread

    monkeypatch.setattr(ledger, "spawn_context_thread", _no_thread)

    async def _exercise():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "run_in_executor", MagicMock(side_effect=RuntimeError("executor gone")))
        with pytest.raises(RuntimeError, match="can't start new thread"):
            await ledger.settle_durable_claims(
                [("complete", "d", "c")], lambda *_: calls.append("ran"), on_settled=lambda: calls.append("gone"),
            )

    asyncio.run(_exercise())
    assert calls == []
