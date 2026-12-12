"""The visible fallback for a failed background delegation, built from the producer's event data.

``replace_completion_silence`` swaps a fixed blocker in when the parent answers a failed completion
with a silence marker, so a failure is never hidden. This module decides what that blocker says and
whether it posts at all:

* specific: the failed child's goal (first words) and a cause class from its typed
  ``failure_reason`` / ``status``, never from prose in ``error`` or ``summary``;
* silent when the producer says Hermes scheduled a retry (``retry_scheduled``, stamped from the
  durable retry plan): the completion text still reaches the owning session, which is where it is
  recorded, and the user is not messaged. A failure no retry covers still posts;
* collapsed: at most one visible fallback per topic per cause per window, with the next one after
  the window carrying a count of the ones merged since.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("gateway.run")

COLLAPSE_WINDOW_S = 6 * 3600.0  # the reported incident repeated about hourly for 6 hours
_GOAL_WORDS, _GOAL_CHARS = 8, 70
_MAX_REMEMBERED_IDS = 64

# failure_reason -> short cause clause. Typed values from agent/error_classifier.py only.
_CAUSE = {
    "rate_limit": "hit a provider rate limit",
    "upstream_rate_limit": "hit a provider rate limit",
    "overloaded": "failed because the provider was overloaded",
    "server_error": "failed on a provider error",
    "timeout": "timed out",
    "incomplete_response": "failed on an incomplete provider response",
    "upstream_blocked": "was blocked upstream",
    "billing": "ran out of provider credits",
    "content_policy_blocked": "was blocked by the provider's content policy",
    "context_overflow": "ran out of context",
}
_STATUS_CAUSE = {"timeout": "timed out", "interrupted": "was interrupted", "cancelled": "was cancelled",
                 "stalled": "stalled", "unknown": "ended with an unknown outcome"}
_DEFAULT_CAUSE = "crashed"
_OK_STATUSES = frozenset({"completed", "success"})
# A child promised an automatic resume is pending, not failed (see tools.delegate_tool_auto_resume).
_NOT_FAILED = _OK_STATUSES | {"waiting_to_resume"}


@dataclass(frozen=True)
class DelegationFailure:
    goal: str
    cause: str
    extra_failed: int
    recoverable: bool

    def blocker(self) -> str:
        more = f" (and {self.extra_failed} more)" if self.extra_failed else ""
        return f"I couldn't finish the follow-up: delegated work \"{self.goal}\"{more} {self.cause}."


def _first_words(goal: Any) -> str:
    words = str(goal or "").split()
    text = " ".join(words[:_GOAL_WORDS])
    if len(text) > _GOAL_CHARS:
        text = text[:_GOAL_CHARS].rstrip()
    return text + ("…" if len(words) > _GOAL_WORDS or len(text) < len(" ".join(words)) else "") if text else "background task"


def _cause_of(entry: dict) -> str:
    reason = str(entry.get("failure_reason") or "")
    if reason in _CAUSE:
        return _CAUSE[reason]
    return _STATUS_CAUSE.get(str(entry.get("status") or "").lower(), _DEFAULT_CAUSE)


def delegation_failure(evt: dict) -> DelegationFailure | None:
    """Summarize a failed ``async_delegation`` event, or None when no child failed."""
    entries = [r for r in (evt.get("results") or []) if isinstance(r, dict)]
    failed: list[dict] = [r for r in entries if str(r.get("status") or "completed").lower() not in _NOT_FAILED]
    if not failed:
        if str(evt.get("status") or "completed").lower() in _OK_STATUSES:
            return None
        failed = [{"status": evt.get("status"), "failure_reason": evt.get("failure_reason")}]
    first = failed[0]
    goals = evt.get("goals") if isinstance(evt.get("goals"), list) else []
    index = first.get("task_index")
    goal = goals[index] if type(index) is int and 0 <= index < len(goals) else (goals[0] if len(goals) == 1 else None)
    goal = goal or evt.get("goal")
    causes = {_cause_of(r) for r in failed}
    recoverable = evt.get("retry_scheduled") is True
    return DelegationFailure(goal=_first_words(goal), cause=_cause_of(first) if len(causes) == 1 else "failed",
                             extra_failed=len(failed) - 1, recoverable=recoverable)


class FallbackThrottle:
    """Per topic and cause: show one fallback per window, count the rest. Idempotent per delegation,
    because a delivery retry or restart spool prepares the same event again."""

    def __init__(self, window_s: float = COLLAPSE_WINDOW_S) -> None:
        self._window_s = window_s
        self._lock = threading.Lock()
        self._state: dict[tuple[str, str], dict] = {}

    def decide(self, topic: str, cause: str, delegation_id: str, now: float | None = None) -> tuple[bool, int]:
        """``(visible, merged)``: whether to show the fallback, and how many were merged into it."""
        now = time.time() if now is None else now
        with self._lock:
            entry = self._state.setdefault((topic, cause), {"at": None, "merged": 0, "seen": {}})
            if delegation_id and delegation_id in entry["seen"]:
                return entry["seen"][delegation_id]
            if entry["at"] is not None and now - entry["at"] < self._window_s:
                entry["merged"] += 1
                decision = (False, 0)
            else:
                decision = (True, entry["merged"])
                entry["at"], entry["merged"] = now, 0
            if delegation_id:
                entry["seen"][delegation_id] = decision
                while len(entry["seen"]) > _MAX_REMEMBERED_IDS:
                    entry["seen"].pop(next(iter(entry["seen"])))
            return decision


def topic_key(evt: dict) -> str:
    return str(evt.get("session_key") or "") or ":".join(
        str(evt.get(k) or "") for k in ("platform", "chat_id", "thread_id"))


_THROTTLE = FallbackThrottle()
_KEY_SEP = "\x1f"


def fallback_key(evt: dict, failure: DelegationFailure) -> str:
    """Identity the throttle collapses on: topic, cause class, and this delegation (for idempotence)."""
    return _KEY_SEP.join((topic_key(evt), failure.cause, str(evt.get("delegation_id") or "")))


def throttled_blocker(blocker: str, key: str) -> str | None:
    """The blocker to post now (with a merged count appended), or None to stay silent in this window."""
    topic, _, rest = key.partition(_KEY_SEP)
    cause, _, delegation_id = rest.partition(_KEY_SEP)
    visible, merged = _THROTTLE.decide(topic, cause, delegation_id)
    if not visible:
        logger.info("Collapsed repeat delegation failure fallback topic=%s cause=%s delegation=%s",
                    topic, cause, delegation_id)
        return None
    if merged:
        blocker += f" {merged} similar failure{'s' if merged != 1 else ''} since the last report."
    return blocker
