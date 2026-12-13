"""Planned gateway restart handover entrypoint."""

from __future__ import annotations

import asyncio
import logging
from contextvars import Context
from typing import Optional

logger = logging.getLogger("gateway.run")


def request_restart(self, *, detached: bool = False, via_service: bool = False,
                    reason: Optional[str] = None) -> bool:
    """Request a planned handover when opt-in zero-cut mode is enabled."""
    if getattr(self, "_client_owned", False) or self._restart_task_started:
        return False
    # /restart, an update pause or an idle restart pass none: the CLI's recorded reason, else
    # "no reason given". Noted before the zero-cut branch too, so a handover is recorded as well.
    from hermes_cli.restart_reason import current, note
    self._restart_reason = reason.strip() if isinstance(reason, str) and reason.strip() else current()
    note(self._restart_reason)
    from gateway.config import is_zero_cut_handover_enabled
    if is_zero_cut_handover_enabled(getattr(self, "config", None)):
        self._restart_task_started = True

        async def hand_over():
            try:
                from hermes_cli.gateway_handover import planned_handover
                if await asyncio.to_thread(planned_handover) is not True:
                    logger.error("Planned restart handover refused, existing work left intact")
                    self._restart_reason = None  # this owner keeps serving: no restart to explain
            except Exception:
                logger.exception("Planned restart handover failed, no destructive fallback")
                self._restart_reason = None
            finally:
                self._restart_task_started = False

        # Handover keeps the original owner alive for its in-flight work; it is not a shutdown drain.
        self._restart_task = Context().run(lambda: asyncio.create_task(hand_over()))
        return True
    # Refuse new turns only once the active-work wait completes; the requesting
    # turn and any follow-up admitted before that boundary keep being served.
    from gateway.drain_control import open_restart_wait
    open_restart_wait(self)  # clients may still answer a turn parked on approval/clarify (#139041)
    # The restart's after-turn wait is a drain window too: pollers of GET /v1/runs/{id} must see
    # the boundary from the moment new turns are refused, not only once stop() begins (#115133).
    self._mark_api_runs_shutdown_requested()

    from gateway.restart_when_idle import request_restart as schedule_restart
    return schedule_restart(self, detached=detached, via_service=via_service)


def _recover_failed_restart(runner, in_stop: list, error: Exception) -> None:
    """Log a restart task's failure (nothing else awaits it) and, when no stop has begun, keep serving.

    A failure raised inside its own stop() after the stop's guard was entered was logged by that guard,
    which owns the exit. Before any stop the gateway reopens admission, drops the failed restart's plan,
    requester, notice and force, and gives a force's drain budgets back, so the next request runs."""
    if getattr(runner, "_stop_task", None) is not None:
        if not in_stop:
            logger.warning("Restart wait failed while the gateway was already stopping", exc_info=error)
        elif not getattr(runner, "_stop_guard_entered", False):
            logger.exception("Restart stop failed before its teardown began; the gateway stays "
                             "draining with no shutdown watchdog and needs an external restart")
        return
    logger.exception("Restart failed before the gateway began stopping; still serving, and the "
                     "next restart request will run")
    if getattr(runner, "_detached_restart_helper_started", False):
        logger.warning("The detached restart helper launched for this restart still runs and will "
                       "restart the gateway; this process launches no second helper, so if that "
                       "restart fails, a later detached /restart stops the gateway without relaunching it")
    runner._draining = False
    runner._restart_task_started = runner._restart_requested = False
    # Drop the failed restart's plan too: a later plain stop would otherwise exit 75 and be relaunched.
    runner._restart_detached = runner._restart_via_service = False
    chat_restart = getattr(runner, "_restart_command_source", None) is not None
    runner._restart_command_source = None  # a /restart's requester: the next restart is not theirs
    runner._restart_force_event = None
    budgets = runner.__dict__.pop("_budgets_before_force", None)
    if budgets is not None:  # the force expected a stop that never came: drain as before it
        runner._restart_drain_timeout, runner._cron_drain_timeout = budgets
    from gateway.drain_control import RESTART_WAIT_REASON
    descriptor = getattr(runner, "session_runtime_descriptor", None)
    if isinstance(descriptor, dict) and descriptor.get("drain_reason") == RESTART_WAIT_REASON:
        descriptor.pop("drain_reason", None)  # the restart wait it published is over
    if not getattr(runner, "_external_drain_active", False):  # an operator's drain still holds
        runner._scale_to_zero_status(runner._serving_state(), "restart failure: status restore failed")
    if chat_restart:  # nor is its notice; best-effort, after the recovery (a read-only home)
        try:
            from gateway import restart_when_idle
            (restart_when_idle.get_hermes_home() / ".restart_notify.json").unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove the failed /restart's notice", exc_info=error)
