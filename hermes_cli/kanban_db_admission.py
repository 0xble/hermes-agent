"""Read-only admission reasons for ready cards.

Answers "why is this ready card not running right now?" with the dispatcher's own gates, in its
own order, without claiming, spawning or writing an event. Only the latest reason is reported,
never history: a ``respawn_guarded`` event from last week says nothing about this tick.

The reason is one of :data:`ADMISSION_REASONS`. ``eligible`` means the next tick will claim the
card. Everything else names the gate holding it.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

ADMISSION_REASONS = (
    "eligible",
    "parent_not_done",
    "host_cap",
    "board_cap",
    "spawn_budget",
    "memory_pressure",
    "writer_pressure",
    "host_load",
    "profile_cap",
    "cooldown",
    "guarded",
    "unassigned",
    "nonspawnable",
)

_COOLDOWN_GUARDS = ("infrastructure_cooldown", "rate_limit_cooldown")


def _cfg_int(kanban_cfg: dict, key: str) -> Optional[int]:
    try:
        value = int(kanban_cfg.get(key) or 0)
    except (TypeError, ValueError):
        return None
    return value if value >= 1 else None


def _cooldown_until(conn, task_id: str) -> Optional[int]:
    """When the latest run's cooldown ends (the same window ``check_respawn_guard`` applies)."""
    from hermes_cli import kanban_db as kb

    run = conn.execute(
        "SELECT ended_at FROM task_runs WHERE task_id = ? AND ended_at IS NOT NULL "
        "ORDER BY ended_at DESC, id DESC LIMIT 1", (task_id,),
    ).fetchone()
    ended = kb._to_epoch(run[0]) if run else None
    cooldown = kb._resolve_rate_limit_cooldown_seconds()
    return ended + cooldown if ended is not None and cooldown > 0 else None


def _open_parents(conn, ids: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if not ids:
        return out
    marks = ",".join("?" for _ in ids)
    for row in conn.execute(
        f"SELECT l.child_id AS child, t.id AS parent FROM task_links l "
        f"JOIN tasks t ON t.id = l.parent_id WHERE l.child_id IN ({marks}) "
        f"AND t.status NOT IN ('done', 'archived') ORDER BY l.child_id, t.id", tuple(ids),
    ):
        out.setdefault(row["child"], []).append(row["parent"])
    return out


def _entry(reason: str, detail: str, **extra: Any) -> dict:
    return {"reason": reason, "detail": detail, **extra}


def ready_admission(
    conn,
    *,
    board: Optional[str] = None,
    max_spawn: Optional[int] = None,
    max_in_progress: Optional[int] = None,
    max_in_progress_per_profile: Optional[int] = None,
    default_assignee: Optional[str] = None,
) -> dict[str, dict]:
    """``{task_id: {"reason", "detail", ...}}`` for every unclaimed ready card, in dispatch order.

    Mirrors ``_dispatch_once_locked`` for the ready lane: tick-level holds (host / board cap,
    memory and writer pressure), then per card the profile gate, per-profile cap and respawn
    guard, then the shared spawn budget. Dispatch order is kept so a card past the budget reads
    as waiting on capacity, not eligible.
    """
    from hermes_cli import kanban_db_dispatch as kbd

    result = kbd.DispatchResult()
    # Same tick-level gate the dispatcher runs. The throwaway result takes the holds.
    may_spawn, budget = kbd._tick_spawn_budget(
        conn, result, max_spawn=max_spawn, max_in_progress=max_in_progress, board=board,
    )
    rows = kbd._lane_rows(conn, "ready")
    open_parents = _open_parents(conn, [r["id"] for r in rows])

    hold: Optional[tuple[str, str]] = None
    if result.host_cap is not None:
        hold = ("host_cap", "waiting on host cap ({}/{} running)".format(*result.host_cap))
    elif result.board_cap is not None:
        hold = ("board_cap", "waiting on board cap ({}/{} running)".format(*result.board_cap))
    elif result.writer_pressure:
        hold = ("writer_pressure", "waiting on state.db writer pressure")
    elif result.load_hold is not None:
        hold = ("host_load", "waiting on host load ({:.1f} > {:.1f} on {} CPUs)".format(
            result.load_hold[0], result.load_hold[2], result.load_hold[1]))
    elif not may_spawn:
        hold = ("memory_pressure", f"waiting on {result.memory_pressure or 'host'} memory pressure")

    per_profile_cap = max_in_progress_per_profile if (
        isinstance(max_in_progress_per_profile, int) and max_in_progress_per_profile > 0) else None
    running: dict[str, int] = {}
    if per_profile_cap is not None:
        for prow in conn.execute(
            "SELECT assignee, COUNT(*) AS n FROM tasks "
            "WHERE status = 'running' AND assignee IS NOT NULL GROUP BY assignee"
        ):
            running[prow["assignee"]] = int(prow["n"])

    ready_budget = budget
    if budget is not None and budget > 0 and kbd.review_dispatch_enabled():
        review_rows = kbd._lane_rows(conn, "review")
        if kbd._any_spawnable_review(
            conn, review_rows, per_profile_cap=per_profile_cap, per_profile_running=running,
        ):
            ready_budget = max(budget - 1, 0)

    default = kbd._resolve_default_assignee(default_assignee)
    profile_exists = kbd._profile_exists_fn()
    out: dict[str, dict] = {}
    spawned = 0
    for row in rows:
        tid = row["id"]
        assignee = row["assignee"] or default
        if tid in open_parents:
            out[tid] = _entry(
                "parent_not_done", "waiting on parent not done: " + ", ".join(open_parents[tid]),
                parents=open_parents[tid])
            continue
        if not assignee:
            out[tid] = _entry("unassigned", "no assignee")
            continue
        if hold is not None:
            out[tid] = _entry(*hold)
            continue
        if profile_exists is not None and not profile_exists(assignee):
            out[tid] = _entry("nonspawnable", f"assignee {assignee!r} is not a claimable profile")
            continue
        if per_profile_cap is not None and running.get(assignee, 0) >= per_profile_cap:
            out[tid] = _entry(
                "profile_cap", f"waiting on per-profile cap for {assignee} "
                f"({running.get(assignee, 0)}/{per_profile_cap} running)")
            continue
        guard = kbd.check_respawn_guard(conn, tid, lane="ready")
        if guard is not None:
            if guard in _COOLDOWN_GUARDS:
                until = _cooldown_until(conn, tid)
                when = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(until)) if until else "?"
                out[tid] = _entry("cooldown", f"cooldown until {when} ({guard})",
                                  guard=guard, until=until)
            else:
                out[tid] = _entry("guarded", f"guarded: {guard}", guard=guard)
            continue
        if ready_budget is not None and spawned >= ready_budget:
            out[tid] = _entry("spawn_budget", "waiting on spawn slots this tick")
            continue
        spawned += 1
        if per_profile_cap is not None:
            running[assignee] = running.get(assignee, 0) + 1
        out[tid] = _entry("eligible", "eligible")
    return out


def configured_ready_admission(conn, *, board: Optional[str] = None) -> dict[str, dict]:
    """:func:`ready_admission` with the caps the dispatcher reads from config."""
    from hermes_cli import kanban_db_dispatch as kbd

    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
        kanban_cfg = cfg.get("kanban") if isinstance(cfg, dict) else None
        kanban_cfg = kanban_cfg if isinstance(kanban_cfg, dict) else {}
    except (ImportError, OSError, ValueError):
        logger.warning("kanban config unreadable, using dispatcher defaults", exc_info=True)
        kanban_cfg = {}
    return ready_admission(
        conn,
        board=board,
        max_spawn=_cfg_int(kanban_cfg, "max_spawn"),
        max_in_progress=kbd.resolve_max_in_progress(kbd.configured_max_in_progress()),
        max_in_progress_per_profile=_cfg_int(kanban_cfg, "max_in_progress_per_profile"),
        default_assignee=(kanban_cfg.get("default_assignee") or "").strip() or None,
    )


def oldest_eligible(admission: dict[str, dict], ready_since: dict[str, int]) -> Optional[str]:
    """Id of the eligible card that has waited longest (``ready_since`` is epoch seconds)."""
    ids = [tid for tid, a in admission.items() if a["reason"] == "eligible" and tid in ready_since]
    return min(ids, key=lambda t: (ready_since[t], t)) if ids else None
