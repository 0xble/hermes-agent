"""The ``process_manage`` model tool: list, poll, read, wait on, write to and kill
terminal(background=true) processes held by the process registry."""

from typing import Optional

from terminal_backends.process_registry import _redact_process_result, process_registry
from terminal_backends.process_registry_wait import process_deadline_floor
from tools.registry import registry

PROCESS_SCHEMA = {
    "name": "process_manage",
    # The enum names the verbs; the description keeps only non-obvious semantics
    # (write-vs-submit is the one real trap: a lone \n on a Windows PTY is not Enter).
    # See #95681.
    "description": (
        "Poll, wait on, send input to, or kill terminal(background=true) processes. "
        "Completed results remain retrievable by session_id when resuming their owning conversation "
        "(up to 7 days, newest 64 results per profile; rolling output tail). "
        "poll: status + new output. log: full output, paged. wait: block "
        "until exit, timeout, or until_pattern appearing in output (partial output on timeout). write vs "
        "submit: submit appends Enter — use it to answer prompts; write "
        "sends raw bytes, no newline. close: EOF stdin. kill: terminate. "
        "handoff (subagents only): transfer a running process you started to your parent agent, which then "
        "receives its completion; `data` = one sentence on its purpose. Subagent-owned processes are otherwise "
        "killed when the subagent finishes and their notifications never reach the parent."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "poll", "log", "wait", "kill", "write", "submit", "close", "handoff"]
            },
            "node": {
                "type": "string",
                "description": "Optional configured node. Must match the handle's original node/SSH identity. Omit to use that identity, never the current default. Filters list only when supplied."
            },
            "session_id": {
                "type": "string",
                "description": "From terminal background output; any unique prefix works ('4dae' for proc_4dae56ca81f6). Required except for 'list'."
            },
            "data": {
                "type": "string",
                "description": "Stdin text for write/submit; purpose sentence for handoff."
            },
            "timeout": {
                "type": "integer",
                "description": "Max seconds for 'wait' (default 30 when the process has notify_on_complete, its completion routes to this session, and this session can receive the notice later, else TERMINAL_TIMEOUT; clamped by TERMINAL_TIMEOUT).",
                "minimum": 1
            },
            "offset": {
                "type": "integer",
                "description": "Log line offset (default: last 200)."
            },
            "until_pattern": {"type": "string", "description": "'wait' only: return status 'matched' as soon as this plain substring is in the process output (already-printed output counts), instead of waiting for exit or the timeout."},
            "acknowledge": {"type": "boolean", "description": "'poll' on an exited process: you handled its result, so skip its notify_on_complete turn."},
            "limit": {
                "type": "integer",
                "description": "Max log lines.",
                "minimum": 1
            }
        },
        "required": ["action"]
    }
}


def _list_processes(task_id, node=None) -> dict:
    # Also surface session-scoped background processes (e.g. a forgotten preview
    # server): they share the gateway session_key and can block session reset.
    from tools.process_registry_access import caller_session_key
    return {"processes": [
        _redact_process_result(p)
        for p in process_registry.list_sessions(
            task_id=task_id, session_key=caller_session_key() or None, include_retained=True,
            # An explicit node lists that node's handles only: another node's is never refreshed.
            **({"node": node} if node is not None else {}))]}


# action -> (handler(session_id, args) -> dict, redact output?). Output-bearing
# actions are redacted; stdin actions return only status.
_SESSION_ACTIONS = {
    "poll": (lambda sid, a: process_registry.poll(sid, acknowledge=a.get("acknowledge") is True), True),
    "log": (lambda sid, a: process_registry.read_log(sid, offset=a.get("offset"), limit=a.get("limit", 200)), True),
    "wait": (lambda sid, a: process_registry.wait(sid, timeout=a.get("timeout"), until_pattern=a.get("until_pattern")), True),
    "kill": (lambda sid, a: process_registry.kill_process(sid), True),
    "write": (lambda sid, a: process_registry.write_stdin(sid, str(a.get("data", ""))), False),
    "submit": (lambda sid, a: process_registry.submit_stdin(sid, str(a.get("data", ""))), False),
    "close": (lambda sid, a: process_registry.close_stdin(sid), False),
}


def _handoff_process(session_id: str, args: dict, task_id: Optional[str]) -> dict:
    from tools.terminal_tool_background import handoff_process
    return handoff_process(session_id, args, task_id)


_MAX_HANDOFFS_PER_CHILD = 3


def _handle_process(args, **kw):
    # Named-node routing and provenance live with the SSH process code; it applies the
    # ownership gate (tools.process_registry_access) before any session action.
    from tools.process_registry_ssh import handle_process
    return handle_process(args, **kw)


registry.register(
    name="process_manage",
    toolset="terminal",
    schema=PROCESS_SCHEMA,
    handler=_handle_process,
    emoji="⚙️",
    deadline_floor=process_deadline_floor,
)
