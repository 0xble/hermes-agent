"""Attended-turn exception to the shared fallback cooldown.

Every process on a host shares one breaker record per route (``agent/shared_primary_cooldown.py``).
Hundreds of kanban workers re-arm those records, so on a busy host every fallback can be
"held" at once. For a machine-paced session that is right: it shares the record and waits.

For a person waiting on a reply it is not. On 2026-12-08 an attended turn skipped every
fallback with "has an active shared cooldown" and failed in under a second as "fallback chain
exhausted" without sending one request. Our own backoff record is a guess, not a provider's
refusal, so for an attended turn it yields: the walk binds the earliest-expiring backoff-held
route so the turn makes a real attempt. A provider-declared reset (a quota wall) is the
provider's word and never yields.

See ``maintenance/shared-primary-cooldown.md``.
"""

from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)


def attended_shared_cooldown_routes(agent, unavailable: set) -> list:
    """Chain entries an attended turn may still try although a shared cooldown holds them,
    earliest expiring first: the route most likely to have recovered.

    Only the breaker's own backoff yields; a provider-declared reset (a quota wall) keeps the
    time the provider gave. Empty for kanban workers, cron runs and delegated children, which
    share these records by the hundred, and for routes this turn already ran a request on."""
    from agent.fallback_cooldown import attended_turn
    if not attended_turn(agent):
        return []
    from agent.backend_identity import should_skip_candidate
    from agent.chat_completion_helpers import _fallback_entry_key
    from agent.route_binding import resolve_route_identity
    from agent.shared_primary_probe_runtime import fallback_route_shared_cooldown
    attempted = list(getattr(agent, "_turn_attempted_routes", None) or [])
    eligible = []
    for fb in getattr(agent, "_fallback_chain", None) or []:
        fb_key = _fallback_entry_key(fb)
        fb_provider = (fb.get("provider") or "").strip().lower()
        fb_model = (fb.get("model") or "").strip()
        if fb_key in unavailable or not fb_provider or not fb_model:
            continue
        fb_ident = resolve_route_identity(fb)
        if any(should_skip_candidate(fb_ident, route) for route in attempted):
            continue  # the turn already made its real attempt here
        record = fallback_route_shared_cooldown(fb_provider, fb.get("base_url"), fb_model)
        if record and str(record.get("source") or "") != "provider_reset":
            eligible.append((fb, fb_key, fb_provider, fb_model, record))
    return sorted(eligible, key=lambda item: float(item[4].get("reset_at") or 0.0))


def try_attended_shared_cooldown_route(
    agent, unavailable: set, *, reason, reset_at, shared_adoption: bool, cooldown_seconds,
) -> bool:
    """Bind a route the shared breaker holds so an attended turn makes a real request.

    Called from the fallback walk once every remaining route was skipped for a shared
    cooldown. Yields one route per walk, earliest expiring first; a route the turn then really
    requested is not offered again this turn (``_turn_attempted_routes``). Returns True when a
    route was bound.
    """
    from agent.chat_completion_helpers import _bind_fallback_candidate, _should_skip_fallback_candidate
    routes = attended_shared_cooldown_routes(agent, unavailable)
    if shared_adoption and routes:
        # The turn starts on a primary another process benched. When the primary's own backoff
        # ends no later than the best fallback's, staying on it is the earliest-expiring route
        # (what an unattended turn does): the next request is the primary's real attempt.
        primary = agent._shared_primary_cooldown_record
        if (isinstance(primary, dict) and str(primary.get("source") or "") != "provider_reset"
                and float(primary.get("reset_at") or 0) <= float(routes[0][4].get("reset_at") or 0)):
            return False
    for fb, fb_key, fb_provider, fb_model, record in routes:
        if _should_skip_fallback_candidate(agent, fb, fb_key, fb_provider, fb_model, unavailable,
                                           force_shared_retry_key=fb_key):
            continue
        logger.warning(
            "Fallback chain: every remaining route has a shared cooldown; attended turn makes one "
            "real attempt on %s/%s (its backoff ends in %d s)",
            fb_provider, fb_model, max(0, int(float(record.get("reset_at") or 0) - time.time())))
        if _bind_fallback_candidate(agent, fb, fb_key, fb_provider, fb_model, unavailable, reason=reason,
                                    reset_at=reset_at, shared_adoption=shared_adoption,
                                    cooldown_seconds=cooldown_seconds):
            return True
    return False
