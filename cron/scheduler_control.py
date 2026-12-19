"""Reach the existing cancellation path from schedule mutations in this process."""
from __future__ import annotations

import logging
import os
import threading
from datetime import UTC, datetime
from typing import Any

from agent.interrupt_scope import InterruptScope

logger = logging.getLogger(__name__)


class RunControl(threading.Event):
    def __init__(self) -> None:
        super().__init__()
        self.started_at = None
        self.delivery_completed = False
        self.scope = InterruptScope()
        self.local = True

    def set(self) -> None:
        super().set()
        self.scope.cancel("Cron job removed or paused", tool_reason="cron schedule cancelled")


def register_control(key: tuple) -> RunControl:
    """Caller holds scheduler._running_lock; registration precedes dispatch."""
    from cron import scheduler as sched

    control = RunControl()
    sched._running_cancel_events[key] = control
    return control


def release_unstarted_claim(job: dict) -> None:
    """Release only this cancelled attempt, without consuming repeat or outcome fields."""
    from cron import jobs

    owner = (job.get("fire_claim") or {}).get("by")
    if owner is None:
        return

    def apply(records, _index, current):
        if (current.get("fire_claim") or {}).get("by") == owner:
            current["fire_claim"] = None
            jobs.save_jobs(records)

    jobs._under_fire_fence(job["id"], lambda: jobs._with_job(job["id"], apply))


def _occurrence_superseded(claimed: dict, current: dict, *, paused_by_recovery: bool = False) -> bool:
    """True when an operator edit replaced this claimed occurrence before it started.

    ``update_job`` marks the live claim (``superseded_at``) for schedule, timezone and
    ``next_run_at`` edits. A raw ``next_run_at`` comparison is not evidence, because an
    overlapping tick's ``advance_next_runs`` rewrites it while the fire is in flight.
    Schedule and timezone are compared directly for edits outside ``update_job``.
    """
    from cron.jobs import is_job_runnable

    if (current.get("fire_claim") or {}).get("superseded_at"):
        return True
    if paused_by_recovery:
        current = dict(current, enabled=claimed.get("enabled"), state=claimed.get("state"),
                       paused_at=None, paused_reason=None)
    if not is_job_runnable(current):
        return True
    return any(current.get(key) != claimed.get(key) for key in ("schedule", "timezone"))


def defer_unstarted_fire(job: dict, reason: str, *, pause: dict | None = None,
                         execution_id: str | None = None) -> str | None:
    """Restore a proven unstarted occurrence under its exact fire-owner fence.

    Shared by pre-submit deferral and detached pre-body recovery: no run outcome, pause, or
    failure-streak write. Releases only this attempt's claim; recurring fires restore the
    original occurrence as an unclaimed ``pending_slot``, while one-shots refund the preclaim
    and refresh their retry instant through ``preserve_unstarted_run``. The due scan enforces
    ordinary catch-up limits. A ``pause`` this fire's recovery recorded is lifted with the
    restore. Returns ``"deferred"``.

    When an operator schedule or lifecycle edit superseded the occurrence while the handshake
    stalled, the edit already chose what runs next: the claim is released (a one-shot's
    preclaim refunded) with no slot restored and the edited ``next_run_at`` untouched. Returns
    ``"superseded"``.

    None when the fire has no occurrence to restore (a manual run), the claim is no longer
    this attempt's, or the fire fence refused: nothing was restored or released, so the
    caller must keep or fail the run visibly rather than drop it.

    ``execution_id`` is stamped on ``last_fire_error`` in the same jobs write, so a recovery that
    finds the claim already released can tell this attempt's own completed restore
    (``occurrence_deferred_by``) from a claim lost to another owner."""
    from cron import jobs
    from cron.job_run_retry import preserve_unstarted_run
    from cron.occurrences import pending_slot_stamp

    owner = (job.get("fire_claim") or {}).get("by")
    instant = job.get("_scheduled_instant")
    if not owner or not instant:
        return None

    def apply(records, _index, current):
        if (current.get("fire_claim") or {}).get("by") != owner:
            return None
        paused_by_recovery = (
            isinstance(pause, dict)
            and (current.get("paused_at"), current.get("paused_reason"))
            == (pause.get("paused_at"), pause.get("reason"))
        )
        now = jobs._hermes_now()
        kind = (current.get("schedule") or {}).get("kind")
        if _occurrence_superseded(job, current, paused_by_recovery=paused_by_recovery):
            # The recovery pause, if any, is lifted when its journal retires (resume_job then
            # derives the next run from the edited schedule).
            if (job.get("schedule") or {}).get("kind") == "once":
                _refund_oneshot_preclaim(current)
            outcome, detail = "superseded", f"Not started; superseded by an operator edit: {reason}"
        elif kind in {"once", "cron", "interval"}:
            if paused_by_recovery:
                jobs._activate_job_record(current)
            if kind == "once":
                # #1281: the one-shot's retry instant is refreshed; no pending slot.
                preserve_unstarted_run(current, now.isoformat())
            else:
                current["pending_slot"] = pending_slot_stamp(instant, now)
            outcome, detail = "deferred", f"Deferred, not started: {reason}"
        else:
            return None
        if current.get("run_claim") is not None:
            current["run_claim"] = None
        current["fire_claim"] = None
        current["last_fire_error"] = {"at": now.isoformat(), "detail": detail[:500]}
        if execution_id:
            current["last_fire_error"]["execution_id"] = str(execution_id)
        jobs.save_jobs(records)
        return outcome

    # ``_under_fire_fence`` answers False when the fence is busy: nothing was written.
    return jobs._under_fire_fence(job["id"], lambda: jobs._with_job(job["id"], apply, None)) or None


def defer_unstarted_fire_once(job: dict, reason: str, *, execution_id: str,
                              pause: dict | None = None) -> str | None:
    """``defer_unstarted_fire`` for a recovery that may repeat after a crash.

    A process can die after the occurrence restore committed and before its ledger write. The
    retry then finds the claim released; when the stamp proves the restore was this attempt's
    own, it reports ``deferred`` so the caller settles the row once instead of failing it.

    An operator cancel of *execution_id* refuses a new restore (None): bringing the occurrence back
    would undo the stop, so the caller keeps its visible lane. A restore that already committed
    before the cancel is settled, not left pending beside a failed row."""
    from cron.cancellation import cancel_requested

    if occurrence_deferred_by(job["id"], execution_id):
        return "deferred"
    if cancel_requested(execution_id):
        return None
    outcome = defer_unstarted_fire(job, reason, pause=pause, execution_id=execution_id)
    if outcome is None and occurrence_deferred_by(job["id"], execution_id):
        return "deferred"
    return outcome


def occurrence_deferred_by(job_id: str, execution_id: str) -> bool:
    """Whether ``defer_unstarted_fire`` already restored *execution_id*'s occurrence: its stamp is
    still the job's latest fire error and no claim is held."""
    from cron import jobs

    current = jobs.get_job(job_id) or {}
    stamp = current.get("last_fire_error") or {}
    return (bool(execution_id) and stamp.get("execution_id") == str(execution_id)
            and str(stamp.get("detail", "")).startswith(("Deferred, not started:", "Not started; superseded"))
            and not (current.get("fire_claim") or {}).get("by"))


def _refund_oneshot_preclaim(current: dict) -> None:
    """Undo ``claim_dispatch``'s increment so an edited one-shot can still fire at its new time."""
    repeat = current.get("repeat") or {}
    times = repeat.get("times")
    if times is not None and times > 0 and repeat.get("completed", 0) > 0:
        repeat["completed"] -= 1


def owns_terminal_claim(job_id: str, owner: str) -> bool:
    """Rejected/missing claims cannot write a run; a stopped own claim still needs release."""
    from cron import scheduler as sched
    from cron.jobs import get_job, is_job_runnable

    if sched.heartbeat_fire_claim(job_id, expected_owner=owner):
        return True
    job = get_job(job_id)
    return bool(job and not is_job_runnable(job)
                and (job.get("fire_claim") or {}).get("by") == owner)


def rearm_unstarted_control(job: dict, control: RunControl, key: tuple) -> RunControl:
    """A pause/resume while queued must not cancel the resumed occurrence."""
    from cron import jobs, scheduler as sched

    current = jobs.get_job(job["id"])
    if control.started_at is None and current is not None and jobs.is_job_runnable(current):
        with sched._running_lock:
            if sched._running_cancel_events.get(key) is control:
                return register_control(key)
    return control


def start_control(job_id: str) -> None:
    from cron import scheduler as sched

    with sched._running_lock:
        control = sched._running_cancel_events.get(sched._inflight_key(job_id))
        if control is not None:
            control.started_at = datetime.now(UTC).isoformat()


def note_completed_delivery(job_id: str) -> None:
    from cron import scheduler as sched

    with sched._running_lock:
        control = sched._running_cancel_events.get(sched._inflight_key(job_id))
        if control is not None:
            control.delivery_completed = True


def schedule_cancelled(job_id: str, owner: str | None) -> bool:
    from cron import scheduler as sched
    from cron.jobs import get_job, is_job_runnable

    with sched._running_lock:
        control = sched._running_cancel_events.get(sched._inflight_key(job_id))
        if control is not None and control.is_set():
            return True
    current = get_job(job_id)
    return current is None or (not is_job_runnable(current)
                              and (current.get("fire_claim") or {}).get("by") == owner)


def record_cancelled_run(job_id: str, owner: str, error: str) -> bool:
    """Keep the audit outcome and failure streak; started one-shots retain their dispatch."""
    from cron import jobs

    def apply(records, _index, current):
        if (current.get("fire_claim") or {}).get("by") != owner:
            return False
        streak = current.get("failure_streak", 0)
        jobs._record_run_outcome(current, False, error, None, None, jobs._hermes_now().isoformat())
        current["failure_streak"] = streak
        jobs.save_jobs(records)
        return True

    return jobs._under_fire_fence(job_id, lambda: jobs._with_job(job_id, apply, False))


_UNSET = object()


def running_job_state(job: dict, *, detached_execution: Any = _UNSET) -> dict:
    from cron import scheduler as sched
    from cron.jobs import FIRE_CLAIM_TTL_SECONDS, _claim_is_live, _hermes_now
    from cron.executions import cancellable_execution

    key = sched._inflight_key(str(job.get("id") or "unknown"))
    with sched._running_lock:
        local = key in sched._running_job_ids or key in sched._running_fire_owners
        control = sched._running_cancel_events.get(key)
        started = control.started_at if control is not None else None
    claim = job.get("fire_claim") or {}
    live_claim = _claim_is_live(claim, _hermes_now(), FIRE_CLAIM_TTL_SECONDS)
    # Not the latest row: a refused Run-now books a newer ``failed`` row that would hide the live run.
    if detached_execution is _UNSET:
        try:
            detached = cancellable_execution(str(job.get("id") or ""))
        except Exception:
            # An unreadable ledger must not abort a mutation that already saved: removal still has
            # to clean up output and notes. Fall back to the process-local and claim evidence.
            logger.warning("Cron execution ledger lookup failed for job %s", job.get("id"), exc_info=True)
            detached = None
    else:
        detached = detached_execution
    if detached is not None and detached.get("owner_kind") == "detached":
        return {
            "was_running": True,
            "run_started_at": detached.get("started_at") or detached.get("claimed_at"),
            "run_id": detached.get("id"),
            "interrupted": False,
            "delivery_completed": False,
            "_detached_execution": detached,
        }
    queued = local and control is not None and control.local and started is None
    return {
        "was_running": not queued and (bool(started) or live_claim),
        "run_started_at": (
            None if queued else started or (claim.get("started_at", claim.get("at")) if live_claim else None)),
        "run_id": None,
        "interrupted": False,
        "delivery_completed": bool(control and control.delivery_completed),
    }


def interrupt_job_run(job: dict) -> dict:
    """Report a live remote claim honestly; an Event cannot stop another process."""
    from cron import scheduler as sched
    from cron.jobs import self_removal_delivery_allowed
    from cron.detached_authority import cancel_detached

    result = running_job_state(job)
    detached = result.pop("_detached_execution", None)
    # A run that removes or disables its own job (agent tool call, or a script it spawned) must
    # not cancel itself: its result and delivery still belong to it.
    own_run = (detached is not None
               and os.environ.get("_HERMES_CRON_EXTERNAL_WORKER") == str(detached.get("id") or ""))
    if own_run or self_removal_delivery_allowed(job["id"]):
        if result["was_running"]:
            result["warning"] = "The current run changed its own job; it was not interrupted."
        return result
    if detached is not None and detached.get("owner_kind") == "detached":
        cancel_detached(detached)
        result["interrupted"] = True
        result["warning"] = (
            "A detached run was in progress and cancellation was recorded. "
            "Side effects already performed cannot be undone; read back the target before retrying.")
        return result
    with sched._running_lock:
        control = sched._running_cancel_events.get(sched._inflight_key(job["id"]))
    if control is not None and control.local and not self_removal_delivery_allowed(job["id"]):
        control.set()
        result["interrupted"] = result["was_running"] and not result["delivery_completed"]
    if result["delivery_completed"]:
        result["warning"] = (
            "Delivery completed before the schedule was cancelled; it was not interrupted. "
            "Side effects cannot be undone; read back the target before retrying.")
    elif result["was_running"]:
        result["warning"] = (
            "A run was in progress. Interruption is requested, not proof of rollback or tool "
            "completion. Side effects already performed cannot be undone; read back the target "
            "before retrying."
            if result["interrupted"] else
            "A run was in progress but was not interrupted in this process. It may still perform "
            "side effects; read back the target before retrying. Side effects cannot be undone.")
    return result
