"""Honesty of the manual-run delivery notice (issue #83993).

A manual ``cronjob(action='run')`` finishes with a completion summary line

    Delivery target: <target> (output was delivered there by the job itself)

that was appended UNCONDITIONALLY for non-local targets — even when
``run_one_job`` had just written ``last_delivery_error`` onto the refreshed
job record because the post-run delivery (telegram/discord/…) failed. The
calling agent then relayed "all good" over a failed delivery.

The completion notice must follow the exact execution record, not stale job-level
history. A real delivery failure stays visible even when the execution has no
transport error text, and local jobs always say saved-locally.
"""

import contextlib
import time
from unittest.mock import patch

import pytest

from tools.cronjob_tools import _manual_run_delivery_note

@pytest.fixture(autouse=True)
def _clean_state(monkeypatch, tmp_path):
    """Reset the shared async-delegation world around each test.

    The dispatch tests below submit real workers onto the process-wide
    daemon executor in ``agent.subagents.background``. A finished worker parks
    idle holding an ``_idle_semaphore`` token, so the NEXT dispatch in this
    process REUSES that thread instead of spawning a fresh one — and only
    the fresh-spawn path keeps upstream's dispatch-and-return test winning
    its patch-visibility race: ``Thread.start()`` blocks the dispatching
    thread until the worker has bootstrapped, so the worker performs
    ``_run_claimed_job``'s lazy ``from cron.scheduler import run_one_job``
    while the test's patches are still active. On the idle-reuse path
    ``submit`` returns with the GIL still held, the patch block unwinds
    first, and the worker binds the REAL ``run_one_job`` — which then runs
    the fake job for real ("no model configured") and the mock never fires.
    Without this reset, test_cronjob_run_background.py's
    ``test_dispatches_and_returns_handle_immediately`` fails
    deterministically whenever this file runs before it. Mirrors
    ``tests/tools/test_async_delegation.py::_clean_state``.
    """
    from cron import executions
    from agent.subagents import background as ad
    from terminal_backends.process_registry import process_registry

    monkeypatch.setattr(executions, "EXECUTIONS_FILE", tmp_path / "executions.db")
    ad._reset_for_tests()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()
    yield
    # Give just-drained workers a beat to finalize BEFORE resetting, so
    # their completion events land now instead of leaking into the next
    # test's queue (mirrors test_async_delegation.py).
    deadline = time.monotonic() + 2.0
    while ad.active_count() and time.monotonic() < deadline:
        time.sleep(0.02)
    ad._reset_for_tests()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()

def _job(job_id, deliver):
    """Per-test job dict with a UNIQUE id.

    Background workers outlive their test (daemon executor) and hold the id
    in the scheduler's shared running set until the run finishes; reusing an
    id across tests trips the in-flight dedupe guard on a straggler.
    """
    return {
        "id": job_id,
        "name": f"dn run {job_id}",
        "prompt": "hi",
        "schedule": {"kind": "cron", "expr": "0 9 * * *"},
        "deliver": deliver,
    }

@contextlib.contextmanager
def _bound_session_key(key):
    """Bind the approval session key contextvar (background dispatch gate)."""
    from approval.context import _approval_session_key

    token = _approval_session_key.set(key)
    try:
        yield
    finally:
        _approval_session_key.reset(token)

def _dispatch_diag(res) -> str:
    """Failure renderer for the wiring tests' dispatch asserts: the result
    dict plus the scheduler running set, so a broken assert names the return
    path that was actually taken instead of a bare KeyError."""
    try:
        from cron.scheduler import get_running_job_ids

        running = sorted(get_running_job_ids())
    except Exception as e:  # pragma: no cover - diagnostic only
        running = f"<unavailable: {e}>"
    return f"dispatch result: {res!r}; running: {running}"

def _drain_completion_event(delegation_id):
    """Wait (bounded) for this delegation's completion event; requeue others.

    The runner executes on a daemon thread, so this must be called while the
    test's patches are still active.
    """
    from terminal_backends.process_registry import process_registry

    for _ in range(100):
        try:
            evt = process_registry.completion_queue.get_nowait()
        except Exception:
            time.sleep(0.05)
            continue
        if evt.get("delegation_id") == delegation_id:
            return evt
        process_registry.completion_queue.put(evt)
        time.sleep(0.05)
    return None

def _finish_execution(job, *, error=None, delivery_status=None, **_):
    from cron import executions

    executions.finish_execution(job["execution_id"], success=error is None, error=error)
    if delivery_status:
        executions.record_delivery_status(job["execution_id"], delivery_status)
    return True


def _finish_successful_run(job, *, owner_kind, delivery, **_):
    """Exercise the scheduler's terminal write without a network send or job-store mutation."""
    from cron import executions, scheduler

    eid = job["execution_id"]
    if owner_kind == "detached":
        assert executions.mark_execution_handoff_pending(eid)
        assert executions.adopt_claimed_execution(eid)
        assert executions.finish_execution(eid, success=True)
        executions.record_delivery_status(eid, delivery)
    else:
        assert executions.mark_execution_running(eid)
        outcome = scheduler._RunDelivery(
            job=job, success=True, error=None, should_deliver=delivery != "suppressed",
            delivery_error="telegram send failed: 400" if delivery == "failed" else None,
        )
        if delivery == "queued":
            job["last_delivery_queued"] = True
        with patch("cron.scheduler.mark_job_run", return_value=True):
            assert scheduler._finish_completed_run(outcome, None, eid)
    row = executions.get_execution(eid)
    assert row is not None
    assert row["status"] == "completed"
    assert row["error"] is None
    assert row["owner_kind"] == owner_kind
    if owner_kind == "gateway":
        assert row["delivery_outcome"] == delivery
        assert row["delivery_status"] is None
    else:
        assert row["delivery_status"] == delivery
        assert row["delivery_outcome"] == delivery
    return True


class TestDeliveryNote:
    """``_manual_run_delivery_note`` — the summary-line wording contract."""

    def test_local_always_saved_locally_only(self):
        expected = " (output saved locally only)"
        assert _manual_run_delivery_note("local", {}) == expected
        # Local jobs never deliver — a stale delivery error must not leak in.
        assert (
            _manual_run_delivery_note("local", {"last_delivery_error": "telegram 400"})
            == expected
        )

    def test_whitespace_deliver_defers_to_error_record(self):
        """Whitespace-only deliver is NOT folded into local: fire time lets it
        through as a target that fails to resolve, so the recorded error must
        stay visible rather than being masked by a saved-locally wording."""
        note = _manual_run_delivery_note(" ", {"last_delivery_error": "no target"})
        assert "delivery FAILED" in note
        assert "no target" in note

class TestRunnerSummaryWiring:
    """The completion event the calling agent actually sees must follow the
    exact execution record — both directions of issue #83993."""

    @pytest.mark.parametrize("owner_kind,delivery", [
        ("gateway", "failed"), ("detached", "failed"),
        ("gateway", "delivered"), ("gateway", "queued"), ("gateway", "suppressed"),
    ])
    def test_successful_run_delivery_outcome_in_completion_summary(self, owner_kind, delivery):
        from tools.cronjob_tools import _try_dispatch_background_run

        job = _job("job-dn-01", "telegram")
        with _bound_session_key("agent:main:telegram:dm:83993"):
            with (
                patch(
                    "tools.cronjob_tools.claim_job_for_fire",
                    return_value=job,  # claimed snapshot (return_job=True API)
                ),
                patch("cron.scheduler.run_one_job", side_effect=lambda job, **kw: _finish_successful_run(
                    job, owner_kind=owner_kind, delivery=delivery, **kw)),
                patch(
                    "tools.cronjob_tools.get_job",
                    return_value={
                        # Post-#83993 record shape: mark_job_run writes
                        # delivery_failed (not ok) when only delivery failed.
                        "last_status": "delivery_failed",
                        "last_error": None,
                        "last_delivery_error": "telegram send failed: 400",
                    },
                ),
            ):
                res = _try_dispatch_background_run(job)
                assert res.get("dispatched") is True, _dispatch_diag(res)
                evt = _drain_completion_event(res["delegation_id"])
        assert evt is not None, "completion event never reached the queue"
        summary = evt.get("summary") or ""
        assert "Delivery target: telegram" in summary
        assert "delivered there by the job itself" not in summary
        assert "telegram send failed: 400" not in summary
        if delivery == "failed":
            assert evt["status"] == "error"
            assert evt["error"] == "Delivery failed for this execution."
            assert "delivery FAILED for this execution" in summary
            assert "Result: FAILED" in summary
            assert "Result: ok" not in summary
        else:
            assert evt["status"] == "completed"
            assert evt["error"] is None
            assert f"delivery status: {delivery}" in summary
            assert "Result: ok" in summary
            assert "delivery FAILED" not in summary

    @pytest.mark.parametrize("owner_kind,delivery", [
        ("gateway", "failed"), ("detached", "failed"),
        ("gateway", "delivered"), ("gateway", "queued"), ("gateway", "suppressed"),
    ])
    def test_successful_run_delivery_outcome_in_sync_result(self, owner_kind, delivery):
        from cron import executions
        from tools.cronjob_tools import _run_claimed_job

        job = _job("job-dn-sync", "telegram")
        job["execution_id"] = executions.create_execution(job["id"], source="manual")["id"]
        with (
            patch("cron.scheduler.run_one_job", side_effect=lambda job, **kw: _finish_successful_run(
                job, owner_kind=owner_kind, delivery=delivery, **kw)),
            patch("tools.cronjob_tools.get_job", return_value={
                "last_status": "error", "last_error": "previous run error",
                "last_delivery_error": "previous delivery error",
            }),
        ):
            result = _run_claimed_job(job)
        assert result == {
            "claimed": True, "success": delivery != "failed",
            "error": "Delivery failed for this execution." if delivery == "failed" else None,
        }

    def test_empty_deliver_summary_states_local_not_phantom_target(self):
        """End-to-end: an empty stored deliver must render as the local target
        it behaves as at fire time — never a bare "Delivery target: " followed
        by a delivered-there claim."""
        from tools.cronjob_tools import _try_dispatch_background_run

        job = _job("job-dn-03", "")
        with _bound_session_key("agent:main:telegram:dm:86622"):
            with (
                patch(
                    "tools.cronjob_tools.claim_job_for_fire",
                    return_value=job,  # claimed snapshot (return_job=True API)
                ),
                patch("cron.scheduler.run_one_job", side_effect=_finish_execution),
                patch(
                    "tools.cronjob_tools.get_job",
                    return_value={"last_status": "ok", "last_error": None},
                ),
            ):
                res = _try_dispatch_background_run(job)
                assert res.get("dispatched") is True, _dispatch_diag(res)
                evt = _drain_completion_event(res["delegation_id"])
        assert evt is not None, "completion event never reached the queue"
        summary = evt.get("summary") or ""
        assert "Delivery target: local (output saved locally only)" in summary
        assert "delivered there by the job itself" not in summary
