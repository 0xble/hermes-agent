"""A rejected background batch retains synchronous cancellation ownership."""

from __future__ import annotations

import json
import queue
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from agent.interrupt_control import InterruptControlMixin
from agent.turn_context import _bind_interrupt_scope
from agent.subagents import background as async_delegation
import agent.subagents.batch as dispatch_module
from agent.subagents.batch import _Batch, _dispatch_background
from tools.context import is_interrupted, set_interrupt
from terminal_backends.process_registry import process_registry


class _Parent(InterruptControlMixin):
    def __init__(self):
        self.session_id = "capacity-interrupt-parent"
        self._active_children = []
        self._active_children_lock = threading.Lock()
        self._execution_thread_id = None
        self._interrupt_requested = False
        self._hard_interrupt_requested = threading.Event()
        self.quiet_mode = True


class _ControlledChild(_Parent):
    """Replace model work while retaining real interrupt and worker-start semantics."""

    def __init__(self):
        super().__init__()
        self.session_id = "capacity-interrupt-child"
        self._delegate_role = "leaf"
        self._delegate_depth = 1
        self._delegate_saved_tool_names = []
        self._credential_pool = None
        self._subagent_id: str | None = None
        self.tool_progress_callback = None
        self.model = "test-model"
        self.started = threading.Event()
        self.stop_received = threading.Event()
        self.unwinding = threading.Event()
        self.allow_finish = threading.Event()
        self.finished = threading.Event()
        self.closed = threading.Event()
        self.close_count = 0
        self.closed_while_running = False
        self.observed_interrupt = None

    def interrupt(self, message=None, **kwargs):
        accepted = super().interrupt(message, **kwargs)
        self.stop_received.set()
        return accepted

    def hard_interrupt(self, message=None, **kwargs):
        super().hard_interrupt(message, **kwargs)
        self.stop_received.set()

    def run_conversation(self, **_kwargs):
        # A stop can arrive before this thread exists. Use the real turn-start
        # binding so the pending agent interrupt must reach the tool thread too.
        _bind_interrupt_scope(self, lambda: SimpleNamespace(_set_interrupt=set_interrupt))
        self.started.set()
        try:
            assert self.stop_received.wait(30), "child never received cancellation"
            assert self._interrupt_requested
            assert is_interrupted(), "stop did not reach the child execution thread"
            self.observed_interrupt = (
                self._interrupt_message, self._hard_interrupt_requested.is_set(),
            )
            self.unwinding.set()
            assert self.allow_finish.wait(30), "test did not release child cleanup"
            return {
                "final_response": "", "completed": False, "interrupted": True,
                "api_calls": 0, "messages": [],
            }
        finally:
            self.clear_interrupt()
            self.finished.set()

    def get_activity_summary(self):
        return {"api_call_count": 0}

    def close(self):
        self.closed_while_running |= self.started.is_set() and not self.finished.is_set()
        self.close_count += 1
        self.closed.set()


def _batch(parent, *children):
    tasks = [{"goal": f"wait until cancelled {i}"} for i in range(len(children))]
    parent._active_children.extend(children)
    return _Batch(
        task_list=tasks, children=[(i, tasks[i], child) for i, child in enumerate(children)], parent_agent=parent,
        creds={"model": children[0].model}, context=None, top_role="leaf", max_children=len(children),
        live_deleg_id=None, live_writers=[], live_paths=[], origin_wake_sid="",
        origin_ui_session_id="", origin_owner_transport=None,
        origin_owner_session_record=None, origin_session_history_delivery=False, overall_start=time.monotonic(),
    )


@pytest.fixture
def registry_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_IGNORE_USER_CONFIG", raising=False)
    (tmp_path / "config.yaml").write_text(
        "delegation:\n  max_concurrent_children: 1\n  worktree_isolation: false\n",
        encoding="utf-8",
    )
    async_delegation._reset_for_tests()
    completion_queue = queue.Queue()
    monkeypatch.setattr(process_registry, "completion_queue", completion_queue)
    yield completion_queue
    # Test bodies release their gates and join their workers before registry teardown.
    if async_delegation._executor is not None:
        async_delegation._executor.shutdown(wait=True)
    async_delegation._reset_for_tests()


def test_sync_fallback_serializes_unexpected_result_values(monkeypatch):
    parent, child = _Parent(), _ControlledChild()
    batch = _batch(parent, child)
    monkeypatch.setattr(
        dispatch_module,
        "_execute_and_aggregate",
        lambda _batch: {"results": [{"summary": object()}]},
    )

    result = json.loads(dispatch_module._run_sync_with_note(batch, "schedule_failure"))

    assert isinstance(result["results"][0]["summary"], str)
    assert result["note"] == dispatch_module._SYNC_FALLBACK_NOTES["schedule_failure"]


def test_early_terminal_unit_is_handled_without_sync_rerun(registry_state, monkeypatch):
    parent, child = _Parent(), _ControlledChild()
    batch = _batch(parent, child)
    worker_runs = []

    def early_dispatch(*_args, **_kwargs):
        worker_runs.append("async")
        return {"status": "completed", "accepted": True, "delegation_id": "early-unit"}

    def sync_fallback(*_args, **_kwargs):
        worker_runs.append("sync")
        return {"results": [{"task_index": 0, "status": "completed"}]}

    monkeypatch.setattr(dispatch_module, "_dispatch_unit", early_dispatch)
    monkeypatch.setattr(dispatch_module, "_execute_and_aggregate", sync_fallback)
    result = json.loads(_dispatch_background(batch))

    assert result["status"] == "dispatched"
    assert worker_runs == ["async"]
    dispatch_module._restore_parent_cancellation(batch)


def test_submit_error_after_driver_start_never_replays_inline(registry_state, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    parent, child = _Parent(), _ControlledChild()
    batch = _batch(parent, child)
    did = batch.live_deleg_id = "deleg_submit_error_after_driver_start"
    calls = []
    callbacks_done = threading.Event()

    def converse(**kwargs):
        calls.append(kwargs["user_message"])
        child.started.set()
        if len(calls) == 1:
            assert child.allow_finish.wait(10)
        return {"final_response": "completed once", "completed": True, "api_calls": 1, "messages": []}

    monkeypatch.setattr(child, "run_conversation", converse)
    with ThreadPoolExecutor(max_workers=1) as executor:
        class RaiseAfterStartExecutor:
            def submit(self, *args, **kwargs):
                executor.submit(*args, **kwargs)
                assert child.started.wait(10)
                raise RuntimeError("submit failed after its callable started")

        monkeypatch.setattr(async_delegation, "_get_executor", lambda _capacity: RaiseAfterStartExecutor())
        try:
            result = json.loads(_dispatch_background(batch))
            assert calls == [batch.task_list[0]["goal"]], (
                "a submit exception after actual driver start must not replay the same child inline"
            )
            assert result["status"] == "dispatched"
            with async_delegation._records_lock:
                future = async_delegation._records[did]["_future"]
            assert future is not None and not future.done()
            future.add_done_callback(lambda _future: callbacks_done.set())
            pending = async_delegation.get_durable_delegation(did)
            assert pending is not None and pending["state"] == "running"
            assert pending["unit_execution"] == {}
            assert registry_state.empty(), "an active driver must not publish a scheduling-failure outcome"
            child.allow_finish.set()
            future.result(timeout=10)
            assert callbacks_done.wait(10)
            event = registry_state.get(timeout=10)
            assert event["delegation_id"] == did and event["results"][0]["summary"] == "completed once"
            assert registry_state.empty()
            finished = async_delegation.get_durable_delegation(did)
            assert finished is not None and finished["unit_execution"]["checkpoint"] == "finished_unit"
            assert finished["child_execution"]["0"]["checkpoint"] == "finished_child"
            assert calls == [batch.task_list[0]["goal"]]
        finally:
            child.allow_finish.set()


@pytest.mark.parametrize("rejection", ["no_async", "schedule_failure", "partial_schedule_failure", "capacity"])
@pytest.mark.parametrize("stop_timing", ["running", "during_admission"])
@pytest.mark.parametrize("stop_kind", ["soft", "hard"])
def test_rejected_background_child_stops_with_parent(
    registry_state, monkeypatch, tmp_path, rejection, stop_timing, stop_kind,
):
    parent, child = _Parent(), _ControlledChild()
    background_child = pending_child = None
    if rejection == "partial_schedule_failure":
        # Three independent units: one accepted, one rejected, one not yet submitted.
        # The model-facing batch width is legal under the configured limit.
        (tmp_path / "config.yaml").write_text(
            "delegation:\n  max_concurrent_children: 3\n  worktree_isolation: false\n"
            "  independent_completions: true\n",
            encoding="utf-8",
        )
        background_child, pending_child = _ControlledChild(), _ControlledChild()
        background_child.session_id += "-background"
        pending_child.session_id += "-pending"
        batch = _batch(parent, background_child, child, pending_child)
    else:
        batch = _batch(parent, child)
    occupied = threading.Event()
    release_occupier = threading.Event()
    admission_started = threading.Event()
    continue_admission = threading.Event()
    outcome = Future()

    def occupy_slot():
        occupied.set()
        assert release_occupier.wait(30)
        return {"status": "completed", "summary": "slot released"}

    if rejection == "capacity":
        monkeypatch.setattr("agent.subagents.config._get_max_queued_delegations", lambda: 0)
        accepted = async_delegation.dispatch_async_delegation(
            goal="occupy the only slot", context=None, toolsets=None, role="leaf",
            model=child.model, session_key="other-session", runner=occupy_slot,
            max_async_children=1,
        )
        assert accepted["status"] == "dispatched"
        assert occupied.wait(5)
    elif rejection == "schedule_failure":
        class RejectingExecutor:
            def submit(self, *_args, **_kwargs):
                raise RuntimeError("executor shut down")

        monkeypatch.setattr(async_delegation, "_get_executor", lambda _n: RejectingExecutor())
    elif rejection == "no_async":
        def pause_no_async(*_args, oneshot_session=None):
            admission_started.set()
            assert continue_admission.wait(5)

        monkeypatch.setattr(dispatch_module, "_resolve_async_wake_sid", pause_no_async)
    else:
        executor = async_delegation._get_executor(3)

        class PartiallyRejectingExecutor:
            submitted = 0

            def submit(self, *args, **kwargs):
                self.submitted += 1
                if self.submitted == 2:
                    raise RuntimeError("unit submission failed")
                return executor.submit(*args, **kwargs)

        partial_executor = PartiallyRejectingExecutor()
        monkeypatch.setattr(async_delegation, "_get_executor", lambda _n: partial_executor)

    dispatch = async_delegation.dispatch_async_delegation_batch
    admissions = 0
    accepted_ids = []

    def pause_admission(**kwargs):
        nonlocal admissions
        admissions += 1
        rejected_admission = 2 if background_child is not None else 1
        if admissions == rejected_admission:
            admission_started.set()
            assert continue_admission.wait(5)
        result = dispatch(**kwargs)
        if result.get("status") == "dispatched":
            accepted_ids.append(result["delegation_id"])
        return result

    monkeypatch.setattr(async_delegation, "dispatch_async_delegation_batch", pause_admission)

    def run_dispatch():
        try:
            outcome.set_result(json.loads(_dispatch_background(batch)))
        except BaseException as exc:
            outcome.set_exception(exc)

    worker = threading.Thread(target=run_dispatch, daemon=True)
    worker.start()
    try:
        assert admission_started.wait(5)
        if background_child is not None:
            assert background_child.started.wait(5)
        request_stop = parent.hard_interrupt if stop_kind == "hard" else parent.interrupt
        stop_message = "user correction or stop request"
        if stop_timing == "during_admission":
            request_stop(stop_message)
        continue_admission.set()
        if rejection == "capacity":
            if stop_timing == "running":
                request_stop(stop_message)
            result = outcome.result(timeout=5)
            assert result["status"] == "rejected"
            assert result["rejected_units"]
            assert not child.started.is_set()
            assert child.closed.wait(5)
            assert child.close_count == 1
            assert not child.closed_while_running
            assert parent._active_children == []
            return
        assert child.started.wait(5)
        assert not getattr(child, "_delegation_unit_id", None)
        if background_child is not None:
            assert getattr(background_child, "_delegation_unit_id", None) == accepted_ids[0]
        if stop_timing == "running":
            request_stop(stop_message)

        assert child.stop_received.wait(5), "fallback lost parent cancellation ownership"
        assert child.unwinding.wait(5)
        assert child.observed_interrupt == (stop_message, stop_kind == "hard")
        if background_child is not None:
            assert not background_child.stop_received.is_set()
            assert pending_child.stop_received.is_set(), "unsubmitted unit lost parent cancellation ownership"
            assert not pending_child.started.is_set()
        assert not outcome.done(), "dispatch returned while its child still owned resources"
        from tools import async_delegation_completion as execution
        assert not execution.seal_execution("", child_session_id=child.session_id), (
            "no durable row or a failed admission cannot prove that an inline driver finished"
        )
        assert child.close_count == 0
        child.allow_finish.set()
        result = outcome.result(timeout=5)
        if background_child is None:
            assert "SYNCHRONOUSLY" in result["note"]
            assert result["results"][0]["status"] == "interrupted"
        else:
            assert result["status"] == "dispatched"
            assert result["inline_results"][0]["status"] == "interrupted"
            assert not background_child.stop_received.is_set()
            assert pending_child.unwinding.wait(5)
            assert pending_child.observed_interrupt == (stop_message, stop_kind == "hard")
        assert child.finished.is_set()
        assert child.close_count == 1
        assert not child.closed_while_running
        assert parent._active_children == []
        assert not execution.seal_execution("", child_session_id=child.session_id), (
            "inline cleanup without a durable unit-driver checkpoint must remain unknown"
        )
    finally:
        continue_admission.set()
        if not child.finished.is_set():
            child.hard_interrupt("test teardown")
        child.allow_finish.set()
        worker.join(timeout=5)
        release_occupier.set()
        if background_child is not None:
            async_delegation.interrupt_for_session(parent_session_id=parent.session_id)
            for extra in (background_child, pending_child):
                extra.allow_finish.set()
                assert extra.closed.wait(5)
                assert extra.finished.is_set()
                assert extra.close_count == 1
                assert not extra.closed_while_running
            completed_ids = {registry_state.get(timeout=5)["delegation_id"] for _ in accepted_ids}
            assert completed_ids == set(accepted_ids)
        if rejection == "capacity":
            completion = registry_state.get(timeout=5)
            assert completion["delegation_id"] == accepted["delegation_id"]
        assert not worker.is_alive()


@pytest.mark.parametrize("count,independent", [(1, False), (3, False), (3, True)])
def test_a_turn_stop_during_registration_leaves_the_registered_children_running(
    registry_state, monkeypatch, tmp_path, count, independent,
):
    """Once the ledger shows the round running, a turn stop must miss its children (single, grouped or split);
    only session cancellation reaches them."""
    (tmp_path / "config.yaml").write_text(
        "delegation:\n  max_concurrent_children: 3\n  worktree_isolation: false\n"
        f"  independent_completions: {str(independent).lower()}\n", encoding="utf-8")
    parent, children = _Parent(), [_ControlledChild() for _ in range(count)]
    for i, child in enumerate(children):
        child.session_id += f"-{i}"
    committed, release = threading.Event(), threading.Event()
    prune = async_delegation._prune_durable_records

    def pause_after_commit():
        committed.set()
        assert release.wait(5)
        prune()

    monkeypatch.setattr(async_delegation, "_prune_durable_records", pause_after_commit)
    outcome = Future()
    worker = threading.Thread(target=lambda: outcome.set_result(json.loads(_dispatch_background(_batch(parent, *children)))),
                              daemon=True)
    worker.start()
    units = count if independent else 1
    try:
        assert committed.wait(5)
        parent.hard_interrupt("stop the current parent turn")
        release.set()
        assert outcome.result(timeout=5)["status"] == "dispatched"
        assert all(child.started.wait(5) for child in children)
        assert not any(child.stop_received.is_set() for child in children)
        assert async_delegation.interrupt_for_session(parent_session_id=parent.session_id) == units
        assert all(child.unwinding.wait(5) for child in children)
    finally:
        release.set()
        for child in children:
            if not child.finished.is_set():
                child.hard_interrupt("test teardown")
            child.allow_finish.set()
        worker.join(timeout=5)
        assert all(child.closed.wait(5) for child in children)
        assert len({registry_state.get(timeout=5)["delegation_id"] for _ in range(units)}) == units


def test_accepted_background_child_keeps_registry_cancellation_ownership(registry_state):
    parent, child = _Parent(), _ControlledChild()
    try:
        result = json.loads(_dispatch_background(_batch(parent, child)))
        assert result["status"] == "dispatched"
        assert child.started.wait(5)
        parent.interrupt()
        # Parent interrupt fan-out is synchronous; observing it return establishes
        # that a detached child did not receive it without a timing-based wait.
        assert parent._interrupt_requested
        assert not child.stop_received.is_set()
        assert not child.finished.is_set()
        parent.hard_interrupt("stop the current parent turn")
        assert parent._hard_interrupt_requested.is_set()
        assert not child.stop_received.is_set()
        assert async_delegation.interrupt_for_session(parent_session_id=parent.session_id) == 1
        assert child.unwinding.wait(5)
        assert child.observed_interrupt[1] is True
        assert child.close_count == 0
        child.allow_finish.set()
        completion = registry_state.get(timeout=5)
        assert completion["delegation_id"] == result["delegation_id"]
        assert completion["results"][0]["status"] == "interrupted"
        assert child.finished.is_set()
        assert child.close_count == 1
        assert not child.closed_while_running
        assert parent._active_children == []
    finally:
        if not child.finished.is_set():
            child.hard_interrupt("test teardown")
        child.allow_finish.set()
        assert child.closed.wait(5)


def test_queued_cancellation_closes_delegation_metrics(monkeypatch, registry_state):
    import agent.subagents.batch as dispatch_mod
    from hermes_cli.observability.shared_metrics_loop import begin_delegation_run

    release = threading.Event()
    occupied = async_delegation.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    parent, child = _Parent(), _ControlledChild()
    batch = _batch(parent, child)
    finished = []
    monkeypatch.setattr(
        dispatch_mod,
        "finish_delegation_unit",
        lambda call_key, results, *, background: finished.append((call_key, results, background)),
    )
    begin_delegation_run(batch.task_list, subagents=1, depth=1)
    result = json.loads(_dispatch_background(batch))
    assert result["status"] == "queued"
    assert async_delegation.interrupt_delegation(result["delegation_id"], reason="metrics cleanup")
    assert finished and finished[0][0] is batch.task_list
    assert finished[0][2] is True
    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        event = registry_state.get(timeout=5)
        if event["delegation_id"] == occupied["delegation_id"]:
            break
    else:
        pytest.fail("occupier completion did not arrive")


def test_capacity_queues_background_batch_without_inline_execution(registry_state, monkeypatch):
    """Gateway-capable background admission never runs a full pool inline."""
    release = threading.Event()
    occupied = async_delegation.dispatch_async_delegation(
        goal="occupy the only slot", context=None, toolsets=None, role="leaf", model="m",
        session_key="other-session", runner=lambda: (release.wait(30), {"status": "completed"})[1],
        max_async_children=1,
    )
    monkeypatch.setattr("agent.subagents.batch._resolve_async_wake_sid", lambda *_args, oneshot_session=None: "")
    monkeypatch.setattr("agent.subagents.config._get_max_async_children", lambda: 1)
    monkeypatch.setattr("agent.subagents.config._get_max_queued_delegations", lambda: 1)
    parent, child = _Parent(), _ControlledChild()
    child._subagent_id = "would-be-live-id"

    result = json.loads(_dispatch_background(_batch(parent, child)))

    assert occupied["status"] == "dispatched"
    assert result["status"] == "queued"
    assert "subagent_ids" not in result
    assert "control_hint" not in result
    assert "delegation_id" in result["note"]
    assert result["delegation_id"] in result["queued_units"]
    assert not child.started.is_set()
    assert parent._active_children == []

    release.set()
    assert registry_state.get(timeout=5)["delegation_id"] == occupied["delegation_id"]
    assert child.started.wait(5)
    assert async_delegation.interrupt_for_session(parent_session_id=parent.session_id, reason="test cleanup") == 1
    assert child.unwinding.wait(5)
    child.allow_finish.set()
    assert registry_state.get(timeout=10)["type"] == "async_delegation"
    assert child.finished.is_set()
    assert child.closed.wait(5)
    assert "completion notice cannot detect a stall" in result["note"]
    assert "If no timing rule applies" in result["note"] and "15 minutes" in result["note"]


@pytest.mark.parametrize(("configured", "fallback", "expected"), [
    (None, "", 8), (None, "3", 3), (None, "bad", 8), (0, "3", 0), (-1, "3", 0), ("bad", "3", 8),
])
def test_configured_queue_bound_precedes_environment(monkeypatch, configured, fallback, expected):
    from agent.subagents import config

    monkeypatch.setattr(config, "_load_config", lambda: {"max_queued_delegations": configured})
    monkeypatch.setenv("DELEGATION_MAX_QUEUED_DELEGATIONS", fallback)
    assert config._get_max_queued_delegations() == expected


def test_refusal_returns_resume_claim_and_closes_once(registry_state, monkeypatch):
    parent, child = _Parent(), _ControlledChild()
    batch = _batch(parent, child)
    returned = []
    child._delegate_claim = ("store", "child", "stopped", None)
    monkeypatch.setattr("agent.subagents.resumable._hand_back_pending", lambda args: returned.append(args) or True)
    monkeypatch.setattr(dispatch_module, "_dispatch_unit", lambda *a: {
        "status": "rejected", "accepted": False, "at_capacity": True, "error": "full",
    })
    assert json.loads(_dispatch_background(batch))["status"] == "rejected"
    assert returned == [("store", "child", "stopped", None)]
    assert child.close_count == 1 and not child.started.is_set()


def test_failed_delivery_probe_keeps_result_inline(monkeypatch):
    def unavailable():
        raise RuntimeError("delivery state unavailable")

    monkeypatch.setattr("gateway.session_context.async_delivery_supported", unavailable)
    assert dispatch_module._resolve_async_wake_sid("") is None
