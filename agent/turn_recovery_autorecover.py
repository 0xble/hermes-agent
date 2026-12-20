"""Bounded post-exhaustion auto-recovery ladder for a pre-delivery turn (#85426, #107307).

Runs from ``settle_unrecovered_error`` once ``max_retries`` is spent AND the fallback chain has
nothing left to move to (fallback stays first). While the provider is only *temporarily* away
(5xx, overloaded/529, connect/read timeouts) and no answer text has reached the user yet, the
turn parks with a visible countdown instead of ending in "API failed after N retries", then
re-enters the ordinary retry loop. Cycles: ``agent.auto_recovery_cycles`` (default 5) with a
jittered 15/30/60/60/60 s schedule; a provider ``Retry-After`` wins up to 60 s. Non-retryable
classes (auth, format, content policy, billing, entitlement) never enter, and an interrupt
cancels the wait cleanly. Overload-class errors use this same schedule — there is no separate
overload backoff path.

The whole outage is also turn-wide bounded (``agent.auto_recovery_max_wall_seconds``).
``handle_api_error`` records every transient failure in ``agent._recovery_totals`` from the
FIRST one, across same-route retries, fallback repeats, primary-transport rebuilds and ladder
cycles. Once the bound is spent no repeat attempt or cycle may start, no retry backoff waits
past it, and the terminal banner reports the true totals. The ledger lives on the agent, not in
per-attempt ``TurnRetryState``, so a steer/redirect re-entering the loop mid-outage cannot
reset it (the class behind the ~2 h all-routes connect-timeout turns of 2026-12-05/06, where
per-attempt timeouts multiplied by routes x retries x cycles). A successful response or a new
turn clears it (``fallback_cooldown.clear_noninteractive_transient_retry``). Adapted from
NousResearch/hermes-agent#149674 (closed unmerged): a config-only wall bound (no env vars, no
attempt cap: fast failures are cheap and the unattended same-provider window retries often by
design), a 300 s default, and counting from the first failure instead of from the first ladder
gate.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Optional

from agent.error_classifier import TRANSIENT_REASONS

logger = logging.getLogger("agent.conversation_loop")

_LADDER_BASE_DELAY_S = 15.0
_LADDER_CAP_S = 60.0

# How the user stops the wait on this surface; the ladder text must say so plainly.
_STOP_HINTS = {
    "cli": "press Esc to stop",
    "tui": "press Esc to stop",
    "desktop": "press Esc to stop",
    "api_server": "cancel the request to stop",
    "cron": "",
}
_DEFAULT_STOP_HINT = "send /stop to cancel"


def auto_recovery_cycles(agent: Any) -> int:
    """Configured ``agent.auto_recovery_cycles`` (0 disables the ladder)."""
    return max(int(getattr(agent, "_auto_recovery_cycles", 0) or 0), 0)


def _now() -> float:
    """Monotonic clock seam (tests drive a manual clock through it)."""
    return time.monotonic()


_DEFAULT_MAX_WALL_S = 300.0


def auto_recovery_max_wall_seconds(agent: Any) -> float:
    """``agent.auto_recovery_max_wall_seconds`` for one transient outage (an agent attribute
    overrides config, like the unattended retry window). A non-positive or non-finite value
    removes the bound; an unparseable one keeps the default."""
    raw = getattr(agent, "_auto_recovery_max_wall_s", None)
    if raw is None:
        from hermes_cli.config import load_config_readonly
        section = (load_config_readonly() or {}).get("agent")
        raw = section.get("auto_recovery_max_wall_seconds") if isinstance(section, dict) else None
    try:
        parsed = _DEFAULT_MAX_WALL_S if raw is None else float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_MAX_WALL_S
    return parsed if math.isfinite(parsed) and parsed > 0 else math.inf


def record_outage_attempt(agent: Any) -> dict[str, float]:
    """Count one settled transient failure in the turn-wide outage ledger, opening it on the
    first failure. Wall time runs from that first failure, so it includes every retry,
    backoff wait, fallback repeat and recovery cycle of this outage."""
    now = _now()
    totals = getattr(agent, "_recovery_totals", None)
    if not isinstance(totals, dict):
        # The first failed attempt already burned its own connect/TTFB wait before failing:
        # back-date the ledger to that attempt's start (wall clock, as the loop stamps it).
        attempt_start = getattr(agent, "_current_api_request_started_at", None)
        spent = 0.0
        if isinstance(attempt_start, (int, float)) and not isinstance(attempt_start, bool):
            spent = min(max(time.time() - float(attempt_start), 0.0), 86400.0)
        totals = {"attempts": 0, "started": now - spent, "wall_s": 0.0}
        agent._recovery_totals = totals
    totals["attempts"] = int(totals.get("attempts") or 0) + 1
    totals["wall_s"] = max(now - float(totals.get("started") or now), 0.0)
    return totals


def record_transient_outage_attempt(agent: Any, classified: Any) -> bool:
    """Count ``classified`` in the outage ledger when it is a transient failure; True if counted."""
    from agent.error_classifier import TRANSIENT_REASONS
    if classified.reason not in TRANSIENT_REASONS:
        return False
    record_outage_attempt(agent)
    return True


def outage_bound_exceeded(agent: Any) -> bool:
    """True once this outage has spent its wall bound."""
    totals = getattr(agent, "_recovery_totals", None)
    if not isinstance(totals, dict):
        return False
    return float(totals.get("wall_s") or 0.0) >= auto_recovery_max_wall_seconds(agent)


def outage_remaining_seconds(agent: Any) -> float:
    """Seconds left in this outage's wall bound (``inf`` when unbounded or none is open)."""
    totals = getattr(agent, "_recovery_totals", None)
    if not isinstance(totals, dict):
        return math.inf
    elapsed = max(_now() - float(totals.get("started") or _now()), 0.0)
    return max(auto_recovery_max_wall_seconds(agent) - elapsed, 0.0)


def recovery_totals(agent: Any) -> tuple[float, float]:
    """``(attempts, wall seconds)`` banked for this outage; zeros when none is open."""
    totals = getattr(agent, "_recovery_totals", None)
    if not isinstance(totals, dict):
        return 0.0, 0.0
    return float(totals.get("attempts") or 0.0), float(totals.get("wall_s") or 0.0)


def ladder_wait_seconds(cycle: int, api_error: Any) -> float:
    """Wait before recovery ``cycle`` (1-based): jittered 15/30/60/60/60 s, or the provider's
    ``Retry-After`` when present, bounded by ``LIVE_RETRY_WAIT_CAP_S`` like every transient retry."""
    from agent.retry_utils import LIVE_RETRY_WAIT_CAP_S, jittered_backoff, provider_retry_after_seconds
    retry_after = provider_retry_after_seconds(api_error)
    if retry_after is not None:
        return min(retry_after, LIVE_RETRY_WAIT_CAP_S)
    return jittered_backoff(cycle, base_delay=_LADDER_BASE_DELAY_S, max_delay=_LADDER_CAP_S, jitter_ratio=0.2)


def ladder_eligible(agent: Any, classified: Any) -> bool:
    """True when the ladder may engage: cycles configured, a transient transport verdict (auth, format,
    policy, billing, overflow ... are deterministic for this request), and no answer text streamed to
    the user yet (delivered text is never replayed by this path)."""
    if auto_recovery_cycles(agent) <= 0 or classified.reason not in TRANSIENT_REASONS:
        return False
    streamed = getattr(agent, "_current_streamed_assistant_text", "") or ""
    return not agent._has_content_after_think_block(streamed)


def ladder_notice(agent: Any, *, wait_s: float, cycle: int, total: int) -> str:
    hint = _STOP_HINTS.get(str(getattr(agent, "platform", "") or "").lower(), _DEFAULT_STOP_HINT)
    text = f"⏳ Provider temporarily unavailable — retrying automatically in {wait_s:.0f}s (cycle {cycle}/{total})"
    return f"{text}; {hint}" if hint else text


def auto_recover_after_exhaustion(
    agent: Any, api_error: Any, classified: Any, _retry: Any, *, messages: Any,
    conversation_history: Any, api_call_count: int,
) -> Optional[dict[str, Any]]:
    """Run one recovery cycle after retries + fallback exhausted. Returns ``{"action": "continue"}``
    when the wait completed (caller zeroes ``retry_count`` and re-enters the retry loop),
    ``{"action": "break"}`` when a steering correction arrived mid-wait, ``{"action": "return",
    "result": …}`` when the user interrupted, and ``None`` when the ladder does not apply or is spent."""
    from agent.turn_interrupt_exit import interruptible_backoff_sleep

    if not ladder_eligible(agent, classified):
        return None
    cycle = int(getattr(_retry, "auto_recovery_cycles_used", 0) or 0) + 1
    wait_s = ladder_wait_seconds(cycle, api_error)
    # A cycle whose wait alone outlasts the outage bound could only retry after the deadline.
    if outage_bound_exceeded(agent) or wait_s >= outage_remaining_seconds(agent):
        attempts, wall_s = recovery_totals(agent)
        cycles_used = int(getattr(_retry, "auto_recovery_cycles_used", 0) or 0)
        cycle_part = f"{cycles_used} recovery cycles, " if cycles_used else ""
        agent._buffer_diagnostic_status(
            f"⏳ Automatic recovery gave up after {cycle_part}{attempts:.0f} attempts over {wall_s / 60.0:.1f}m — the provider is still unavailable."
        )
        return None
    total = auto_recovery_cycles(agent)
    used = int(getattr(_retry, "auto_recovery_cycles_used", 0) or 0)
    if used >= total:
        agent._buffer_diagnostic_status(
            f"⏳ Automatic recovery gave up after {total} cycles — the provider is still unavailable."
        )
        return None
    _retry.auto_recovery_cycles_used = cycle
    notice = ladder_notice(agent, wait_s=wait_s, cycle=cycle, total=total)
    # Keep the countdown on the retry-status buffer: it is replayed only if the
    # terminal path proves that the whole ladder failed, and is cleared when a
    # later cycle succeeds. The wait rail remains live for spinner /
    # thinking.delta / activity-heartbeat surfaces and keeps /stop responsive.
    agent._buffer_diagnostic_status(notice)
    agent._emit_diagnostic_wait(notice)
    logger.warning(
        "%sProvider unavailable (%s) — auto-recovery cycle %d/%d, retrying in %.0fs %s",
        agent.log_prefix, classified.reason.value, cycle, total, wait_s, agent._client_log_context(),
    )
    interrupted = interruptible_backoff_sleep(
        agent, wait_s, _retry, messages=messages, conversation_history=conversation_history,
        api_call_count=api_call_count,
        abort_message="Interrupt detected during automatic recovery wait, aborting.",
        interrupt_text=f"Operation interrupted: waiting for the provider to recover (cycle {cycle}/{total}).",
        activity_label=f"auto-recovery wait ({cycle}/{total})",
    )
    if interrupted is not None:
        return {"action": "return", "result": interrupted}
    if _retry.restart_with_redirected_messages:
        return {"action": "break"}
    return {"action": "continue"}
