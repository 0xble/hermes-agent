"""Kanban owns CPA pre-send defers: the retry-owner key, the defer clock and the turn checkpoint.

Only a Kanban worker's own main-turn requests carry the dedicated retry-owner client key
(``quota_routing.retry_owner_key_env``). CPA answers that key, and only that key, with a typed
pre-send defer (``quota_floor``, ``quota_stale``, ``traffic_defer``) instead of waiting in the
request. The worker then ends its run as a neutral rate-limited requeue and leaves a checkpoint on
the card: the session holding the completed tool results, the quota admission and execution id,
and the first defer time. The next claim resumes that session instead of replaying the card
prompt. A run whose effects are uncertain (a tool that timed out) parks for reconciliation.

The deadline lives here, never in CPA: ``retry_owner_deadline_seconds`` after the first defer the
worker drops the retry-owner key and sends on its ordinary ``included-only`` key, so CPA treats it
like any other background request. Delegated children and auxiliary calls never hold the key: it
is an attribute of the worker's own agent, never part of the ``api_key`` a child copies.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional

DEFER_CODES = frozenset({"quota_floor", "quota_stale", "traffic_defer"})
CHECKPOINT_EVENT = "turn_checkpoint"
DEFAULT_DEADLINE_SECONDS = 1800
RESUME_NOTE = (
    "[System note: this Kanban run was deferred by quota pacing after the tool results above "
    "completed. Continue the same task from those results. Do not repeat a tool call that already "
    "has a result.]"
)


@dataclass(frozen=True, slots=True)
class RetryOwner:
    """The worker's retry-owner lane: the env var holding the key and the absolute drop time."""

    key_env: str
    deadline: Optional[float]

    def active(self, now: Optional[float] = None) -> bool:
        return self.deadline is None or (time.time() if now is None else now) < self.deadline


def settings(config: Mapping[str, Any]) -> tuple[str, float]:
    section = config.get("quota_routing") if isinstance(config, Mapping) else None
    section = section if isinstance(section, Mapping) else {}
    key_env = str(section.get("retry_owner_key_env") or "").strip()
    raw = section.get("retry_owner_deadline_seconds", DEFAULT_DEADLINE_SECONDS)
    try:
        deadline = float(raw)
    except (TypeError, ValueError):
        deadline = float(DEFAULT_DEADLINE_SECONDS)
    return key_env, max(0.0, deadline)


def retry_owner_for(config: Mapping[str, Any], first_defer_at: Optional[float]) -> Optional[RetryOwner]:
    """The lane a Kanban worker arms, or None when no retry-owner key is configured."""
    key_env, window = settings(config)
    if not key_env:
        return None
    return RetryOwner(key_env, None if first_defer_at is None else float(first_defer_at) + window)


def apply_retry_owner(agent: Any, kwargs: dict) -> dict:
    """Send this request on the retry-owner key while the lane is armed and inside its deadline.

    CPA authenticates ``Authorization`` before ``x-api-key``, so the bearer override wins on every
    wire. Past the deadline, or with the key unset, the request keeps the ordinary key."""
    owner = getattr(agent, "_quota_retry_owner", None)
    if not isinstance(owner, RetryOwner) or not owner.active():
        return kwargs
    from hermes_cli.config import get_env_value
    key = (get_env_value(owner.key_env) or "").strip()
    if not key:
        return kwargs
    headers = {k: v for k, v in (kwargs.get("extra_headers") or {}).items() if k.lower() != "authorization"}
    return {**kwargs, "extra_headers": {**headers, "Authorization": f"Bearer {key}"}}


def typed_defer(api_error: Any) -> Optional[dict[str, Any]]:
    """CPA's typed pre-send defer (503, ``error.code`` in ``DEFER_CODES``, ``retryable: true``)."""
    if getattr(api_error, "status_code", None) != 503:
        return None
    body = getattr(api_error, "body", None)
    err = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else body
    if not isinstance(err, dict) or err.get("code") not in DEFER_CODES or err.get("retryable") is not True:
        return None
    from agent.retry_utils import provider_retry_after_seconds
    return {"code": err["code"], "retry_after": provider_retry_after_seconds(api_error)}


def run_effects(messages: Any) -> tuple[int, bool]:
    """``(tool results, uncertain)`` for a run's messages. Uncertain: a tool whose effect is unknown
    (it timed out) or a call with no recorded result."""
    if not isinstance(messages, list):
        return 0, True
    results: set[str] = set()
    calls: set[str] = set()
    count, uncertain = 0, False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "tool":
            count += 1
            results.add(str(msg.get("tool_call_id") or ""))
            uncertain = uncertain or msg.get("effect_disposition") == "unknown"
        elif msg.get("role") == "assistant":
            for call in msg.get("tool_calls") or ():
                call_id = call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
                if call_id:
                    calls.add(str(call_id))
    return count, uncertain or bool(calls - results)
