"""Keep a messaging reply from promising a later update without a live wake handle."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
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
# Count only independent scheduling. A process, subscription or delegation
# can confirm completion but cannot wake this conversation if it never ends.
_WAKE_TOOLS = frozenset({"cronjob", "cronjob_manage", "goal_set", "loop_set"})
_GOAL_LOOP_WAKE_ACTIONS = frozenset({"set", "revise", "replace", "resume", "wait"})
PROMISE_STOP_FLAG = "_promise_stop_synthetic"
PROMISE_STOP_BLOCKER = "I couldn't finish the check or arrange a follow-up in this turn."
FOLLOWUP_TIMING_FALLBACK = (
    "If no timing rule applies, check in about 15 minutes and double the interval while the result is pending."
)
PROMISE_STOP_NUDGE = (
    "[System: your reply was not sent. A completion notice cannot detect a stall. "
    "Finish now or verify an existing one-shot for this chat and thread. "
    "Use cronjob_manage with action=list and job_id set to the exact ID. "
    "If needed, create a silent one-shot check using the response timing rules. "
    f"{FOLLOWUP_TIMING_FALLBACK} "
    "Otherwise give the available result or explain the blocker without promising an update.]"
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
    from cron import jobs, jobs_oneshot
    from gateway.session_context import get_session_env

    try:
        job = jobs.get_raw_job(job_id)
        if not job or not jobs_oneshot.pending_oneshot(job):
            return False
    except Exception:
        # A failed/corrupt readback is not proof of a wake. The stop gate must
        # take its bounded recovery path rather than aborting the turn.
        logger.warning("Promise guard could not read back cron job %s", job_id, exc_info=True)
        return False
    route = tuple(get_session_env(f"HERMES_SESSION_{key}") or "" for key in ("PLATFORM", "CHAT_ID", "THREAD_ID"))
    if not route[0] or not route[1]:
        return False
    # Compare where the scheduler will actually post, not the stored origin: a Slack home-channel
    # origin can be redirected to the home thread or top level.
    try:
        from cron.scheduler_delivery import _resolve_delivery_targets
        from cron.scheduler_delivery_sessions import preserves_delivery_surface

        return any(
            tuple(str(t.get(k) or "") for k in ("platform", "chat_id", "thread_id")) == route
            and preserves_delivery_surface(job, t)
            for t in _resolve_delivery_targets(job) if isinstance(t, dict)
        )
    except Exception:
        logger.warning("Promise guard could not resolve cron job %s delivery", job_id, exc_info=True)
        return False


@dataclass
class _WakeEvidence:
    controls: set[str] = field(default_factory=set)
    cron: list[tuple[dict, dict]] = field(default_factory=list)


def _has_pending_cron(receipts: list[tuple[dict, dict]]) -> bool:
    # Replay oldest first. A local listing can identify a candidate but cannot
    # confirm that the provider registered it or undo a registration failure.
    registered: dict[str, bool | None] = {}
    reported = None
    for arguments, result in reversed(receipts):
        action = str(arguments.get("action") or result.get("action") or "").strip().lower()
        job = _object(result.get("job"))
        job_id = job.get("job_id") or result.get("job_id")
        if result.get("scheduler_registered") is False and isinstance(job_id, str) and job_id:
            registered[job_id] = False
            continue
        if result.get("success") is not True or result.get("error"):
            continue
        if isinstance(result.get("gateway_running"), bool):
            reported = result["gateway_running"]
        if action == "list":
            job_id = arguments.get("job_id")
            jobs = result.get("jobs")
            if (isinstance(job_id, str) and job_id and isinstance(jobs, list)
                    and any(isinstance(j, dict) and j.get("job_id") == job_id for j in jobs)):
                registered.setdefault(job_id, None)
        elif action in ("create", "update", "resume") and isinstance(job_id, str) and job_id:
            # Only enabled creates wait for register_job. Other edits merely
            # notify the provider best-effort and may change the occurrence.
            if result.get("scheduler_registered") is True or (action == "create" and job.get("enabled") is True):
                registered[job_id] = True
            elif registered.get(job_id) is not False:
                registered[job_id] = None

    if not registered:
        return False
    from hermes_cli.cron import _active_cron_provider_name, _builtin_gateway_liveness

    builtin = _active_cron_provider_name() == "builtin"
    if not any(_cron_job_delivers_here(job_id) for job_id, confirmed in registered.items()
               if confirmed is True or (confirmed is None and builtin)):
        return False
    if not builtin:
        return True
    # An inconclusive probe does not clear a known outage.
    ready = _builtin_gateway_liveness()
    return reported is not False if ready is None else ready


def _is_handle(name: str, arguments: dict, result: dict, seen: _WakeEvidence) -> bool:
    if name in ("cronjob", "cronjob_manage"):
        seen.cron.append((arguments, result))
        return False
    if result.get("success") is not True or result.get("error"):
        return False
    action = str(arguments.get("action") or result.get("action") or "").strip().lower()
    if name in ("goal_set", "loop_set"):
        # Scan newest first. A committed control can end this lifecycle without
        # returning a state (pause/finish), but must not cancel other wakes.
        if name in seen.controls or action == "subgoal_add" or result.get("action", action) != action:
            return False
        if action != "status" and result.get("persisted") is not True and result.get("status") != "applied":
            return False
        if arguments.get("target"):
            # Session controls resolve both bare and qualified addresses before
            # committing. Use that identity, not the spelling of the argument.
            record = _object(result.get("record"))
            requester = record.get("requester_session_id")
            target = record.get("target_session_id")
            if not (requester and target):
                # Older responses omit the record. An applied control has
                # already passed the same-profile check in resolve_target.
                from gateway.session_context import get_session_env

                requester = get_session_env("HERMES_SESSION_ID")
                target = str(arguments["target"]).strip()
                if target.startswith("hermes:"):
                    target = target.partition("/")[2]
            if not requester or target != requester:
                return False
        if action == "status":
            # An inactive or cleared readback invalidates older receipts. An
            # active readback alone cannot establish that this turn armed it.
            if "state" in result and _object(result["state"]).get("status") != "active":
                seen.controls.add(name)
            return False
        seen.controls.add(name)
        return (
            action in _GOAL_LOOP_WAKE_ACTIONS
            and result.get("persisted") is True
            and _object(result.get("state")).get("status") == "active"
            and result.get("loop_status", "active") == "active"
        )
    return False


def _call_has_handle(call: dict, result: dict, seen: _WakeEvidence) -> bool:
    fn = call.get("function") or {}
    name = fn.get("name")
    if name in _WAKE_TOOLS:
        return _is_handle(name, _object(fn.get("arguments")), result, seen)
    if name != "tool_call":
        return False
    from tools.deferral import normalize_tool_call_entries

    entries, error = normalize_tool_call_entries(_object(fn.get("arguments")))
    if error:
        return False
    if len(entries) == 1:
        entry = entries[0]
        return _is_handle(entry["name"], entry["arguments"], result, seen)
    responses = {}
    for item in result.get("results") or ():
        if not isinstance(item, dict) or item.get("error"):
            continue
        index = item.get("index")
        if type(index) is not int or not 0 <= index < len(entries):
            continue
        if item.get("name") == entries[index]["name"]:
            responses[index] = _object(item.get("response"))
    for index in sorted(responses, reverse=True):
        entry = entries[index]
        if _is_handle(entry["name"], entry["arguments"], responses[index], seen):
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
    seen = _WakeEvidence()
    results: dict[str, Any] = {}
    for row in reversed(messages):
        role = row.get("role")
        if not anchored and role == "user" and not is_user_role_scaffolding(row):
            break
        if role == "tool" and (call_id := row.get("tool_call_id")):
            results[call_id] = row.get("content")
        if role == "assistant":
            for call in reversed(row.get("tool_calls") or ()):
                if (call_id := call.get("id")) in results and _call_has_handle(call, _object(results.pop(call_id)), seen):
                    return True
    return _has_pending_cron(seen.cron)


def promise_guard_applies(agent: Any) -> bool:
    from agent.delegation_context import is_delegated_child_context
    from gateway.session_context import session_is_messaging_surface

    return (
        str(getattr(agent, "platform", "")).lower() != "cron"
        and not is_delegated_child_context()
        and getattr(agent, "_turn_reply_expected", None) is not False
        and session_is_messaging_surface()
    )
