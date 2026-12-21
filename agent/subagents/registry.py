"""Live-subagent registry + model-facing control plane (list/steer/stop) for delegate_task."""

from __future__ import annotations

import logging
import json
import threading
import time
from typing import Any, Dict, Iterator, List, Optional
from agent.interrupt_compat import _accepts_keyword, request_hard_interrupt
from agent.subagents.auto_resume import successors_of
from agent.subagents.live_log import show_transcript_paths
from tools import delegation_resume
from tools.registry import tool_error

logger = logging.getLogger("agent.subagents.spawn")  # log-record parity with the origin module

_spawn_pause_lock = threading.Lock()
_spawn_paused: bool = False
_active_subagents_lock = threading.Lock()
# subagent_id -> mutable record tracking the live child agent.  Stays only
# for the lifetime of the run; _run_single_child is the owner.
_active_subagents: dict[str, dict[str, Any]] = {}
# subagent_id -> {goal, delegation_id, owner_agent_session_id, resume?} retained AFTER the child finishes (bounded FIFO;
# ``resume`` is what action='continue' rebuilds a delegate_task child from, see ``_resume_spec``).
# Child-started background processes routinely outlive the child (its npm ci with notify_on_complete=true finishes
# after the summary was delivered); their completion notifications reach the parent via the shared completion_queue
# and need delegation attribution even though the live registry entry is gone.
_RECENT_SUBAGENTS_CAP = 200
_recent_subagents: dict[str, dict[str, Any]] = {}

MAX_ANCESTOR_HOPS = 8  # spawn-tree depth every ancestor walk stops at


def ancestors(agent: Any) -> Iterator[Any]:
    """*agent*'s live spawn-tree ancestors, nearest first, over the ``_delegate_parent_ref`` weakref chain stamped at
    build time; stops at a dead or missing parent or after :data:`MAX_ANCESTOR_HOPS`."""
    cur = agent
    for _ in range(MAX_ANCESTOR_HOPS):
        ref = getattr(cur, "_delegate_parent_ref", None)
        cur = ref() if callable(ref) else None
        if cur is None:
            return
        yield cur


def ancestor_session_ids(agent: Any) -> set[str]:
    """Session ids of *agent*'s live spawn-tree ancestors (see :func:`ancestors`)."""
    return {sid for a in ancestors(agent) if isinstance(sid := getattr(a, "session_id", None), str) and sid}

def get_subagent_attribution(task_id: Optional[str]) -> Optional[dict[str, Any]]:
    """``{subagent_id, goal, delegation_id}`` for a process task_id that belongs to a live or recently-finished child
    (children run their terminal sessions under ``task_id == subagent_id``), else None."""
    if not task_id or not isinstance(task_id, str):
        return None
    with _active_subagents_lock:
        record = _active_subagents.get(task_id) or _recent_subagents.get(task_id)
    if record is None:
        return None
    return {"subagent_id": task_id, "goal": record.get("goal"), "delegation_id": record.get("delegation_id")}

def set_spawn_paused(paused: bool) -> bool:
    """Globally block/unblock NEW delegate_task spawns (active children keep running). Returns the new state."""
    global _spawn_paused
    with _spawn_pause_lock:
        _spawn_paused = bool(paused)
        return _spawn_paused

def is_spawn_paused() -> bool:
    with _spawn_pause_lock:
        return _spawn_paused

def _register_subagent(record: dict[str, Any]) -> None:
    sid = record.get("subagent_id")
    if not sid:
        return
    record.setdefault("accepting_steer", True)
    with _active_subagents_lock:
        _active_subagents[sid] = record

def _unregister_subagent(subagent_id: str, *, agent: Any = None, stopping: bool = False) -> Optional[dict[str, Any]]:
    """Retain attribution and trusted owners; cleanup callers hold readiness at stopping until resources close."""
    with _active_subagents_lock:
        record = _active_subagents.get(subagent_id)
        if record is None or not (agent is None or record.get("agent") is agent):
            return
        _active_subagents.pop(subagent_id, None)
        sid = record.get("subagent_id")
        if not sid:
            return
        retained = {k: record.get(k) for k in ("goal", "delegation_id", "owner_agent_session_id")}
        owners = set()
        prev = _recent_subagents.get(sid)
        if prev is not None:
            owners.update(owner for owner in prev.get("ancestor_owner_session_ids", ()) if owner)
            if prev.get("owner_agent_session_id"):
                owners.add(prev["owner_agent_session_id"])
        owners |= ancestor_session_ids(record.get("agent"))
        retained["ancestor_owner_session_ids"] = owners
        retained["state"] = "stopping" if stopping else "resumable"
        _recent_subagents[sid] = retained
        resume = _resume_spec(record)
        if resume is not None:
            _recent_subagents[sid]["resume"] = resume
        while len(_recent_subagents) > _RECENT_SUBAGENTS_CAP:
            _recent_subagents.pop(next(iter(_recent_subagents)), None)
        return retained


def _mark_subagent_resumable(subagent_id: str, retained: Optional[dict[str, Any]]) -> None:
    """Publish readiness only for this cleanup's retained generation, never a replacement run."""
    with _active_subagents_lock:
        if retained is not None and _recent_subagents.get(subagent_id) is retained:
            retained["state"] = "resumable"

def _resume_spec(record: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Route, toolsets, goal/context (its system prompt), model and the session holding its transcript: what
    action='continue' rebuilds a finished child from. None for children delegate_task did not build (no route
    stamped by ``_build_children``) and for children without a session id."""
    child = record.get("agent")
    build = getattr(child, "_delegate_resume", None)
    session_id = getattr(child, "session_id", None)
    if not isinstance(build, dict) or "route" not in build or not isinstance(session_id, str) or not session_id:
        return None
    return {**build, "session_id": session_id, "model": build.get("model") or record.get("model")}

def _close_subagent_steering(subagent_id: str, agent: Any) -> Optional[str]:
    """Atomically close steer acceptance and drain its final durable artifact. ``steer_subagent`` holds the same
    registry lock through ``agent.steer``, so either acceptance wins and this drain sees its exact text, or closure
    wins and the caller is rejected. Exact agent identity prevents a finishing child with a recycled public id from
    closing its replacement."""
    with _active_subagents_lock:
        record = _active_subagents.get(subagent_id)
        if record is None or record.get("agent") is not agent:
            return None
        record["accepting_steer"] = False
        drain = getattr(agent, "_drain_pending_steer", None)
        if not callable(drain):
            return None
        try:
            pending = drain()
        except Exception as exc:
            logger.debug("final steer drain for %s failed: %s", subagent_id, exc)
            return None
        return pending if isinstance(pending, str) and pending.strip() else None

def interrupt_subagent(subagent_id: str) -> bool:
    """Request that one running subagent stop at its next iteration boundary
    (cooperative: the flag propagates to in-flight tools and recurses into
    grandchildren via AIAgent.interrupt()). True iff a matching subagent was found."""
    with _active_subagents_lock:
        record = _active_subagents.get(subagent_id)
    agent = record.get("agent") if record else None
    return interrupt_child(agent, subagent_id)


def interrupt_child(agent: Any, subagent_id: str, *, source: str = "TUI") -> bool:
    """Stop the authorized child object even if its public id is reassigned."""
    if agent is None:
        return False
    with _active_subagents_lock:
        record = _active_subagents.get(subagent_id)
        delegation_id = record.get("delegation_id") if record and record.get("agent") is agent else None
    try:
        try:
            agent._delegate_stop_requested = True  # a stopped run may never start
            agent._delegation_interrupt_reason = "stop_command"
        except (AttributeError, TypeError):
            pass  # a legacy immutable facade must still receive the stop request
        accepted = bool(request_hard_interrupt(
            agent, f"Interrupted via {source} ({subagent_id})", delegation_reason="stop_command"))
    except Exception:
        logger.debug("interrupt_child(%s) failed", subagent_id, exc_info=True)
        return False
    if accepted and delegation_id:
        # Persist the stop now: if the owner dies before the child reports interrupt_reason, orphan
        # recovery must not reschedule work the user explicitly stopped.
        delegation_resume.cancel_pending_retries_safely(
            "interrupt_subagent", reason="stop_command", delegation_id=str(delegation_id))
    return accepted

def _subagent_transport_matches(record, transport) -> bool:
    """Authority follows the owning session's LIVE transport slot, read at check time.

    ``owner_transport`` on the record is only the capture-time marker that a gateway session
    commissioned the child (``None`` = no RPC authority ever). The slot is authoritative because
    every reattach path (prompt.submit, queued drain, resume, activate, viewer failover) already
    mutates it; a per-record copy needed a matching registry sync at each of those sites and two
    were missed (#106663). Records whose owner is not a session dict keep the exact-object rule."""
    from tui_gateway.transport import FanoutTransport

    if record.get("owner_transport") is None:
        return False
    owner = record.get("owner_session_record")
    bound = owner.get("transport") if isinstance(owner, dict) else record.get("owner_transport")
    return bound is transport or (isinstance(bound, FanoutTransport) and bound.contains(transport))


def steer_subagent(
    subagent_id: str, text: str, *, owner_session_id: Optional[str] = None, owner_transport: Any = None,
    owner_session_record: Any = None,
) -> bool:
    """Queue steering text into a running subagent without stopping it.

    AIAgent.steer() queues the text; the child receives it as a user message after its current tool calls, which are
    never cut. True iff the text was QUEUED while the child still accepted work; False for unknown/closed id,
    ownership mismatch, no live agent, or empty text. ``owner_session_id=None`` keeps the in-process helper contract;
    gateway callers must pass exact authority. Acceptance and completion are linearized by the registry lock: if
    acceptance wins but no delivery boundary remains, the text lands in the entry as ``missed_steer``.
    """
    if not text or not text.strip():
        return False
    with _active_subagents_lock:
        record = _active_subagents.get(subagent_id)
        if not record or not record.get("accepting_steer", False):
            return False
        if owner_session_id is not None and (
            record.get("owner_session_id") != owner_session_id
            or owner_transport is None
            or not _subagent_transport_matches(record, owner_transport)
            or owner_session_record is None
            or record.get("owner_session_record") is not owner_session_record
        ):
            return False
        agent = record.get("agent")
        if agent is None:
            return False
        try:
            steer = agent.steer
            if _accepts_keyword(steer, "human"):
                return bool(steer(text, human=False))
            return bool(steer(text))
        except Exception as exc:
            logger.debug("steer_subagent(%s) failed: %s", subagent_id, exc)
            return False

def _capture_gateway_steer_authority(owner_session_id: Optional[str]) -> tuple[Any, Any]:
    """Exact request transport + live session generation, if any — an in-process
    bridge, not a serializable capability. Non-gateway hosts get ``(None, None)``."""
    if not owner_session_id:
        return None, None
    try:
        from tui_gateway.server import _current_session_steer_authority
        return _current_session_steer_authority(owner_session_id)
    except Exception:
        return None, None

# Registry record fields never exposed to the TUI/RPC snapshot.
_PRIVATE_RECORD_KEYS = frozenset({
    "agent", "owner_session_id", "owner_transport", "owner_session_record", "accepting_steer",
    "goal_preview", "owner_profile_home",
})

def list_active_subagents() -> list[dict[str, Any]]:
    """Copy of the running subagent tree ({subagent_id, parent_id, depth, goal, model,
    started_at, tool_count, status, ...}); safe from any thread."""
    with _active_subagents_lock:
        return [{k: v for k, v in r.items() if k not in _PRIVATE_RECORD_KEYS} for r in _active_subagents.values()]

def _is_descendant_of(child_agent: Any, parent_agent: Any) -> bool:
    """True when *child_agent* sits below *parent_agent* in the spawn tree (:func:`ancestors`). Identity only — a
    parent may steer/stop its own children and grandchildren, never a sibling tree owned by another conversation."""
    return parent_agent is not None and any(a is parent_agent for a in ancestors(child_agent))

# Model-facing control actions accepted by delegate_task(action=...).
# "spawn" (or omitted) keeps the historical spawn semantics.
_CONTROL_ACTIONS = frozenset({"list", "steer", "stop", "resume"})

def _resolve_session_lineage(session_id: Optional[str], parent_agent: Any) -> str:
    """Tip of a session id's compression lineage via the parent's storage handle (best-effort; input unchanged when
    unavailable) so a delegation dispatched before a compression rotation still matches the rotated parent."""
    sid = str(session_id or "")
    persistence = getattr(parent_agent, "persistence", None)
    if not sid or persistence is None:
        return sid
    try:
        resolved = persistence.lineage.resolve_resume_target(sid)
        return str(resolved) if resolved else sid
    except Exception:
        return sid

def _owns_subagent_record(record: dict[str, Any], parent_agent: Any) -> bool:
    """True when *parent_agent*'s conversation owns this live-child record.

    Tier 1: identity — the ``_delegate_parent_ref`` weakref chain reaches
    *parent_agent* (fast path while the parent AIAgent survives the run). Tier 2:
    durable lineage — the record's immediate or retained ancestor owner matches the caller's
    ``session_id`` after resolving compression-rotation lineage on both sides.
    Tier 2 exists because the identity chain is BRITTLE across parent rebuilds:
    the CLI sets ``self.agent = None`` mid-session (route change, credential
    refresh, /model, MoA one-shots) and builds a NEW AIAgent while the child keeps
    a weakref to the old one. Delivery routes by durable session id; control must
    use the same spine or running children go invisible/unsteerable.
    """
    if _is_descendant_of(record.get("agent"), parent_agent):
        return True
    owners = set(record.get("ancestor_owner_session_ids") or ())
    owners.add(str(record.get("owner_agent_session_id") or ""))
    owners.discard("")
    parent_sid = str(getattr(parent_agent, "session_id", "") or "")
    if not owners or not parent_sid:
        return False
    if parent_sid in owners:
        return True
    # Compression rotation on either side: compare lineage tips.
    tips = {parent_sid, _resolve_session_lineage(parent_sid, parent_agent)}
    return any(_resolve_session_lineage(owner_sid, parent_agent) in tips for owner_sid in owners)

def _now() -> float:
    """Wall clock for list observations; a module seam so tests never patch the time module."""
    return time.time()


def _list_payload(parent_agent: Any) -> dict[str, Any]:
    with _active_subagents_lock:
        records = list(_active_subagents.values())
    show_paths = show_transcript_paths()
    entries = []
    for r in records:
        if not _owns_subagent_record(r, parent_agent):
            continue
        started = r.get("started_at")
        entries.append({
            "subagent_id": r.get("subagent_id"),
            "parent_id": r.get("parent_id"),
            "goal": r.get("goal"),
            "model": r.get("model"),
            "status": r.get("status"), "tool_count": r.get("tool_count", 0),
            "running_seconds": round(_now() - started, 1) if isinstance(started, (int, float)) else None,
            "accepting_steer": bool(r.get("accepting_steer", False)),
            "live_transcript": getattr(r.get("agent"), "_live_transcript_path", None) if show_paths else None,
        })
    # A queued background unit has no child-agent record yet, but it is still
    # controllable by its delegation handle and must remain visible to its owner.
    try:
        from agent.subagents.background import list_async_delegations
        parent_sid = str(getattr(parent_agent, "session_id", "") or "")
        for r in list_async_delegations():
            if r.get("status") != "queued":
                continue
            if not _owns_durable_delegation(r, parent_agent):
                continue
            entries.append({
                "subagent_id": r.get("delegation_id"),
                "delegation_id": r.get("delegation_id"),
                "parent_id": parent_sid,
                "goal": r.get("goal"),
                "model": r.get("model"),
                "status": "queued",
                "running_seconds": round(_now() - (r.get("queued_at") or r.get("dispatched_at") or _now()), 1),
                "accepting_steer": False,
                "live_transcript": None,
                "queue_reason": r.get("queue_reason", "async pool capacity"),
            })
    except Exception:
        logger.debug("Could not list queued async delegations", exc_info=True)
    # Retry-pending units are not live but are still Hermes's job: show them so the parent does not
    # dispatch a duplicate (the notice will arrive when the retry is due).
    try:
        from tools.delegation_resume import list_retry_pending
        for r in list_retry_pending():
            if not _owns_durable_delegation(r, parent_agent):
                continue
            entries.append({
                "subagent_id": r["delegation_id"], "delegation_id": r["delegation_id"],
                "goal": (r.get("task") or {}).get("goal"), "status": f"retry_{r['retry_state']}",
                "retry_reason": r["retry_reason"], "retry_due_at": r["retry_due_at"],
                "retry_attempt": r["retry_attempt"] + 1, "accepting_steer": False,
            })
    except Exception:
        logger.debug("Could not list retry-pending delegations", exc_info=True)
    from agent.subagents.auto_resume import waiting_entries
    live = {e["subagent_id"] for e in entries}
    entries += [w for w in waiting_entries(parent_agent) if w["subagent_id"] not in live]
    payload: dict[str, Any] = {"action": "list", "count": len(entries), "subagents": entries}
    if not entries:
        payload["note"] = (
            "No live subagents right now. Children that already finished "
            "have delivered (or will deliver) their results as normal "
            "completion messages — there is nothing to steer or stop."
        )
    return payload

def _owns_durable_delegation(record: dict[str, Any], parent_agent: Any) -> bool:
    """True when *parent_agent*'s conversation owns a DURABLE delegation row.

    Same durable spine as :func:`_owns_subagent_record` tier 2 (the live weakref
    chain is gone by definition — the child is dead), comparing the row's
    ``parent_session_id`` / ``origin_session_id`` against the caller's session id
    after resolving compression-rotation lineage on both sides. Fails closed when
    either side has no durable id, so a session that cannot prove ownership can
    never claim another conversation's interrupted work.
    """
    parent_sid = str(getattr(parent_agent, "session_id", "") or "")
    if not parent_sid:
        return False
    parent_tip = _resolve_session_lineage(parent_sid, parent_agent)
    for key in ("parent_session_id", "origin_session_id"):
        owner_sid = str(record.get(key) or "")
        if not owner_sid:
            continue
        if owner_sid == parent_sid:
            return True
        if _resolve_session_lineage(owner_sid, parent_agent) in {parent_sid, parent_tip}:
            return True
    return False


# Refusal token -> prose shown to the model. Every refusal is truthful about WHY
# the interrupted work is not safe to resume automatically.
_RESUME_REFUSALS = {
    "no_such_delegation": (
        "No durable record remains for delegation '{sid}', and no live subagent was resumed from it. Run "
        "delegate_task(action='list') to see what is running or waiting to resume, and check the transcript paths in "
        "the completion message, before dispatching replacement work: the work may be running under a newer id."
    ),
    "not_interrupted": (
        "Delegation '{sid}' is not an interrupted single-task delegation awaiting recovery (it is "
        "still running, already reported a terminal result, or has no recorded goal). Nothing to resume."
    ),
    "batch_delegation": (
        "Delegation '{sid}' is a multi-task batch. Batch recovery is out of scope: re-delegate the "
        "specific tasks you can show are unfinished, after checking their results."
    ),
    "partial_results_recorded": (
        "Delegation '{sid}' recorded partial per-child results. Those need reconciliation, not a "
        "blind re-run — read the recorded results and delegate only the proven gap."
    ),
    "stateless_origin": (
        "Delegation '{sid}' was dispatched from a stateless origin (cron or a one-shot run) with no "
        "conversation to own a recovery. Re-run it from a session that can receive the result."
    ),
    "automatic_resume_pending": (
        "Delegation '{sid}' stopped with a promised automatic resume, so Hermes owns its recovery: it continues the "
        "child under a new id, or reports one failure for it that you can act on. Do not re-dispatch it from this id; "
        "use delegate_task(action='list') to watch it."
    ),
    "already_claimed": (
        "Delegation '{sid}' has already been claimed for recovery once. Recovery is one-shot per "
        "delegation by design; if the work is still unfinished, spawn a fresh task describing the "
        "verified current state yourself."
    ),
}


def _handle_resume_action(subagent_id: Optional[str], parent_agent: Any) -> str:
    """action='resume': hand back a ONE-SHOT recovery brief for an interrupted delegation.

    This never re-spawns anything. It durably claims the row (at most one claim per
    delegation, ever) and returns the exact ``context`` the parent must pass to a
    normal ``delegate_task`` spawn — so the replacement child goes through every
    existing spawn gate and shows up in the parent's own transcript.
    """
    from tools.delegation_resume import (
        build_recovery_instruction, claim_batch_resume, claim_resume, inspect_resumable, recovery_tasks,
    )

    sid = (subagent_id or "").strip()
    if not sid:
        return tool_error(
            "action='resume' requires subagent_id set to the delegation_id of the interrupted "
            "background delegation (it appears in its completion message)."
        )
    successors = successors_of(parent_agent, sid)
    from tools.delegation_resume import RETRY_PENDING_STATES, claim_retry_dispatch, retry_status
    retry = retry_status(sid)
    if retry is not None and retry["retry_state"] in RETRY_PENDING_STATES + ("dispatched", "reported"):
        # Owned by the durable retry engine (every row dispatched since it landed).
        if not _owns_durable_delegation(retry, parent_agent):
            return tool_error(
                f"Delegation '{sid}' does not belong to this conversation. Only the session that "
                "dispatched a delegation can recover it.")
        record, reason = claim_retry_dispatch(sid)
        if reason is not None or record is None:
            state = (record or retry)["retry_state"]
            detail = {"dispatched": f"already re-dispatched as {(record or retry)['retry_replacement']}",
                      "dispatching": "another resume claim is in flight"}.get(state, f"retry state is '{state}'")
            return tool_error(f"Delegation '{sid}' is not awaiting a retry: {detail}. Do not spawn a duplicate.",
                              **({"resumed_children": _resumed_children(successors)} if successors else {}))
        payload = {
            "action": "resume", "delegation_id": sid, "status": "retry_claimed",
            "attempt": record["retry_attempt"] + 1, "reason": record["retry_reason"],
            "goal": (record.get("task") or {}).get("goal"),
            **({"tasks": tasks} if (tasks := recovery_tasks(record)) else {}),
            "recovery_context": build_recovery_instruction(record),
            "note": ("Nothing has been spawned yet. If 'tasks' is present, call delegate_task(tasks=<returned tasks list>) unchanged, so each task keeps its original option, model and reasoning_effort; "
                     "otherwise call delegate_task with this goal and pass 'recovery_context' verbatim as context. "
                     "That spawn is linked to this retry lineage automatically. If you do not spawn it, Hermes reports "
                     "the task as stopped."),
        }
        _add_resumed_children(payload, successors)
        return json.dumps(payload, ensure_ascii=False)
    record, reason = inspect_resumable(sid)
    if record is not None and not _owns_durable_delegation(record, parent_agent):
        # Ownership is checked BEFORE the claim so a foreign caller cannot burn
        # the one recovery claim belonging to another conversation.
        if successors:
            return json.dumps(_successor_resume_payload(sid, successors), ensure_ascii=False)
        return tool_error(
            f"Delegation '{sid}' does not belong to this conversation. Only the session that "
            "dispatched a delegation can recover it."
        )
    if reason == "batch_delegation":
        record, reason = claim_batch_resume(sid)
    elif reason is None:
        record, reason = claim_resume(sid)
    if reason is not None or record is None:
        if successors:
            return json.dumps(_successor_resume_payload(sid, successors), ensure_ascii=False)
        return tool_error(_RESUME_REFUSALS.get(reason or "", _RESUME_REFUSALS["not_interrupted"]).format(sid=sid))
    payload = {
        "action": "resume",
        "delegation_id": sid,
        "status": "recovery_claimed",
        "goal": (record.get("task") or {}).get("goal"),
        **({"tasks": tasks} if (tasks := recovery_tasks(record)) else {}),
        "recovery_context": build_recovery_instruction(record),
        "note": (
            "This claim is one-shot and already spent — no second recovery brief will be issued for "
            "this delegation. Nothing has been spawned. If 'tasks' is present, call "
            "delegate_task(tasks=<returned tasks list>), preserving each child's context and routing (option, model, reasoning_effort) verbatim. "
            "Otherwise call delegate_task with the original goal and pass 'recovery_context' verbatim "
            "as the task's context. The replacement subagent must verify current workspace and external state before doing any "
            "new work: the interrupted run may have completed side effects it never reported."
        ),
    }
    _add_resumed_children(payload, successors)
    return json.dumps(payload, ensure_ascii=False)


def _resumed_children(successors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"subagent_id": live["subagent_id"], "status": f"resumed_{live['status']}",
             "resumed_as": live["delegation_id"], "note": live["note"]} for live in successors]


def _add_resumed_children(payload: dict[str, Any], successors: list[dict[str, Any]]) -> None:
    if successors:
        payload["resumed_children"] = _resumed_children(successors)


def _successor_resume_payload(delegation_id: str, successors: list[dict[str, Any]]) -> dict[str, Any]:
    children = _resumed_children(successors)
    if len(children) == 1:
        child = children[0]
        return {"action": "resume", "delegation_id": delegation_id, "subagent_id": child["subagent_id"],
                "status": child["status"], "resumed_as": child["resumed_as"], "note": child["note"]}
    return {"action": "resume", "delegation_id": delegation_id, "status": "resumed_multiple",
            "resumed_children": children,
            "note": f"This shared delegation id now refers to {len(children)} resumed children; each is listed."}


def _handle_control_action(action: str, subagent_id: Optional[str], message: Optional[str], parent_agent: Any) -> str:
    """In-turn list/steer/stop/resume, scoped to the conversation's spawn tree."""
    if action == "list":
        from agent.subagents.progress import _list_observation
        return json.dumps(_list_observation(parent_agent, _list_payload(parent_agent)), ensure_ascii=False)
    if action == "resume":
        return _handle_resume_action(subagent_id, parent_agent)

    # steer / stop need a resolvable, owned target.
    sid = (subagent_id or "").strip()
    if not sid:
        return tool_error(f"action='{action}' requires subagent_id (from the spawn dispatch response or action='list').")
    with _active_subagents_lock:
        record = _active_subagents.get(sid)
    if record is None and action == "stop":
        try:
            from agent.subagents.background import interrupt_delegation, list_async_delegations
            from tools.delegation_resume import retry_status
            candidates = list_async_delegations()
            if durable := retry_status(sid):
                candidates.append(durable)
            owned = next((r for r in candidates
                          if r.get("delegation_id") == sid
                          and _owns_durable_delegation(r, parent_agent)), None)
            if owned is not None and interrupt_delegation(sid, reason="stop_command"):
                return json.dumps({"action": "stop", "subagent_id": sid, "status": "interrupt_requested",
                                   "note": "Stop requested; pending automatic recovery is cancelled."}, ensure_ascii=False)
        except Exception:
            logger.debug("Could not stop queued async delegation %s", sid, exc_info=True)

    if record is None and action == "stop":
        from agent.subagents.auto_resume import dismiss
        dismissed = dismiss(parent_agent, sid)
        if dismissed == "dismissed":  # not running, waiting to resume: it never resumes, its pin is released
            return json.dumps({"action": "stop", "subagent_id": sid, "status": "dismissed",
                               "note": "It will not resume automatically; its worktree is no longer kept."})
        if dismissed == "recorded":  # this conversation's own continue holds it and has not started it yet
            return json.dumps({"action": "stop", "subagent_id": sid, "status": "stop_recorded",
                               "note": "Your continue of it had not started: it will not run and "
                                       "never resumes automatically. That continue reports that it did not run."})
        with _active_subagents_lock:  # it attached while its row was read: stop the running child itself
            record = _active_subagents.get(sid)
        if record is None and dismissed == "unavailable":
            return tool_error("Could not confirm Stop in the session store. The child may still run.")
    if record is None or not _owns_subagent_record(record, parent_agent):
        return tool_error(
            f"No live subagent '{sid}' in this conversation's spawn tree. It "
            "may have already finished (its result arrives as a normal "
            "completion message). Use action='list' to see live children."
        )
    if action == "steer" and not (message or "").strip():
        return tool_error("action='steer' requires a non-empty 'message' describing the course correction.")
    outcome = _CONTROL_OUTCOMES.get(action)
    if outcome is None:
        return tool_error(f"Unknown action '{action}'. Use spawn, list, steer, stop, or continue.")
    status, note, failure = outcome
    ok = interrupt_child(record.get("agent"), sid) if action == "stop" else steer_subagent(sid, message.strip())
    if ok:
        return json.dumps({"action": action, "subagent_id": sid, "status": status, "note": note}, ensure_ascii=False)
    return tool_error(failure.format(sid=sid))

# action -> (success status, success note, failure error template)
_CONTROL_OUTCOMES = {
    "stop": (
        "interrupt_requested",
        "The subagent stops at its next iteration boundary (in-flight tool calls are asked to cancel). Its "
        "partial result still re-enters the conversation as a completion message — do not wait or poll.",
        "Could not interrupt '{sid}' — it likely finished in the last "
        "moment. Its result arrives as a normal completion message.",
    ),
    "steer": (
        "queued",
        "Steering text queued. The subagent sees it as a user message after its current tool calls, which are "
        "never cut. If the child finishes before a delivery boundary remains, the text is reported back as "
        "missed_steer in its completion entry.", "Subagent '{sid}' is no longer accepting steering (finishing or "
        "already finished). Its result arrives as a normal completion "
        "message; once it has, action='continue' with this subagent_id gives it a follow-up.",
    ),
}
