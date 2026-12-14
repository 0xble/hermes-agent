"""Attended chats wait out a short quota reset instead of ending with "fallback chain exhausted" (#7049).

When retries and the whole fallback chain are spent on a user-started turn, the earliest time any
route comes back is usually known: a provider ``reset_at`` / ``Retry-After``, a CPA ``model_cooldown``
reset, or a shared cooldown record. If that is within ``agent.attended_reset_wait_seconds`` (default
20 minutes) the turn stays alive: one short status line, a wait, then the retry restarts from the top
of the chain. Waits repeat until the turn succeeds or the budget is spent. A transient overload with
no reset time backs off on the auto-recovery ladder schedule inside the same budget.

Kanban workers, cron, subagents and turns with no fresh user message keep failing over at once
(#6976). A new message in the topic ends the wait and runs as the next turn, and /stop ends it.
"""

from __future__ import annotations

import logging
import math
import threading
import time
import hermes_time
from dataclasses import dataclass
from typing import Any, Optional

from agent.error_classifier import TRANSIENT_REASONS, FailoverReason

logger = logging.getLogger("agent.conversation_loop")

DEFAULT_WAIT_BUDGET_S = 1200.0
# Slice length: a new message buffered as a steer is noticed between slices.
_SLICE_S = 5.0
# A reset is exclusive: retry just after it so the route is out of cooldown.
_RESET_MARGIN_S = 2.0
# ``_fallback_chain_exhausted`` arms a 5 s anti-storm cooldown; it is not a provider reset.
_LOCAL_COOLDOWN_FLOOR_S = 10.0

_RESET_REASONS = frozenset({
    FailoverReason.rate_limit, FailoverReason.upstream_rate_limit, FailoverReason.billing,
})
# Reasons that may back off with no reset time (billing and auth never recover on a clock).
_BACKOFF_REASONS = TRANSIENT_REASONS | {FailoverReason.rate_limit, FailoverReason.upstream_rate_limit}


def _now() -> float:
    """Wall-clock seam for the status line's retry time."""
    return time.time()


def _mono() -> float:
    """Suspend-inclusive clock seam for the wait budget and ``_rate_limited_until`` (tests drive a manual clock)."""
    return hermes_time.deadline_clock()


def wait_budget_seconds(agent: Any) -> float:
    """``agent.attended_reset_wait_seconds``: total wait one turn may spend (0 disables)."""
    raw = getattr(agent, "_attended_reset_wait_s", None)
    if raw is None:
        from hermes_cli.config import load_config_readonly
        section = (load_config_readonly() or {}).get("agent")
        raw = section.get("attended_reset_wait_seconds") if isinstance(section, dict) else None
    try:
        value = DEFAULT_WAIT_BUDGET_S if raw is None else float(raw)
    except (TypeError, ValueError):
        return DEFAULT_WAIT_BUDGET_S
    return value if math.isfinite(value) and value > 0 else 0.0


def applies_to_turn(agent: Any) -> bool:
    """True for a turn a person started and is waiting on (a gateway chat, the TUI, the CLI), never for
    work that moves on by design: cron, Kanban workers, subagents, one-shot and finite runs."""
    from agent.delegation_context import owned_kanban_task
    from agent.fallback_cooldown import is_noninteractive_session
    from agent.session_source import ONESHOT_SOURCE, session_source_for
    from gateway.session_finite import finite_turn_required
    platform = getattr(agent, "platform", None)
    if getattr(agent, "_turn_provenance", None) != "user" or not platform:
        return False
    return not (
        is_noninteractive_session(agent) or owned_kanban_task()
        or getattr(agent, "_quota_retry_owner", None) is not None
        or finite_turn_required() is True or session_source_for(platform) == ONESHOT_SOURCE
    )


def earliest_eligibility_seconds(agent: Any, api_error: Any, error_context: Any) -> Optional[float]:
    """Seconds until the first route in the chain can be tried again, from every recorded reset:
    the failing route's ``reset_at`` / ``Retry-After``, shared cooldown records for the primary and
    each chain entry, and a local cooldown long enough to be a real window. None when none is known."""
    from agent.fallback_cooldown import _provider_reset_delay
    from agent.retry_utils import provider_retry_after_seconds
    from agent.shared_primary_cooldown import earliest_available, route_from_agent

    delays: list[float] = []
    reset_at = error_context.get("reset_at") if isinstance(error_context, dict) else None
    if (declared := _provider_reset_delay(reset_at)) is not None:
        delays.append(declared)
    if (retry_after := provider_retry_after_seconds(api_error)) is not None:
        delays.append(retry_after)
    local = float(getattr(agent, "_rate_limited_until", 0) or 0) - _mono()
    if local > _LOCAL_COOLDOWN_FLOOR_S:
        delays.append(local)
    try:
        routes = [route_from_agent(agent)] + [
            (str(e.get("provider") or "").strip().lower(), str(e.get("base_url") or ""),
             str(e.get("model") or "").strip())
            for e in (getattr(agent, "_fallback_chain", None) or []) if isinstance(e, dict)
        ]
        _index, available_at = earliest_available(routes)
        if available_at is not None:
            delays.append(available_at - time.time())
    except Exception:
        logger.debug("shared cooldown read failed while sizing the attended wait", exc_info=True)
    positive = [d for d in delays if math.isfinite(d) and d > 0]
    return min(positive) if positive else None


@dataclass
class WaitPlan:
    seconds: float
    reason: str  # "reset" or "backoff"


def budget_remaining_seconds(agent: Any) -> float:
    """Budget left for this turn. It runs on the wall clock from the first wait, so the time the
    retries between waits take counts against it."""
    budget = wait_budget_seconds(agent)
    started = getattr(agent, "_attended_wait_started", None)
    if started is None:
        return budget
    return budget - max(_mono() - float(started), 0.0)


def plan_wait(agent: Any, api_error: Any, classified: Any, error_context: Any) -> Optional[WaitPlan]:
    """The next wait, or None when the turn should fail now (disabled, reason not recoverable on a
    clock, reset past the remaining budget). The reset time is kept for the failure copy."""
    if wait_budget_seconds(agent) <= 0:
        return None
    reason = classified.reason
    if reason not in _RESET_REASONS and reason not in _BACKOFF_REASONS:
        return None
    remaining = budget_remaining_seconds(agent)
    delay = earliest_eligibility_seconds(agent, api_error, error_context)
    if delay is not None:
        agent._attended_reset_at = _now() + delay
        wait = delay + _RESET_MARGIN_S
        return WaitPlan(wait, "reset") if wait <= remaining else None
    if reason not in _BACKOFF_REASONS:
        return None
    from agent.turn_recovery_autorecover import ladder_wait_seconds
    wait = ladder_wait_seconds(int(getattr(agent, "_attended_wait_cycles", 0) or 0) + 1, api_error)
    return WaitPlan(wait, "backoff") if wait <= remaining else None


_TURN_FIELDS = ("_attended_wait_started", "_attended_wait_cycles", "_attended_wait_announced",
                "_attended_reset_at", "_attended_waiting", "_attended_wait_reopened_chain")


def reset_turn_state(agent: Any) -> None:
    """Each turn gets its own budget; nothing carries over from the last one."""
    for name in _TURN_FIELDS:
        setattr(agent, name, None)
    agent._attended_wait_cycles = 0
    # Replace rather than clear: a late gateway write cannot wake a reused agent's next turn.
    agent._attended_model_reset = threading.Event()
    agent._attended_model_reset_applied = False
    agent._attended_wait_announced = False
    agent._attended_waiting = False


def earliest_reset_line(agent: Any) -> str:
    """The failure copy's reset time, when a user-started turn learned one it would not wait for."""
    reset_at = getattr(agent, "_attended_reset_at", None)
    if not isinstance(reset_at, (int, float)) or reset_at <= _now():
        return ""
    from agent.i18n import t
    return t("explainer.shared.earliest_reset", time=_clock_text(float(reset_at)))


def _clock_text(epoch: float) -> str:
    from datetime import datetime
    import hermes_time
    stamp = datetime.fromtimestamp(epoch, tz=hermes_time.now().tzinfo)
    # No "%-I": that flag is a glibc/BSD extension and raises ValueError on Windows.
    return hermes_time.safe_strftime(stamp, "%I:%M %p").lstrip("0")


def _cancelled_result(agent: Any, messages: Any, conversation_history: Any, api_call_count: int) -> dict[str, Any]:
    """The wait ended because a new message arrived: end this turn and hand the message on as the
    next one (the gateway delivers ``pending_steer`` as its own turn)."""
    from agent.i18n import t
    agent._persist_session(messages, conversation_history)
    text = t("explainer.shared.wait_cancelled")
    result = {"final_response": text, "messages": messages, "api_calls": api_call_count,
              "completed": False, "interrupted": True}
    drain = getattr(agent, "_drain_leftover_steer", None) or agent._drain_pending_steer
    if leftover := drain():
        result["pending_steer"] = leftover
    # A transferred (ticketed) steer goes back to its own queue place, as on any aborted turn.
    agent.clear_interrupt(hard_cancel=True)
    return result


def _restart_from_top_of_chain(agent: Any, _retry: Any, api_messages: Any, active_system_prompt: Any) -> Any:
    """Re-open the chain: the next attempt starts at the primary, and the exhaustion bookkeeping of
    this episode (outage ledger, one-shot recovery flags) is cleared."""
    agent._fallback_index = 0
    agent._rate_limited_until = 0
    # The wait reopens the chain: routes visited before it are eligible again, and the restart cap
    # counts walks since the wait, not the walk that just ended.
    agent._turn_failed_endpoints = []
    agent._turn_attempted_routes = []
    agent._turn_independent_attempt_used = False
    agent._turn_independent_attempt_active = False
    agent._turn_independent_attempt_requested = False
    agent._attended_wait_reopened_chain = True
    agent._turn_fallback_chain_exhausted = False
    agent._recovery_totals = None
    _retry.shared_cooldown_arm_attempted = False
    _retry.primary_recovery_attempted = False
    _retry.has_retried_429 = False
    _retry.auto_recovery_cycles_used = 0
    _retry.fast_failover_retry_visit = None
    if getattr(agent, "_fallback_activated", False):
        try:
            if agent._restore_primary_runtime():
                from agent.conversation_loop import _sync_failover_system_message
                return _sync_failover_system_message(agent, api_messages, active_system_prompt)
        except Exception:
            logger.warning("Primary restore after the attended wait failed; retrying on the current route",
                           exc_info=True)
    return active_system_prompt


def wait_out_short_reset(
    agent: Any, api_error: Any, classified: Any, _retry: Any, *, error_context: Any, messages: Any,
    conversation_history: Any, api_call_count: int, api_messages: Any, active_system_prompt: Any,
) -> Optional[dict[str, Any]]:
    """One wait before the turn gives up. ``{"action": "continue", "active_system_prompt": ...}`` when
    the wait finished and the call should be retried from the top of the chain, ``{"action": "break"}``
    when a redirect arrived, ``{"action": "return", "result": ...}`` when the wait was cancelled, and
    None when the caller should end the turn as usual."""
    if not applies_to_turn(agent):
        return None
    # Answer text already shown is never replayed by a retry.
    if agent._has_content_after_think_block(getattr(agent, "_current_streamed_assistant_text", "") or ""):
        return None
    plan = plan_wait(agent, api_error, classified, error_context)
    if plan is None:
        return None
    from agent.turn_recovery import interruptible_backoff_sleep
    from agent.i18n import t

    if getattr(agent, "_attended_wait_started", None) is None:
        agent._attended_wait_started = _mono()
    agent._attended_wait_cycles = int(getattr(agent, "_attended_wait_cycles", 0) or 0) + 1
    if not getattr(agent, "_attended_wait_announced", False):
        agent._attended_wait_announced = True
        agent._emit_status(t("explainer.shared.waiting_for_reset", time=_clock_text(_now() + plan.seconds)))
    logger.warning(
        "%sEvery route is out (%s): waiting %.0fs (%s) before retrying from the top of the chain "
        "[cycle %d, %.0fs of budget left] %s", agent.log_prefix, classified.reason.value, plan.seconds,
        plan.reason, agent._attended_wait_cycles, budget_remaining_seconds(agent), agent._client_log_context(),
    )
    agent._attended_waiting = True
    try:
        left = plan.seconds
        while left > 0:
            if getattr(agent, "_pending_steer", None):
                return {"action": "return",
                        "result": _cancelled_result(agent, messages, conversation_history, api_call_count)}
            slice_s = min(_SLICE_S, left)
            agent._touch_activity(f"waiting for a model to come back, {int(left)}s remaining")
            interrupted = interruptible_backoff_sleep(
                agent, slice_s, _retry, messages=messages, conversation_history=conversation_history,
                api_call_count=api_call_count,
                abort_message="Interrupt detected while waiting for a model to come back, aborting.",
                interrupt_text="Operation interrupted: waiting for a model to come back.",
                activity_label="waiting for route reset",
            )
            if interrupted is not None:
                return {"action": "return", "result": interrupted}
            if _retry.restart_with_redirected_messages:
                return {"action": "break"}
            if getattr(agent, "_pending_steer", None):
                return {"action": "return",
                        "result": _cancelled_result(agent, messages, conversation_history, api_call_count)}
            if agent._attended_model_reset.is_set() and not agent._attended_model_reset_applied:
                # Leave the inner retry loop. Only the turn owner may change the route and
                # reassemble this same logical request through destination preflight.
                prompt = _restart_from_top_of_chain(agent, _retry, api_messages, active_system_prompt)
                from agent.conversation_loop import _arm_fallback_restart
                prompt = _arm_fallback_restart(agent, api_messages, prompt, _retry)
                return {"action": "break", "active_system_prompt": prompt}
            left -= slice_s
    finally:
        agent._attended_waiting = False
    return {"action": "continue",
            "active_system_prompt": _restart_from_top_of_chain(agent, _retry, api_messages, active_system_prompt)}
