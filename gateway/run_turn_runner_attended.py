"""Attended-state checks at the request boundary: which turns the model switch leaves alone,
and whether a person is attending the topic right now."""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def attended_switch_exempt(runner, ctx, agent) -> bool:
    """Return True when the attended route must not rewrite this agent's request.

    Each owner below resolves its own route, and attended chat state must never replace it:
    a launch-policy session resolves its own frozen or followed route and effort, subagents and
    auxiliary agents inherit their parent's explicit choice, and a session pending bulk reset is
    about to be replaced.
    """
    from gateway.session_policy import policy_for_source
    if policy_for_source(runner, ctx.source) is not None:
        return True
    if getattr(agent, "is_subagent", False) or getattr(agent, "_is_auxiliary", False):
        return True
    return ctx.session_key in (getattr(runner, "_bulk_reset_pending_sessions", set()) or set())


def topic_attended(runner, session_key, *, session_id=None) -> bool:
    """Recent human activity is independent of the attended model and manual pins."""
    from gateway.attended_model import is_active
    if not session_key:
        return False
    return is_active(
        runner._load_attended_activity_stamp(session_key, refresh=True, expected_session_id=session_id),
        now=None, idle_revert_minutes=30,
    )


def mark_topic_attended(runner, ctx, agent, *, commit: bool) -> None:
    """Refresh the main turn's request class after preflight, not during route preparation."""
    if not commit or getattr(agent, "is_subagent", False) or getattr(agent, "_is_auxiliary", False):
        return
    agent._turn_attended = False
    try:
        agent._turn_attended = topic_attended(runner, ctx.session_key, session_id=getattr(ctx, "session_id", None))
    except Exception:
        logger.debug("attended topic check failed", exc_info=True)
