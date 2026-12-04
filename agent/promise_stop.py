"""Turn-end guard for a messaging reply that promises a later update with nothing to deliver it.

A gateway agent only speaks when a turn runs. A reply such as "I'm checking X. I'll post the
answer here." that ends the turn without starting background work or scheduling a job leaves no
event that will ever wake the agent again, so the promise silently lapses. Prompt rules alone did
not stop this in production (an Everguide Slack thread on 2026-12-03 waited over an hour for an
answer that no job or process existed to produce).

The guard is structural, not a classifier: it fires only when the final text matches a narrow
first-person "I'll post / report back / follow up / let you know" shape AND the turn holds no
wake handle (a cron job, kanban card, goal, loop, notify-on-complete background process, or
background delegation). Detection stays narrow on purpose: a missed promise costs nothing new,
while a false positive costs one extra model call. It nudges once, then lets the reply through.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

_DEFAULT_MAX_ATTEMPTS = 1

# First-person future update to the reader, e.g. "I'll post both answers here", "I will report
# back", "I'll follow up once it lands", "I'll let you know". Curly apostrophes included.
_PROMISE_RE = re.compile(
    r"\b(?:i(?:['\u2019]ll| will| am going to|['\u2019]m going to)|we(?:['\u2019]ll| will))\s+"
    r"(?:(?:then|also|just|come back and|circle back and)\s+)?"
    r"(?:post|report(?:\s+back)?|follow[\s-]up|update\s+(?:you|this|the\s+thread|here)|get\s+back"
    r"|let\s+(?:you|y['\u2019]all|everyone|the\s+team)\s+know|circle\s+back|check\s+back|ping\s+(?:you|here)"
    r"|share\s+(?:the|what|both|it|them|results?|findings)|send\s+(?:the|an?\s+)?(?:update|results?|answer))\b",
    re.IGNORECASE,
)

# Tools whose successful call leaves something that will wake this session later.
_SCHEDULING_TOOLS = frozenset({
    "cronjob", "cronjob_manage", "kanban_create", "kanban_schedule", "goal_set", "loop_set",
})
_DELEGATE_TOOLS = frozenset({"delegate_task"})
_TERMINAL_TOOLS = frozenset({"terminal"})
_WRAPPER_TOOLS = frozenset({"tool_call"})

_SYNTHETIC_FLAG = "_promise_stop_synthetic"


def reply_promises_followup(text: Any) -> bool:
    """Whether ``text`` makes a first-person promise of a later update to the reader."""
    return isinstance(text, str) and bool(_PROMISE_RE.search(text))


def _args(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _calls(tc: Any) -> list[tuple[str, dict, str]]:
    """(name, args, call_id) for a tool call, expanding the deferred ``tool_call`` wrapper."""
    if isinstance(tc, dict):
        raw_fn = tc.get("function")
        fn: dict = raw_fn if isinstance(raw_fn, dict) else {}
        name = str(fn.get("name") or tc.get("name") or "")
        args = _args(fn.get("arguments", tc.get("arguments")))
        call_id = str(tc.get("id") or "")
    else:
        fn_obj = getattr(tc, "function", None)
        name = str(getattr(fn_obj, "name", "") or getattr(tc, "name", "") or "")
        args = _args(getattr(fn_obj, "arguments", None) if fn_obj is not None else getattr(tc, "arguments", None))
        call_id = str(getattr(tc, "id", "") or "")
    if name in _WRAPPER_TOOLS:
        raw_inner = args.get("calls")
        inner: list = raw_inner if isinstance(raw_inner, list) else [args]
        return [(str(c.get("name") or ""), _args(c.get("arguments")), call_id)
                for c in inner if isinstance(c, dict)]
    return [(name, args, call_id)]


def _result_text(content: Any) -> str:
    if isinstance(content, list):  # multimodal tool content
        return " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else ""


def _failed(text: str) -> bool:
    """A tool result that plainly reports failure leaves no handle."""
    head = text.lstrip()[:400].lower()
    return (head.startswith('{"error"') or '"success": false' in head or '"ok": false' in head
            or head.startswith("error"))


def _is_handle(name: str, args: dict, result: str) -> bool:
    """Judged from the tool RESULT where the runtime, not the model, decides the mode: delegation
    policy picks inline vs background, and the terminal can auto-arm or yield to a notify watcher."""
    if not result or _failed(result):
        return False
    if name in _SCHEDULING_TOOLS:
        action = str(args.get("action") or "create").lower()
        return action in {"create", "add", "set", "schedule", "update", "replace", "revise", "wait", "resume"}
    compact = result.replace(" ", "")
    if name in _DELEGATE_TOOLS:
        # Inline delegations finish inside this turn; only a background dispatch wakes us later.
        return '"mode":"background"' in compact and '"status":"dispatched"' in compact
    if name in _TERMINAL_TOOLS:
        return '"notify_on_complete":true' in compact
    return False


def _turn_window(messages: list[dict]) -> list[dict]:
    """Rows since the latest non-synthetic user row: this turn's tool work."""
    rows: list[dict] = []
    for msg in reversed(messages or ()):
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "user" and not msg.get(_SYNTHETIC_FLAG):
            break
        rows.append(msg)
    rows.reverse()
    return rows


def turn_has_wake_handle(messages: Iterable[dict] | None) -> bool:
    """True if this turn started background work or scheduled something that will wake the session."""
    window = _turn_window(list(messages or ()))
    results = {str(m.get("tool_call_id") or ""): _result_text(m.get("content")) for m in window
               if m.get("role") == "tool"}
    for msg in window:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            for name, args, call_id in _calls(tc):
                if _is_handle(name, args, results.get(call_id, "")):
                    return True
    return False


def _guard_applies(agent: Any) -> bool:
    try:
        from agent.delegation_context import is_delegated_child_context
        from gateway.session_context import session_is_messaging_surface
    except Exception:
        return False
    if is_delegated_child_context() or str(getattr(agent, "platform", "") or "").lower() == "cron":
        return False
    if getattr(agent, "_turn_reply_expected", None) is False:
        return False
    return session_is_messaging_surface()


def build_promise_stop_nudge(
    agent: Any, final_response: Any, messages: Iterable[dict] | None, *, attempts: int = 0,
    max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
) -> Optional[str]:
    """Synthetic follow-up when a messaging reply promises a later update the turn cannot keep;
    ``None`` when the guard should not fire."""
    if attempts >= max_attempts or not reply_promises_followup(final_response):
        return None
    if not _guard_applies(agent) or turn_has_wake_handle(messages):
        return None
    return (
        "[System: your reply was NOT sent. It promises a later update in this chat, but this turn "
        "started no background work and scheduled nothing, so nothing will wake you to keep that "
        "promise once this turn ends. Do one of these now, then write the reply again:\n"
        "1. Finish the work in this turn and give the answer itself.\n"
        "2. Schedule a one-off job delivered to this same chat/thread (cronjob create) that does "
        "the check and posts the result, then promise only what that job will do.\n"
        "3. Start the work in the background with a completion notice (background delegate_task, "
        "or terminal with background and notify_on_complete).\n"
        "4. Drop the promise: say what you found so far and what is still open.]"
    )


__all__ = ["build_promise_stop_nudge", "reply_promises_followup", "turn_has_wake_handle"]
