"""The ``scheduled`` park and its deadline timer: ``schedule_task`` resolves the
wake deadline at park time; the dispatcher tick (``recompute_ready``) wakes due
parks.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking).
"""

from __future__ import annotations

import contextlib
import datetime
import json
import logging
import math
import re
import sqlite3
import time
from typing import Any, Optional, Sequence

from hermes_time import get_timezone

logger = logging.getLogger(__name__)

# The marker grammar ``kanban_schedule`` documents. Explicit rather than
# permissive: a near-miss spelling must never turn a timed park into one nobody
# wakes, and a stated time must never be cut down to its date (that would wake
# the card hours early).
_MARKER_TOKEN_RE = re.compile(r"SCHEDULED_UNTIL")
_MARKER_SEP_RE = re.compile(r"\s*[=:]\s*")
_MARKER_INSTANT_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}"                                # date
    r"(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:[.,]\d{1,6})?"     # optional time
    r"(?:Z|z|[+-]\d{2}:?\d{2})?)?"                      # optional offset
)
# What may follow the instant without changing it (``... - <why>``, quotes).
_MARKER_UNREAD_RE = re.compile(r"[.,:]?\d|:|[Tt]\d")
_MARKER_TAIL_PUNCT = ",;)]}>.\"'`"
_MARKER_LEAD_PUNCT = "`'\"([<{"


# Rate-limit park (``park_rate_limited``): backoff when no shared cooldown record names a
# route of the card's chain. The base is the respawn guard's cooldown window
# (``HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS``, default 300 s); it doubles per consecutive
# rate-limited exit on the card and is capped here. ``0`` disables the park (legacy immediate
# requeue, the test seam the e2e rate-limit flow relies on).
RATE_LIMIT_BACKOFF_CAP_SECONDS = 3600
# Closed runs walked for the streak; the cap is reached long before this many doublings.
_RATE_LIMIT_STREAK_SCAN_LIMIT = 64


def parse_until_iso(text: str) -> Optional[int]:
    """ISO8601 instant -> epoch seconds. A naive stamp is read in the configured
    Hermes timezone (the zone workers see times in and cron schedules by), or
    server-local when none is set. ``None`` on any parse failure (callers
    decide whether that is an error)."""
    try:
        stamp = datetime.datetime.fromisoformat(text)
        if stamp.tzinfo is None and (zone := get_timezone()) is not None:
            stamp = stamp.replace(tzinfo=zone)
        return int(stamp.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def _marker_token(value: str) -> str:
    return re.split(r"[\s,;]", value.strip(), maxsplit=1)[0].strip("`'\"()[]<>")


def parse_scheduled_marker(text: Optional[str]) -> tuple[Optional[str], Optional[int]]:
    """``(raw, epoch)`` from a ``SCHEDULED_UNTIL=<ISO8601>`` marker in ``text``.

    ``(None, None)``: no marker. ``(raw, None)``: a marker that cannot be read
    with confidence (bad separator, unparseable instant, or a time that was
    stated but not read, e.g. ``2026-10-20 9:20``). Trailing prose is ignored;
    a date-only value means local midnight.
    """
    text = text or ""
    token = _MARKER_TOKEN_RE.search(text)
    if token is None:
        return None, None
    rest = text[token.end():]
    sep = _MARKER_SEP_RE.match(rest)
    if sep is None:
        return _marker_token(rest), None
    value = rest[sep.end():].lstrip(_MARKER_LEAD_PUNCT)
    instant = _MARKER_INSTANT_RE.match(value)
    if instant is None:
        return _marker_token(value), None
    tail = value[instant.end():]
    if tail and not tail[0].isspace() and tail[0] not in _MARKER_TAIL_PUNCT:
        return _marker_token(value), None
    after = tail.lstrip()
    # More instant after the match (``9:20`` after a date, ``T14:20``, a 7th
    # fraction digit) means it was not read in full; prose after it is fine.
    if _MARKER_UNREAD_RE.match(after):
        return _marker_token(value), None
    raw = instant.group(0)
    stamp = raw.replace(",", ".")
    return raw, parse_until_iso(stamp[:-1] + "+00:00" if stamp[-1] in "Zz" else stamp)


def resolve_deadline(reason: Optional[str], until: Optional[str]) -> Optional[int]:
    """Park deadline: explicit ``until`` beats a ``SCHEDULED_UNTIL=<ISO8601>``
    marker in ``reason``. A non-blank ``until`` or a marker that does not parse
    raises ``ValueError`` before any write, so a park the caller meant to be
    timed never silently becomes one only ``unblock`` can end."""
    until = (until or "").strip()
    if until:
        deadline = parse_until_iso(until)
        if deadline is None:
            raise ValueError(
                f"unparseable until {until!r}: expected ISO8601, e.g. 2026-10-14T09:30:00+03:00")
        return deadline
    raw, deadline = parse_scheduled_marker(reason)
    if raw is not None and deadline is None:
        raise ValueError(
            f"unreadable SCHEDULED_UNTIL marker {raw!r}: expected "
            "SCHEDULED_UNTIL=<ISO8601>, e.g. SCHEDULED_UNTIL=2026-10-14T09:30:00+03:00")
    return deadline


def backfill_scheduled_deadlines(conn: sqlite3.Connection) -> None:
    """Arm the timer of parks made before ``scheduled_until`` existed, from the
    marker in the reason of the event that parked them (the contract the
    ``kanban_schedule`` tool has always told workers to write). Run once, when
    the column is first added; unreadable markers stay event-parks."""
    rows = conn.execute(
        # rowid, not id: a drifted legacy board still has TEXT event ids here
        # (rebuilt later in the migration), where MAX(id) ranks e-9 over e-10.
        "SELECT t.id, e.payload FROM tasks t JOIN task_events e ON e.rowid = ("
        "  SELECT MAX(rowid) FROM task_events WHERE task_id = t.id AND kind = 'scheduled')"
        " WHERE t.status = 'scheduled' AND t.scheduled_until IS NULL"
    ).fetchall()
    for task_id, payload in rows:
        try:
            reason = (json.loads(payload or "{}") or {}).get("reason")
        except (ValueError, AttributeError):
            continue
        _raw, deadline = parse_scheduled_marker(reason if isinstance(reason, str) else None)
        if deadline is not None:
            conn.execute("UPDATE tasks SET scheduled_until = ? WHERE id = ?", (deadline, task_id))


# Parentless ``dependency`` wait (``block_task``): a worker waiting on its own PR, CI, review
# or merge queue has no parent card to gate on, so the block parks ``scheduled`` with a
# doubling wake instead of becoming a human ``needs_input``. The first wait is 30 min, doubling
# to a 2 h cap. A chain is one run of re-blocks with gaps under ``PARENTLESS_WAIT_CHAIN_GAP_SECONDS``;
# after 24 h of continuous waiting the card goes to triage.
PARENTLESS_WAIT_BASE_SECONDS = 30 * 60
PARENTLESS_WAIT_CAP_SECONDS = 2 * 60 * 60
PARENTLESS_WAIT_LIMIT_SECONDS = 24 * 60 * 60
PARENTLESS_WAIT_CHAIN_GAP_SECONDS = 4 * 60 * 60
PARENTLESS_WAIT_MARK = "no_open_parent"


def plan_parentless_wait(conn: sqlite3.Connection, task_id: str, now: int) -> dict:
    """The next parentless-dependency wait for *task_id*: ``{"escalate": bool,
    "deadline", "streak", "started_at"}``. The chain state is the newest ``scheduled`` event
    stamped ``wait == no_open_parent``; it continues only while the card re-blocked within
    ``PARENTLESS_WAIT_CHAIN_GAP_SECONDS`` of that wait's wake, so real work in between resets it."""
    prev = _park_payload(conn, task_id)
    streak, started_at = 1, now
    if prev.get("wait") == PARENTLESS_WAIT_MARK:
        woke = int(prev.get("scheduled_until") or 0)
        if now - woke <= PARENTLESS_WAIT_CHAIN_GAP_SECONDS:
            streak = int(prev.get("wait_streak") or 0) + 1
            started_at = int(prev.get("wait_started_at") or now)
    wait = min(PARENTLESS_WAIT_BASE_SECONDS * 2 ** (streak - 1), PARENTLESS_WAIT_CAP_SECONDS)
    return {
        "escalate": now - started_at >= PARENTLESS_WAIT_LIMIT_SECONDS,
        "deadline": now + wait, "streak": streak, "started_at": started_at,
    }


def _park_payload(conn: sqlite3.Connection, task_id: str) -> dict:
    """The newest ``scheduled`` event's payload (``{}`` when none). ``park_rate_limited`` stamps
    ``reason`` and ``retry_status`` here; a manual ``schedule_task`` park never leaves ``review``
    and carries neither, so it keeps waking to ``ready`` and forgiving failures."""
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'scheduled' "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    from hermes_cli import kanban_db as _kb
    return _kb._json_dict(_kb._row_get(row, "payload")) if row else {}


def park_resume_lane(conn: sqlite3.Connection, task_id: str) -> str:
    """The lane a ``scheduled`` card resumes in: ``review`` for a rate-limited reviewer."""
    return "review" if _park_payload(conn, task_id).get("retry_status") == "review" else "ready"


def wake_due_scheduled(conn: sqlite3.Connection, now: int) -> int:
    """Re-gate every ``scheduled`` park whose deadline has passed; returns the
    count. Runs inside the caller's write txn (``recompute_ready``)."""
    from hermes_cli import kanban_db as _kb

    rows = conn.execute(
        "SELECT id, scheduled_until FROM tasks WHERE status = 'scheduled' "
        "AND scheduled_until <= ?", (now,),
    ).fetchall()
    for row in rows:
        task_id = row["id"]
        _kb._reclaim_dangling_run(
            conn, task_id, statuses=("scheduled",), now=now,
            note="invariant recovery on scheduled wake",
        )
        landing = _kb._landing_status_after_parents(conn, task_id)
        payload = _park_payload(conn, task_id)
        if landing == "ready" and payload.get("retry_status") == "review":
            # A rate-limited reviewer wakes back into its own lane, never the implementation's.
            landing = "review"
        # A quota-wall or launch-check park never counted a failure, so its wake must not
        # forgive earlier ones.
        reset = "" if payload.get("reason") in ("rate_limited", "launch_check") else (
            ", consecutive_failures = 0, last_failure_error = NULL")
        conn.execute(
            "UPDATE tasks SET status = ?, scheduled_until = NULL, current_run_id = NULL"
            + reset + " WHERE id = ?", (landing, task_id),
        )
        _kb._append_event(conn, task_id, "unblocked", {
            "reason": "scheduled deadline elapsed", "status": landing,
            "deadline": row["scheduled_until"],
        })
    return len(rows)


def schedule_task(
    conn: sqlite3.Connection, task_id: str, *, reason: Optional[str] = None,
    expected_run_id: Optional[int] = None, until: Optional[str] = None,
    result: Optional[str] = None,
) -> bool:
    """Park in ``scheduled`` (waiting on time, not a human; not dispatchable).

    ``result`` is a verified, user-facing result that is usable while the park
    waits (e.g. installed and verified, review still pending). It rides the
    ``scheduled`` event so the notifier wakes the owning topic once. A result
    identical to the last one reported on this card is dropped, so idle
    re-parks while review or CI retries never repeat it. ``reason`` stays
    worker-to-worker continuation context and is never delivered.

    The deadline comes from ``until`` (ISO8601; beats the reason marker) or a
    ``SCHEDULED_UNTIL=<ISO8601>`` marker in ``reason``; with one, the dispatcher
    tick (``recompute_ready``) wakes the park once it passes. Without one,
    ``unblock_task`` is the only exit. Raises ``ValueError`` for a non-blank
    ``until`` or a ``SCHEDULED_UNTIL`` marker that does not parse, before any
    write, so the caller learns its park would have had no timer."""
    from hermes_cli import kanban_db as _kb

    deadline = resolve_deadline(reason, until)
    with _kb.write_txn(conn):
        params: list[Any] = [deadline, task_id]
        sql = """
            UPDATE tasks
               SET status       = 'scheduled',
                   claim_lock   = NULL,
                   claim_expires= NULL,
                   worker_pid   = NULL,
                   scheduled_until = ?
             WHERE id = ?
               AND status IN ('todo', 'ready', 'running', 'blocked')
        """
        if expected_run_id is not None:
            sql += " AND current_run_id = ?"
            params.append(int(expected_run_id))
        if conn.execute(sql, params).rowcount != 1:
            return False
        run_id = _kb._end_or_synthesize_run(
            conn, task_id, outcome="scheduled", status="scheduled", summary=reason, synthesize=bool(reason),
        )
        extra: dict[str, Any] = {"scheduled_until": deadline} if deadline is not None else {}
        result = (result or "").strip() or None
        if result is not None and _normalized(result) != _normalized(last_reported_result(conn, task_id)):
            extra["result"] = result
        _kb._append_event(conn, task_id, "scheduled", {"reason": reason, **extra}, run_id=run_id)
        return True


def _normalized(text: Optional[str]) -> str:
    return " ".join((text or "").split())


def last_reported_result(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """The newest verified result a park reported on *task_id* (``None`` when none)."""
    row = conn.execute(
        "SELECT json_extract(payload, '$.result') AS result FROM task_events "
        "WHERE task_id = ? AND kind = 'scheduled' AND json_extract(payload, '$.result') IS NOT NULL "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# Rate-limit park
#
# A worker that exits ``KANBAN_RATE_LIMIT_EXIT_CODE`` used to be requeued ``ready`` at once and
# the next free slot relaunched it into the same quota wall (thousands of launches a day for a
# handful of completions). It now parks ``scheduled`` until the earliest time a route of the
# card's effective chain is due to cool down, read from the shared cooldown store
# (``agent/shared_primary_cooldown.py``), else a bounded backoff. Still no failure counted.
# ---------------------------------------------------------------------------


def _canonical_routes(
    model_override: Optional[str], provider_override: Optional[str], config: Any,
) -> list[tuple[str, str, str]]:
    """The card's effective route chain under ``config``, keyed the way the shared cooldown
    store keys it: the card's pin (``card_launch_route``), else the profile default, then the
    profile's fallback chain. Routes without a provider or model are dropped."""
    from agent.shared_primary_cooldown import canonical_route
    from agent.shared_primary_probe_runtime import _builtin_base_url, _configured_base_url
    from hermes_cli.fallback_config import get_fallback_chain
    from hermes_cli.model_alias_runtime import card_launch_route, resolve_default_route

    if model_override or provider_override:
        fields, _ = card_launch_route(model_override, provider_override, None, config)
    else:
        fields = {}
    if not fields.get("provider") or not fields.get("model"):
        # A raw model pin runs on the profile's provider; no pin runs the profile default.
        route = resolve_default_route(config)
        fields = {
            "model": fields.get("model") or route.model, "provider": route.provider,
            "base_url": route.base_url,
        }
    routes: list[tuple[str, str, str]] = []
    for entry in [fields, *get_fallback_chain(config)]:
        provider = str(entry.get("provider") or "").strip().lower()
        model = str(entry.get("model") or "").strip()
        if not provider or not model:
            continue
        base_url = (
            str(entry.get("base_url") or "").strip()
            or _configured_base_url(provider, model)
            or _builtin_base_url(provider)
        )
        routes.append(canonical_route((provider, base_url, model)))
    return list(dict.fromkeys(routes))


def earliest_route_reset(
    *, assignee: Optional[str], model_override: Optional[str], provider_override: Optional[str],
    now: float,
) -> Optional[float]:
    """Earliest active ``reset_at`` among the shared cooldown records on the card's chain, or
    ``None`` when no record names a route.

    Config and store belong to the card's ASSIGNEE profile (a shared board serves many), so both
    are read under that profile's scope; an assignee without a profile directory (isolated
    fixtures) reads the ambient one. A route with no record is unknown, not proof it is free:
    the worker only exits rate-limited after walking the chain, so the earliest recorded reset
    is the first time a relaunch can be worth a slot. Never raises: an unreadable profile,
    config or store means "no record" and the caller backs off."""
    from agent.shared_primary_cooldown import earliest_available
    from hermes_cli.kanban_db_dispatch import _worker_profile_scope
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env

    try:
        scope: Any = contextlib.nullcontext()
        if assignee:
            try:
                scope = _worker_profile_scope(resolve_profile_env(normalize_profile_name(assignee)))
            except FileNotFoundError:
                pass  # no profile dir: the ambient config, as _assignee_review_skill falls back
        with scope:  # the store path (HERMES_HOME) is the assignee's too, so read it in scope
            from hermes_cli.config import load_config_readonly
            routes = _canonical_routes(model_override, provider_override, load_config_readonly() or {})
            if not routes:
                return None
            _, reset_at = earliest_available(routes, now=now)
        return reset_at
    except Exception:
        # A dispatcher tick must never fail on this read; the traceback is kept so a card that
        # keeps backing off for want of a record is diagnosable.
        logger.debug(
            "kanban: rate-limit park could not read the chain's cooldown records for %r",
            assignee, exc_info=True,
        )
        return None


def rate_limit_backoff(streak: int, base: int) -> int:
    """``base`` doubled per consecutive rate-limited exit on the card (the first waits one
    ``base``), capped at ``RATE_LIMIT_BACKOFF_CAP_SECONDS``."""
    return min(max(base, 0) * (2 ** max(streak - 1, 0)), RATE_LIMIT_BACKOFF_CAP_SECONDS)


def _rate_limit_streak(conn: sqlite3.Connection, task_id: str) -> int:
    """The card's trailing closed ``rate_limited`` runs, the one just ended included; any
    other closed outcome (a completion, a crash) ends the streak."""
    rows = conn.execute(
        "SELECT outcome FROM task_runs WHERE task_id = ? AND ended_at IS NOT NULL "
        "ORDER BY id DESC LIMIT ?",
        (task_id, _RATE_LIMIT_STREAK_SCAN_LIMIT),
    )
    streak = 0
    for row in rows:
        if row["outcome"] != "rate_limited":
            break
        streak += 1
    return streak


def park_rate_limited(
    conn: sqlite3.Connection, task_ids: Sequence[str], *, now: Optional[int] = None,
) -> list[tuple[str, int]]:
    """Park each just-released rate-limited card ``scheduled`` until its chain's earliest
    cooldown reset, else a bounded backoff; returns ``(task_id, deadline)`` parked.

    Call OUTSIDE the reclaim txn, after the cards were released to their source phase: the
    cooldown read takes a cross-process lock with no timeout and must never sit inside the
    board's write txn. The park is a compare-and-set on that release, so a card another tick
    claimed meanwhile is left alone. No failure is counted. ``HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS=0``
    keeps the legacy immediate requeue (the guard then spaces it) and parks nothing."""
    from hermes_cli import kanban_db as _kb

    base = _kb._resolve_rate_limit_cooldown_seconds()
    if base <= 0 or not task_ids:
        return []
    now = int(time.time() if now is None else now)
    parked: list[tuple[str, int]] = []
    for task_id in task_ids:
        row = conn.execute(
            "SELECT status, assignee, model_override, provider_override FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if row is None or row["status"] not in ("ready", "review"):
            continue
        reset_at = earliest_route_reset(
            assignee=row["assignee"], model_override=row["model_override"],
            provider_override=row["provider_override"], now=float(now),
        )
        with _kb.write_txn(conn):
            streak = _rate_limit_streak(conn, task_id)
            deadline = (
                math.ceil(reset_at) if reset_at is not None
                else now + rate_limit_backoff(streak, base)
            )
            cur = conn.execute(
                "UPDATE tasks SET status = 'scheduled', scheduled_until = ? WHERE id = ? "
                "AND status = ? AND current_run_id IS NULL AND claim_lock IS NULL",
                (deadline, task_id, row["status"]),
            )
            if cur.rowcount != 1:
                continue  # claimed by another tick between the release and the park
            _stamp_run_park(conn, task_id, deadline)
            _kb._append_event(conn, task_id, "scheduled", {
                "reason": "rate_limited", "scheduled_until": deadline, "retry_status": row["status"],
                **({"source": "backoff", "streak": streak} if reset_at is None
                   else {"source": "cooldown_record"}),
            })
        parked.append((task_id, deadline))
    return parked


def _stamp_run_park(conn: sqlite3.Connection, task_id: str, deadline: int) -> None:
    """Record the park's deadline on the ``rate_limited`` run ``check_respawn_guard`` inspects,
    so a woken card is not held a second time by the guard's own cooldown window."""
    from hermes_cli import kanban_db as _kb

    row = conn.execute(
        "SELECT id, metadata FROM task_runs WHERE task_id = ? AND outcome = 'rate_limited' "
        "AND ended_at IS NOT NULL ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return
    metadata = _kb._json_dict(_kb._row_get(row, "metadata"))
    metadata["scheduled_until"] = deadline
    conn.execute("UPDATE task_runs SET metadata = ? WHERE id = ?", (_kb._json_or_null(metadata), row["id"]))
