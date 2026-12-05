"""Keep a messaging reply from promising a later update without a live wake handle."""

from __future__ import annotations

import json
import re
from typing import Any

# Prefer a missed match to rewriting normal replies such as "I'll share what I found: …".
# Posting is ambiguous unless the model names a later time or the current delivery location.
_PROMISE_RE = re.compile(
    r"\b(?:i|we)(?:['’]ll| will)\s+"
    r"(?:follow[\s-]up|report back|circle back|let you know|"
    r"(?:post|share|send)\b[^.!?\n:]{0,100}\b(?:here|in this thread|later|tomorrow|when|once)"
    r"|update you\s+(?:later|tomorrow|when|once))\b",
    re.IGNORECASE,
)
# Don't treat a promise quoted in a draft, block quote or code sample as the agent's own.
_QUOTED_RE = re.compile(r'```[\s\S]*?(?:```|\Z)|`[^`\n]+`|(?m:^\s*>[^\n]*)|"[^"\n]+"|“[^”\n]+”')
_WAKE_TOOLS = frozenset({"cronjob", "cronjob_manage", "delegate_task", "terminal"})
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

    job = get_job(job_id)
    if not job or not job.get("enabled") or not job.get("next_run_at"):
        return False
    repeat = job.get("repeat") or {}
    if repeat.get("times") != 1 or repeat.get("completed", 0) != 0:
        return False
    route = tuple(get_session_env(f"HERMES_SESSION_{key}") or "" for key in ("PLATFORM", "CHAT_ID", "THREAD_ID"))
    platform, chat, thread = route
    if not platform or not chat:
        return False
    deliver = str(job.get("deliver") or "local")
    origin = job.get("origin") or {}
    origin_route = tuple(str(origin.get(k) or "") for k in ("platform", "chat_id", "thread_id"))
    target = f"{platform}:{chat}:{thread}" if thread else f"{platform}:{chat}"
    return deliver == target or (deliver == "origin" and origin_route == route)


def _is_handle(name: str, arguments: dict, result: dict) -> bool:
    if name == "delegate_task":
        # A partial batch can report an error and still have accepted units.
        return (
            result.get("mode") == "background"
            and result.get("status") in ("dispatched", "queued", "partial")
            and bool(result.get("delegation_id") or result.get("units"))
        )
    if name == "terminal":
        return result.get("notify_on_complete") is True and bool(result.get("session_id")) and not result.get("error")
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


def turn_has_wake_handle(messages: list[dict]) -> bool:
    from agent.conversation_compression_scaffolding import is_user_role_scaffolding

    results: dict[str, Any] = {}
    for row in reversed(messages):
        role = row.get("role")
        if role == "user" and not is_user_role_scaffolding(row):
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
