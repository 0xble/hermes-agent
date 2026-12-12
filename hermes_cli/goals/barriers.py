"""Liveness and completion evidence for goal waits on processes and delegations."""

from __future__ import annotations

import json
import time
from typing import Any, Optional


def _pid_alive(pid: int) -> bool:
    """Liveness via ``gateway.status._pid_exists`` (psutil + ctypes/POSIX fallback). Never uses
    ``os.kill(pid, 0)``: on Windows that routes to CTRL_C_EVENT and hard-kills the target's console
    group (bpo-14484)."""
    if not pid or pid <= 0:
        return False
    try:
        from gateway.status import _pid_exists

        return bool(_pid_exists(int(pid)))
    except Exception:
        pass
    try:
        import psutil  # type: ignore

        return bool(psutil.pid_exists(int(pid)))
    except Exception:
        return False


def _async_delegation_completion_pending(session_id: str) -> bool:
    """True when a terminal async delegation still has an undelivered completion event."""
    try:
        from agent.subagents.background import get_durable_delegation

        row = get_durable_delegation(str(session_id))
        return bool(row and row.get("delivery_state") == "pending")
    except Exception:
        return False


def _session_waiting(session_id: str) -> bool:
    """True while the process_registry session is running and its trigger hasn't fired. Fail-safe:
    any import/registry error yields False so a stale barrier can never wedge the loop."""
    if not session_id:
        return False
    try:
        from agent.subagents.background import _LIVE_STATES, _records, _records_lock

        with _records_lock:
            delegation = _records.get(str(session_id))
        if delegation is not None and delegation.get("status") in _LIVE_STATES:
            return True
        if _async_delegation_completion_pending(str(session_id)):
            return True
    except Exception:
        pass
    try:
        from terminal_backends.process_registry import process_registry

        return bool(process_registry.is_session_waiting(session_id))
    except Exception:
        return False


def _process_outcome(session_id: str) -> Optional[dict[str, Any]]:
    """Terminal facts for a process_registry session: the live registry first, then the durable
    receipt under ``logs/process-results``. None when neither knows it (outcome unknown)."""
    try:
        from agent.subagents.background import _LIVE_STATES, _records, _records_lock

        with _records_lock:
            delegation = _records.get(str(session_id))
        if delegation is not None:
            if (delegation.get("status") in _LIVE_STATES
                    or _async_delegation_completion_pending(str(session_id))):
                return {"running": True, "delegation": True}
            return {"delegation": True, "state": delegation.get("status")}
    except Exception:
        pass
    try:
        from terminal_backends.process_registry import process_registry

        session = process_registry.get(session_id)
        if session is not None and session.id == session_id:
            if not session.exited:
                return {"running": True}
            return {"exit_code": session.exit_code, "completion_reason": session.completion_reason,
                    "termination_source": session.termination_source}
    except Exception:
        pass
    try:
        from hermes_constants import get_hermes_home

        path = get_hermes_home() / "logs" / "process-results" / f"{session_id}.json"
        record = json.loads(path.read_text(encoding="utf-8-sig"))
        if record.get("completion_reason") == "cut_pending":
            return None
        return {k: record.get(k) for k in ("exit_code", "completion_reason", "termination_source")}
    except Exception:
        return None


# An idle surface defers this long after a tracked notify_on_complete process exits, so its own
# completion turn (which re-judges the goal with the output in hand) wins instead of racing it.
_COMPLETION_NOTICE_GRACE_S = 120.0


def _completion_notice_pending(session_id: str) -> bool:
    """True while THIS process still holds a recently exited notify_on_complete session whose
    completion turn has not had time to run. A process killed by a previous gateway is absent from
    the live registry, so it never defers."""
    try:
        from terminal_backends.process_registry import process_registry

        with process_registry._lock:
            session = process_registry._finished.get(session_id)
        return bool(session is not None and session.notify_on_complete
                    and not process_registry.is_completion_consumed(session_id)
                    and time.time() - (session.exited_at or 0.0) < _COMPLETION_NOTICE_GRACE_S)
    except Exception:
        return False
