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


def topic_attended(runner, session_key, user_config) -> bool:
    """Whether a person messaged this topic inside the attended idle window, or pinned it.

    Only genuine user messages move the activity stamp, so relays and wakeups never mark
    their own topic attended.
    """
    from gateway.attended_model import is_active, parse_attended_config
    from gateway.session_attended import session_attended_pin_until, session_attended_pinned
    cfg = parse_attended_config(user_config or {})
    if not cfg.enabled or not session_key:
        return False
    store = getattr(runner, "session_store", None)
    return is_active(
        runner._load_attended_activity_stamp(session_key), now=None,
        idle_revert_minutes=cfg.idle_revert_minutes,
        pinned=session_attended_pinned(store, session_key),
        pin_until=session_attended_pin_until(store, session_key),
    )


def mark_topic_attended(runner, ctx, agent) -> None:
    """Set ``agent._turn_attended`` for this request; subagents and auxiliary agents never are."""
    if getattr(agent, "is_subagent", False) or getattr(agent, "_is_auxiliary", False):
        return
    try:
        agent._turn_attended = topic_attended(runner, ctx.session_key, ctx.user_config)
    except Exception:
        logger.debug("attended topic check failed", exc_info=True)
