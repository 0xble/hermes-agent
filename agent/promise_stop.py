"""Keep a messaging reply from promising a later update without a live wake handle."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# Prefer a missed match to rewriting normal replies such as "I'll share what I found: …".
# Posting is ambiguous unless the model names a later time or the current delivery location.
# Posting/sending is first-person singular only ("we'll send Joe the link once…" describes a
# workflow), and "here:" introduces content delivered now, not later.
_PROMISE_RE = re.compile(
    r"\b(?:(?:i|we)(?:['’]ll| will)\s+"
    r"(?:follow[\s-]up(?![^.!?\n]{0,80}\bnow\b)|"
    r"(?:report|circle)\s+back\s+(?:later|tomorrow|when|once)|"
    r"let you know\s+(?:later|tomorrow|when|once)|"
    r"get back to you\s+(?:later|tomorrow|when|once)|"
    r"update you\s+(?:later|tomorrow|when|once))|"
    r"i(?:['’]ll| will)\s+(?:post|share|send)\b[^.!?\n:]{0,100}\b"
    r"(?:here|in this thread|later|tomorrow|when|once)(?![^.!?\n]*:))\b",
    re.IGNORECASE,
)
_PROMISE_SENTENCE_RE = re.compile(r"[^.!?\n]*(?:" + _PROMISE_RE.pattern + r")[^.!?\n]*[.!?]?[ \t]*", re.IGNORECASE)
# Don't treat a promise quoted in a draft, block quote or code sample as the agent's own.
_QUOTED_RE = re.compile(r'```[\s\S]*?(?:```|\Z)|`[^`\n]+`|(?m:^\s*>[^\n]*)|"[^"\n]+"|“[^”\n]+”')
_WAKE_TOOLS = frozenset({
    "cronjob", "cronjob_manage", "delegate_task", "terminal",
    "goal_set", "loop_set", "kanban_create",
})
# Persisted goal/loop mutations that leave an active session wake behind.
_GOAL_LOOP_WAKE_ACTIONS = frozenset({"set", "revise", "replace", "resume", "wait"})
PROMISE_STOP_FLAG = "_promise_stop_synthetic"
PROMISE_STOP_BLOCKER = "I couldn't finish the check or arrange a follow-up in this turn."
PROMISE_STOP_NUDGE = (
    "[System: your reply was not sent. It promises an update without a follow-up that can deliver it. "
    "Finish the work now, start background work with a completion notice, or create a one-shot cron job "
    "that delivers the answer to this exact chat and thread. If you cannot do one of those, give the "
    "available result or explain the blocker without promising a later update.]"
)


def reply_promises_followup(text: Any) -> bool:
    return isinstance(text, str) and bool(_PROMISE_RE.search(_QUOTED_RE.sub("\n", text)))


def withdraw_promise(text: str) -> str:
    """Keep a held reply's real content: drop only its unbacked promise sentences, then say the
    follow-up was not arranged. Falls back to the blocker alone when nothing else is left."""
    rest = _PROMISE_SENTENCE_RE.sub("", text).strip()
    if not rest or reply_promises_followup(rest):
        return PROMISE_STOP_BLOCKER
    return f"{rest}\n\n{PROMISE_STOP_BLOCKER}"


def _object(value: Any) -> dict:
    if isinstance(value, list):  # tool results can be transport text blocks
        value = "".join(str(p.get("text") or "") for p in value if isinstance(p, dict))
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _cron_job_delivers_here(job_id: str) -> bool:
    """A create receipt alone does not prove that a job will fire back into this thread."""
    from cron.jobs import get_job
    from gateway.session_context import get_session_env

    try:
        job = get_job(job_id)
    except Exception:
        # A failed/corrupt readback is not proof of a wake. The stop gate must
        # take its bounded recovery path rather than aborting the turn.
        logger.warning("Promise guard could not read back cron job %s", job_id, exc_info=True)
        return False
    if not job or not job.get("enabled") or not job.get("next_run_at"):
        return False
    repeat = job.get("repeat") or {}
    if repeat.get("times") != 1 or repeat.get("completed", 0) != 0:
        return False
    route = tuple(get_session_env(f"HERMES_SESSION_{key}") or "" for key in ("PLATFORM", "CHAT_ID", "THREAD_ID"))
    if not route[0] or not route[1]:
        return False
    # Compare where the scheduler will actually post, not the stored origin: a Slack home-channel
    # origin can be redirected to the home thread or top level.
    try:
        from cron.scheduler_delivery import _resolve_delivery_targets
        targets = _resolve_delivery_targets(job)
    except Exception:
        logger.warning("Promise guard could not resolve cron job %s delivery", job_id, exc_info=True)
        return False
    return any(
        tuple(str(t.get(k) or "") for k in ("platform", "chat_id", "thread_id")) == route
        for t in targets if isinstance(t, dict)
    )


def _is_handle(name: str, arguments: dict, result: dict) -> bool:
    if name == "kanban_create":
        # The card's completion returns here only when it is subscribed to this conversation.
        task_id = result.get("task_id")
        return result.get("ok") is True and isinstance(task_id, str) and bool(task_id) and result.get("subscribed") is True
    if name in ("goal_set", "loop_set"):
        action = str(result.get("action") or arguments.get("action") or "").strip().lower()
        state = _object(result.get("state"))
        return (
            result.get("success") is True
            and result.get("persisted") is True
            and action in _GOAL_LOOP_WAKE_ACTIONS
            and state.get("status", "active") == "active"
            and (result.get("loop_status") or "active") == "active"
        )
    if name == "delegate_task":
        # A partial batch can report an error and still have accepted units.
        return (
            result.get("mode") == "background"
            and result.get("status") in ("dispatched", "queued", "partial")
            and bool(result.get("delegation_id") or result.get("units"))
        )
    if name == "terminal":
        session_id = result.get("session_id")
        if not (result.get("notify_on_complete") is True and isinstance(session_id, str)
                and session_id and not result.get("error")):
            return False
        try:
            from tools.process_registry import process_registry
            return not process_registry.is_completion_consumed(session_id)
        except Exception:
            logger.warning("Promise guard could not read process %s completion state", session_id, exc_info=True)
            return False
    if name not in ("cronjob", "cronjob_manage") or result.get("success") is not True or result.get("error"):
        return False
    action = str(arguments.get("action") or "").strip().lower()
    if action in ("run", "run_now", "trigger"):
        job = _object(result.get("job"))
        return job.get("execution_mode") == "background" and bool(job.get("delegation_id"))
    job_id = result.get("job_id")
    return action == "create" and isinstance(job_id, str) and bool(job_id) and _cron_job_delivers_here(job_id)


def _call_has_handle(call: dict, result: dict) -> bool:
    fn = call.get("function") or {}
    name = fn.get("name")
    if name in _WAKE_TOOLS:
        return _is_handle(name, _object(fn.get("arguments")), result)
    if name != "tool_call":
        return False
    from tools.tool_search_validation import normalize_tool_call_entries

    entries, error = normalize_tool_call_entries(_object(fn.get("arguments")))
    if error:
        return False
    if len(entries) == 1:
        entry = entries[0]
        return _is_handle(entry["name"], entry["arguments"], result)
    for item in result.get("results") or ():
        if not isinstance(item, dict) or item.get("error"):
            continue
        index = item.get("index")
        if type(index) is not int or not 0 <= index < len(entries):
            continue
        entry = entries[index]
        if item.get("name") == entry["name"] and _is_handle(entry["name"], entry["arguments"], _object(item.get("response"))):
            return True
    return False


def turn_has_wake_handle(messages: list[dict], turn_user_idx: int | None = None) -> bool:
    from agent.conversation_compression_scaffolding import is_user_role_scaffolding

    # The turn's anchored user row is the boundary. Inferring it from user-row text would let a
    # new input that looks like scaffolding reuse an earlier turn's handle.
    # Compression can re-anchor the index past the turn's user row; then the boundary is unknown
    # and the scan falls back to the latest real user row.
    anchored = False
    if (isinstance(turn_user_idx, int) and 0 <= turn_user_idx < len(messages)
            and messages[turn_user_idx].get("role") == "user"):
        anchored, messages = True, messages[turn_user_idx + 1:]
    results: dict[str, Any] = {}
    for row in reversed(messages):
        role = row.get("role")
        if not anchored and role == "user" and not is_user_role_scaffolding(row):
            break
        if role == "tool" and (call_id := row.get("tool_call_id")):
            results[call_id] = row.get("content")
        if role == "assistant":
            for call in row.get("tool_calls") or ():
                if (call_id := call.get("id")) in results and _call_has_handle(call, _object(results.pop(call_id))):
                    return True
    return False


def promise_guard_applies(agent: Any) -> bool:
    from agent.delegation_context import is_delegated_child_context
    from gateway.session_context import session_is_messaging_surface

    return (
        str(getattr(agent, "platform", "")).lower() != "cron"
        and not is_delegated_child_context()
        and getattr(agent, "_turn_reply_expected", None) is not False
        and session_is_messaging_surface()
    )
