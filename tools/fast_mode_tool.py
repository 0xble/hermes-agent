"""``fast_mode``: switch this gateway session to Fast or Ultrafast for a bounded window.

A thin wrapper over ``gateway/fast_mode_control.py``, which shares ``/fast``'s session override,
deadline, live-agent overlay, status countdown and expiry notice.
"""

from __future__ import annotations

import json
from typing import Any

from gateway.session_context import NON_MESSAGING_SESSION_SURFACES, bound_session_key
from tools.registry import registry, tool_error

FAST_MODE_SCHEMA = {
    "name": "fast_mode",
    "description": (
        "Switch this chat session to faster (higher-priority, more expensive) model responses for a "
        "set number of minutes, after which it returns to normal on its own and the user gets a "
        "notice. Call it whenever the user asks for speed in any wording, such as \"go fast for "
        "this meeting\", \"speed up for the next hour\", \"ultrafast please\" or \"back to normal\". "
        "Do not call it on your own initiative. Use tier=fastest unless the user named fast or "
        "ultrafast; it picks Ultrafast where this route offers it, else Fast. Choose minutes from "
        "what the user said (a meeting's remaining length plus a few minutes, an hour, and so on); "
        "longer requests are capped at the route's maximum and the result says so. tier=normal "
        "switches it off now. Only this session changes. Relay the result's message briefly."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "tier": {"type": "string", "enum": ["fastest", "fast", "ultrafast", "normal"],
                     "description": "fastest (default), fast, ultrafast, or normal to switch off."},
            "minutes": {"type": "number",
                        "description": "How long to stay fast, in minutes. Required unless tier=normal."},
        },
        "additionalProperties": False,
    },
}


def _live_runner():
    from gateway.run import _gateway_runner_ref
    return _gateway_runner_ref()


def check_fast_mode_tool() -> bool:
    """A live gateway. The ``fast_mode`` toolset is the surface gate, and each call resolves its
    own session, failing closed outside a gateway chat."""
    return _live_runner() is not None


def fast_mode_tool(args: dict, **_kwargs: Any) -> str:
    from agent.delegation_context import is_delegated_child_context
    from gateway.fast_mode_control import request_fast_mode

    if is_delegated_child_context():
        return tool_error("fast_mode changes the user's chat session, so only the session's own agent may call it.")
    runner = _live_runner()
    session_key = bound_session_key()  # never the process env, which any concurrent turn may have written
    source = runner._get_cached_session_source(session_key) if runner is not None and session_key else None
    platform = str(getattr(getattr(source, "platform", None), "value", "") or "").lower()
    if platform in NON_MESSAGING_SESSION_SURFACES or platform in {"acp", "cron", "subagent"}:
        return tool_error("fast_mode works only in a messaging gateway chat session.")
    result = request_fast_mode(runner, session_key, source, args.get("tier") or "fastest", args.get("minutes"))
    if set(result) - {"fast_available"} == {"error"}:
        return tool_error(result["error"], **{k: v for k, v in result.items() if k != "error"})
    return json.dumps(result, ensure_ascii=False)


registry.register(
    name="fast_mode", toolset="fast_mode", schema=FAST_MODE_SCHEMA,
    handler=fast_mode_tool, check_fn=check_fast_mode_tool,
)
