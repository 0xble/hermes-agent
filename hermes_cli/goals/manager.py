"""Persistent session goals — the Ralph loop for Hermes.

A goal is a free-form objective that stays active across turns. By default an auxiliary-model
judge decides whether it is satisfied; opt-in autonomy requires evidence-backed completion. The continuation prompt is a normal user message appended via
``run_conversation`` (no system-prompt mutation or toolset swap — prompt caching stays intact). Judge
failures are fail-OPEN (``continue``); the turn budget is the backstop.
"""

from __future__ import annotations
from hermes_cli.goals_relay_receipts import (
    _relay_sender, _relay_receipt_id, _relay_ledger_receipts
)


import asyncio
import contextlib
from contextvars import ContextVar
import json
import logging
import math
import re
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union
from collections.abc import Mapping

from agent.notice_style import ContextNotice
from hermes_cli._subprocess_compat import noninteractive_git_env
from hermes_cli.goals_contract_commands import GoalContractCommandsMixin
from hermes_cli.goals_legacy_prompts import (
    _LEGACY_CONTINUATION_PROMPT_TEMPLATE, _LEGACY_CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE,
    _LEGACY_CONTINUATION_REVISIONS_TEMPLATE, _LEGACY_CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE,
    _PRE_531_ADDITIVE_CONTRACT_TEMPLATE,
)
from hermes_cli.goals_contract_items import (
    _migrate_legacy_revision_requirements, contract_remove_aliases, goal_remove_usage, render_removable_contract_items,
)
from hermes_cli.goal_evidence import (
    JUDGE_EVIDENCE_BLOCK_TEMPLATE,
    JUDGE_BACKGROUND_BLOCK_TEMPLATE, _called_tool_names, _render_background_block, _truncate,
    _READ_ONLY_STATUS_CALL_RE,
    _READ_ONLY_STATUS_TOOLS,
    _read_only_status_call,
    _evidence_only_read_only_status,
    _evidence_scan_truncated_for_turn,
    _goal_progress_fingerprint,
    _render_evidence_block,
)
from hermes_cli.goals_revisions import GoalRevisionsMixin
from hermes_cli.goals_autonomy import (
    AUTONOMY_CONTINUATION_TEMPLATE, GoalAutonomyMixin, goal_autonomy_enabled, migrate_autonomous_goal,
    acted_tools_row, autonomous_verdict, retire_goal,
)
from hermes_cli.goals_status import GoalStatusMixin
from hermes_cli.goals_evaluation import render_background_block
from hermes_cli.goals_peers import GoalPeersMixin, parse_pending_peers, validate_peer_completion
from hermes_cli.goals_authoring_refs import (
    _goal_authoring_is_labeled_reference, _goal_authoring_is_ordinal_hash,
    _goal_authoring_is_ordinary_identifier, _goal_authoring_text_is_path,
)
from hermes_cli.lifecycle_snapshot import snapshot_control
from hermes_cli.goals.authoring import (
    GOAL_AUTHORING_CONTRACT_FIELD_MAX_CHARS, GOAL_AUTHORING_MAX_CHARS, GoalAuthoringFinding,
    format_goal_authoring_warning, goal_authoring_findings, goal_authoring_fixed_wait,
    goal_authoring_readonly_contradiction, goal_authoring_required_effects, _GOAL_AUTHORING_BLANKET_LIMIT_RE,
    _GOAL_AUTHORING_BULLET_RE, _GOAL_AUTHORING_CLAUSE_START, _GOAL_AUTHORING_DURATION,
    _GOAL_AUTHORING_EMBEDDED_RE, _GOAL_AUTHORING_END_STATE, _GOAL_AUTHORING_END_STATE_BOUNDARY_RE,
    _GOAL_AUTHORING_FIELDS, _GOAL_AUTHORING_FIXED_WAIT_RE, _GOAL_AUTHORING_LIMIT_END,
    _GOAL_AUTHORING_LIMIT_NEGATION, _GOAL_AUTHORING_LOOKBACK_RE, _GOAL_AUTHORING_METRIC_WINDOW_RE,
    _GOAL_AUTHORING_NUMBERED_STEP_RE, _GOAL_AUTHORING_RECEIPT_RE, _GOAL_AUTHORING_REQUIRED_EFFECTS,
    _GOAL_AUTHORING_SCOPED_EFFECTS, _GOAL_AUTHORING_SCOPED_LIMITS, _GOAL_AUTHORING_SHA_RE,
    _GOAL_AUTHORING_STALE_REF_RES, _goal_authoring_values,
)
from hermes_cli.goals.state import (
    DEFAULT_MAX_TURNS, GoalContract, GoalState, contract_items, normalize_goal_max_turns, parse_contract,
    _CONTRACT_ALIASES, _CONTRACT_FIELDS, _CONTRACT_LABELS, _normalize_item_text, _render_extra_criteria,
    _split_text_units,
)
from hermes_cli.goals.judge import (
    DEFAULT_JUDGE_MAX_TOKENS, DEFAULT_JUDGE_TIMEOUT, DRAFT_CONTRACT_SYSTEM_PROMPT, GOAL_ALREADY_SEEN_KICK,
    JUDGE_CITED_EVIDENCE_BLOCK_TEMPLATE, JUDGE_DELEGATIONS_BLOCK_TEMPLATE, JUDGE_EMPTY_RESPONSE_PLACEHOLDER,
    JUDGE_LAST_VISIBLE_REPORT_BLOCK_TEMPLATE, JUDGE_RESUME_OVERRIDE_RULE, JUDGE_SYSTEM_PROMPT,
    JUDGE_UNRESOLVED_CITATIONS_TEMPLATE, JUDGE_USER_MESSAGES_BLOCK_TEMPLATE, JUDGE_USER_PROMPT_TEMPLATE,
    JUDGE_USER_PROMPT_WITH_CONTRACT_TEMPLATE, JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE, collect_goal_evidence,
    count_active_delegations, draft_contract, extract_citations, gather_background_processes, goal_kick_prompt,
    judge_goal, last_user_message_content, last_user_message_from_db, last_visible_report,
    resolve_cited_evidence, _BLOCKED_ON_USER_RE, _BLOCKED_PAUSE_RE, _CITATION_BACKTICK_RE,
    _CITATION_CONTEXT_CHARS, _CITATION_COUNT_RE, _CITATION_MAX_CHARS, _CITATION_MAX_EXCERPTS,
    _CITATION_MAX_NEEDLES, _CITATION_MAX_UNRESOLVED_SHOWN, _CITATION_MIN_CHARS, _CITATION_QUOTED_RE,
    _CITATION_ROWS_PER_NEEDLE, _CITATION_TOKEN_RE, _CITATION_URL_RE, _EVIDENCE_CALL_CHARS,
    _EVIDENCE_EXCLUDED_TOOLS, _EVIDENCE_EXCLUDED_TOOL_PREFIXES, _EVIDENCE_EXCLUSION_KW, _EVIDENCE_MAX_ENTRIES,
    _EVIDENCE_OUTPUT_CHARS, _EVIDENCE_SCAN_ROWS, _EvidenceRows, _GOAL_REPASTE_MIN_CHARS,
    _GOAL_REPASTE_MIN_SHARE, _JSON_OBJECT_RE, _JUDGE_RESPONSE_SNIPPET_CHARS, _JUDGE_RESPONSE_TAIL_CHARS,
    _RUNTIME_NOTICE_KINDS, _RUNTIME_NOTICE_LABELS, _USER_TYPED_KINDS, _call_goal_judge_llm, _citation_variants,
    _evidence_for_turn, _evidence_tool_excluded, _extract_json_object, _goal_judge_max_tokens,
    _goal_judge_setting, _goal_judge_timeout, _judge_response_window, _one_line, _parse_judge_response,
    _parse_wait_until, _render_cited_block, _runtime_notice_label, _tail, _truthy,
)
from hermes_cli.goals.messages import (
    _ANY_RELAY_HEADER_RE, _NON_HUMAN_SESSION_SOURCES, _RELAY_HEADER_RE, _SYNTHETIC_USER_PREFIXES,
    _USER_MESSAGES_MAX, _USER_MESSAGES_MAX_CHARS, _active_profile_name, _authenticated_relay_sender,
    _is_agent_origin, _relay_rows, _render_user_messages_block, _unwrap_steer, _user_message_rows,
)
from hermes_cli.goals.barriers import (
    _COMPLETION_NOTICE_GRACE_S, _async_delegation_completion_pending, _completion_notice_pending, _pid_alive,
    _process_outcome, _session_waiting,
)
from hermes_time import safe_strftime
from hermes_cli.heartbeat import SILENCE_MARKER, is_intentional_silence_response

logger = logging.getLogger(__name__)


# ``goals.min_continuation_gap_seconds`` remains the configured lower bound between
# automatic continuations. The no-progress ladder adds its own escalating waits on top.
DEFAULT_MIN_CONTINUATION_GAP_SECONDS = 15 * 60
_MIN_CONTINUATION_GAP_REASON = "minimum gap between autonomous goal continuations"

# Stable opening used by every standing-goal continuation prompt. Consumers that need to
# distinguish synthetic turns (for example durable-memory filters) should match this exact
# generated boundary rather than the loose ``[Continuing toward`` text.
GOAL_CONTINUATION_PREFIX = "[Continuing toward your standing goal]\nGoal:"
GOAL_GATE_FAILED_PREFIX = "[Continuing toward your standing goal — a quality gate failed]\nGoal:"


def is_continuation_gap_wait(state: Optional[GoalState]) -> bool:
    """True when the active barrier is only the minimum-gap hold between autonomous turns."""
    return bool(
        state is not None and state.waiting_until and state.waiting_on_pid is None
        and state.waiting_on_session is None and state.waiting_on_delegations == 0
        and state.waiting_reason == _MIN_CONTINUATION_GAP_REASON
    )


def normalize_goal_continuation_gap(value: Any, default: float = DEFAULT_MIN_CONTINUATION_GAP_SECONDS) -> float:
    """Normalize the minimum autonomous-continuation interval in seconds."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not (math.isfinite(parsed) and parsed >= 0):
        return float(default)
    return parsed


def _goal_budget_label(turns_used: int, max_turns: int) -> str:
    return f"{turns_used}/∞" if max_turns == 0 else f"{turns_used}/{max_turns}"


# ``paused_reason`` prefix of the judge's BLOCKED auto-pause. It is the ONE pause kind a real
# user message may undo (see ``GoalManager.resume_for_user_input``), so it must be
# distinguishable from user/budget/judge-failure pauses that share ``status="paused"``.
_BLOCKED_PAUSE_PREFIX = "judge blocked: "
_LEGACY_BLOCKED_PAUSE_PREFIX = "judged unachievable: "


# Automatic no-progress waits are one quiet ladder. They are not a failure
# condition: a goal remains active and a real event resets the ladder.
_NO_PROGRESS_BACKOFF_S = (15 * 60, 60 * 60, 4 * 60 * 60, 24 * 60 * 60)
# Timed waits are not clamped to a polling window; this is only a sanity ceiling against
# a typo'd year. Events (user message, delivered notification) still pierce any wait.
_MAX_TIMED_WAIT_S = 30 * 24 * 60 * 60
DEFAULT_MAX_CONSECUTIVE_NO_PROGRESS = 1


# Shared autonomous-wakeup reply contract. Goal continuations and /loop wakeups are machinery,
# not conversations: the user hears from them only when something new needs attention.
_UNCHANGED_AUTONOMOUS_RECHECK_RULE = (
    "A restart, update, or new release by itself is not news, and re-running a check that returns "
    "the same result as your last visible report counts as unchanged; reply with exactly "
    f"{SILENCE_MARKER} and nothing else. "
)


_AUTONOMOUS_REPLY_RULES = (
    "Check the CURRENT state now; re-check fresh and assume nothing from earlier wakeups. "
    "If since your last visible update nothing new and material happened and nothing needs the "
    "user's action (for example, you are still waiting on an external party, a scheduled check, "
    "or a background process), reply with exactly "
    f"{SILENCE_MARKER} and nothing else. Never post status like \"no change\", \"still waiting\", "
    "plain acknowledgements, \"next check at\", or what you did not do.\n"
    "When something changed, report only the new fact or needed action briefly, in one or two short lines. "
    "The FIRST time you claim the goal is done, include an Evidence section with exact proof and make that "
    "claim visible above it. Evidence may be a collapsed <details><summary>Evidence</summary>...</details> "
    "block where the platform renders toggles; keep exact identifiers and output lines verbatim in backticks. "
    "Make a done claim visible again only when its substance changed because new evidence, "
    "new state, or a changed blocker appeared. If you already reported done and nothing material changed "
    "since that report, reply with exactly "
    f"{SILENCE_MARKER} and nothing else; the runtime will still re-check completion. "
    + _UNCHANGED_AUTONOMOUS_RECHECK_RULE
    + "The FIRST time you are blocked or need user input, say so visibly. While the same blocker or input need "
    "is unchanged, reply with exactly "
    f"{SILENCE_MARKER} and nothing else.\n"
)

CONTINUATION_PROMPT_TEMPLATE = (
    f"{GOAL_CONTINUATION_PREFIX} {{goal}}\n\n"
    + _AUTONOMOUS_REPLY_RULES
    + "Continue working toward this goal. Take the next concrete step. "
    "If you believe the goal is complete, state so explicitly, cite the proof "
    "(exact identifiers or output lines from tool results, in backticks), and stop. "
    "If you are blocked and need input from the user, say so clearly and stop."
)

# Revision history never enters a continuation: the current contract is the whole binding state.
# Every shipped revision-appendix wording stays in goals_prompt_registry for classification only.

# With a completion contract: the block tells the agent what "done" means, how to prove it, what
# not to break, scope, and when to stop — so it targets the verification surface.
CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE = (
    f"{GOAL_CONTINUATION_PREFIX} {{goal}}\n\n"
    "Completion contract:\n"
    "{contract_block}\n\n"
    + _AUTONOMOUS_REPLY_RULES
    + "Continue working toward the outcome above. Take the next concrete step. "
    "Stay within the stated boundaries and do not violate the constraints. "
    "Your method may change in the plan without changing the contract. goal_set "
    "action=revise can only add requirements. If an enrolled criterion is contradictory, "
    "obsolete, or already falsified by history, name the conflict and propose "
    "prospective verification through goal_set action=replace, preserving all "
    "unrelated requirements and hard limits. Use the latest real user instruction "
    "verbatim when it authorizes replacement, otherwise request the precise "
    "session-control approval card. Do not ask the user to clear the goal or "
    "compose a slash command. Explicit /goal remove <kind> <N> remains available "
    "for user-directed removal. Before "
    "claiming the goal is done, audit each Verification item against current state "
    "and end with an Evidence section that quotes exact identifiers or output lines "
    "from tool results in "
    "backticks (commit SHAs, run ids, URLs, `N passed` lines), so the runtime "
    "can locate them. If you hit the stated stop condition or are otherwise "
    "blocked and need user input, say so clearly and stop."
)


# With /goal add criteria: surfaced verbatim to the agent and to the judge.
CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE = (
    f"{GOAL_CONTINUATION_PREFIX} {{goal}}\n\n"
    "Additional criteria the user added mid-loop:\n"
    "{subgoals_block}\n\n"
    + _AUTONOMOUS_REPLY_RULES
    + "Continue working toward the goal AND all additional criteria. Take "
    "the next concrete step. If you believe the goal and every "
    "additional criterion are complete, state so explicitly and stop. "
    "If you are blocked and need input from the user, say so clearly "
    "and stop."
)

# An idle blocker re-check: one short goal turn that verifies the blocker and does nothing else.
BLOCKER_VERIFY_PROMPT_TEMPLATE = (
    "[Checking the blocker on your paused goal]\n"
    "Goal: {goal}\n"
    "The goal paused waiting on the user for: {blocker}\n\n"
    "Check now whether that is done: test it directly with your tools (for example, confirm the "
    "sign-in or the state the goal needed). Take no other action toward the goal. Reply with what "
    "you found, and say plainly whether the blocker is cleared."
)

# Fed back when a quality gate fails: bounded output is the evidence to repair against (no judge).
CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE = (
    f"{GOAL_GATE_FAILED_PREFIX} {{goal}}\n\n"
    "The quality gate command below must pass before this goal can be "
    "declared done, and it just failed (attempt {attempt}/{max_retries}):\n"
    "  $ {command}\n"
    "Exit code: {exit_code}\n"
    "Output (tail):\n"
    "```\n"
    "{output}\n"
    "```\n\n"
    "Fix the underlying problem so this gate passes, then re-run it to "
    "confirm. Do not declare the goal complete while any gate fails. If the "
    "gate itself is wrong or cannot pass, say so clearly and stop."
)

# All standing-goal continuation prompts are runtime injections, including the gate-failure form.
# Keep this registry shared by CLI, gateway, and TUI admission classifiers.
GOAL_CONTINUATION_PREFIXES = (
    "[Continuing toward your standing goal]",
    "[Continuing toward your standing goal — a quality gate failed]",
)


def is_goal_continuation_text(text: Any) -> bool:
    return isinstance(text, str) and text.lstrip().startswith(GOAL_CONTINUATION_PREFIXES)


# ── Quality gates ─────────────────────────────────────────────────────


def _gate_workspace() -> tuple[Optional[str], Optional[str]]:
    """``(cwd, refusal)`` for this check's gates. A multi-session backend's process directory is not
    the session's project, so gates run in the scoped session workspace (#125369). A declared
    workspace that is not a directory on this host (deleted, remote, container) is a refusal: a
    relative gate run anywhere else would check a different project and could pass a failing goal,
    and no agent turn can fix it, so the caller pauses instead of retrying.
    No declared workspace keeps the classic resolution (TERMINAL_CWD, else the launch directory)."""
    from agent.runtime_cwd import resolve_agent_cwd, scoped_session_cwd

    declared = scoped_session_cwd()
    if declared:
        path = Path(declared).expanduser()
        if path.is_dir():
            return str(path), None
        return None, (f"the session workspace {declared} is not a directory on this host, "
                      "and running gates anywhere else would check a different project")
    try:
        return str(resolve_agent_cwd()), None
    except OSError:
        return None, None  # deleted launch directory: subprocess reports it per gate


# ── Persistence (state_meta) ──────────────────────────────────────────

def _meta_key(session_id: str) -> str:
    return f"goal:{session_id}"


_DB_CACHE: dict[str, Any] = {}
_DB_BOOTSTRAP_LOCK = threading.Lock()
_DB_BOOTSTRAP_INFLIGHT: dict[str, threading.Event] = {}

# How long a loop-thread caller waits for an ALREADY-RUNNING bootstrap before degrading to None.
# A normal store open is ~10-100ms so a mid-bootstrap call usually picks the cached handle up;
# a contended init (locked state.db mid-migration) exceeds it and degrades. Far under the
# watchdog's probe window.
_DB_BOOTSTRAP_LOOP_WAIT_S = 0.25

# The call that STARTS the bootstrap (cold cache) waits this long instead. A fresh state.db init
# (schema DDL, FTS tables, first hermes_cli.config import) measures ~300ms warm and more on slow
# CI — well past 0.25s, which used to drop the first /goal write ("Goal set" but nothing
# persisted). Only the kick call pays this one-time stall; later calls keep the short window.
_DB_BOOTSTRAP_INIT_WAIT_S = 1.5


def _bootstrap_session_db(home: str, done: threading.Event) -> None:
    """Open the store handle off-loop and populate the cache (worker thread)."""
    try:
        db = _acquire_session_db(home)
    except Exception as exc:  # pragma: no cover
        logger.debug("GoalManager: background store open raised (%s)", exc)
        db = None
    with _DB_BOOTSTRAP_LOCK:
        if db is not None and home not in _DB_CACHE:
            _DB_CACHE[home] = db
            db = None
        _DB_BOOTSTRAP_INFLIGHT.pop(home, None)
    if db is not None:  # lost the race; drop our reference
        _release_session_db(db)
    done.set()


def _get_session_db() -> Optional[Any]:
    """Cached store handle per HERMES_HOME (profile switches pick the right store); None on any failure.

    Never opens the store on an event-loop thread: a cache miss there kicks a one-shot background
    bootstrap and waits a bounded grace window (the kick call waits ``_DB_BOOTSTRAP_INIT_WAIT_S`` so a
    healthy cold init completes and the first write isn't dropped).
    """
    try:
        from hermes_constants import get_hermes_home

        home = str(get_hermes_home())
    except Exception as exc:  # pragma: no cover
        logger.debug("GoalManager: store bootstrap failed (%s)", exc)
        return None

    # ``hermes profile delete`` force-closes every store under the profile home before rmtree; a
    # cached handle opens the store again on its next touch, so a same-name recreate writes a live store.
    cached = _DB_CACHE.get(home)
    if cached is not None:
        return cached

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        on_loop_thread = False
    else:
        on_loop_thread = True

    if on_loop_thread:
        with _DB_BOOTSTRAP_LOCK:
            # Re-check under the lock: a bootstrap may have finished since the unlocked read.
            cached = _DB_CACHE.get(home)
            if cached is not None:
                return cached
            done = _DB_BOOTSTRAP_INFLIGHT.get(home)
            wait = _DB_BOOTSTRAP_LOOP_WAIT_S   # already running: brief grace window only
            if done is None:
                done = _DB_BOOTSTRAP_INFLIGHT[home] = threading.Event()
                threading.Thread(target=_bootstrap_session_db, args=(home, done), name="goals-sessiondb-bootstrap", daemon=True).start()
                wait = _DB_BOOTSTRAP_INIT_WAIT_S   # kick call pays the one-time init cost
        done.wait(wait)
        return _DB_CACHE.get(home)

    try:
        db = _acquire_session_db(home)
    except Exception as exc:  # pragma: no cover
        logger.debug("GoalManager: store open raised (%s)", exc)
        return None
    with _DB_BOOTSTRAP_LOCK:
        existing = _DB_CACHE.get(home)
        if existing is not None:
            # A concurrent bootstrap won the race; drop our reference so connections don't leak.
            _release_session_db(db)
            return existing
        _DB_CACHE[home] = db
    return db


def _acquire_session_db(home: str):
    """A handle on ``home``'s process-shared store, the one writer per profile every handle shares (a
    second writer beside the gateway's carries its own close-time checkpoint, the #90837 corruption
    shape). The store opens here, on the calling thread, so an unopenable store raises here."""
    from persistence_assembly import open_persistence, profile_scope
    return open_persistence(profile_scope(home=Path(home)), eager=True)


def _release_session_db(db) -> None:
    try:
        db.close()
    except Exception:
        pass


def _warn_dropped_write(manager: str, kind: str, session_id: str) -> None:
    """WARN on a dropped state write — the reply already told the user the state was set. One shared
    message keeps goal, loop and heartbeat logs greppable as one bug class."""
    logger.warning(
        "%s: %s for %s not persisted — session DB unavailable "
        "(bootstrap window exceeded, in-memory state still active)",
        manager, kind, session_id,
    )


def _parse_goal_row(session_id: str, raw: str) -> GoalState:
    try:
        return GoalState.from_json(raw)
    except Exception as exc:
        logger.warning("GoalManager: could not parse stored goal for %s: %s", session_id, exc)
        raise GoalRowCorrupt(
            "existing goal could not be parsed; refusing to overwrite it. /goal clear discards it"
        ) from exc


def load_goal(session_id: str, *, cursor=None, db=None) -> Optional[GoalState]:
    """Load the goal, atomically upgrading legacy history-backed requirements once."""
    if not session_id:
        return None
    db = _get_session_db() if db is None else db
    if db is None:
        return None
    try:
        if cursor is not None:
            row = cursor.execute("SELECT value FROM state_meta WHERE key = ?", (_meta_key(session_id),)).fetchone()
            raw = row[0] if row else None
        else:
            raw = db.state_meta.get(_meta_key(session_id))
    except Exception as exc:
        if cursor is not None:
            raise
        logger.warning("GoalManager: get_meta failed for %s: %s", session_id, exc)
        raise GoalPersistenceError("existing goal could not be read; refusing to treat it as absent") from exc
    if not raw:
        return None
    state = _parse_goal_row(session_id, raw)
    migrated = _migrate_legacy_revision_requirements(state)
    if not (migrate_autonomous_goal(state) or migrated):
        return state

    # Session-control mutations already own the SessionDB write transaction. Re-entering
    # _execute_write here deadlocks on the non-reentrant writer lock; apply the migration to the
    # caller's cursor instead. The enclosing command CAS then commits migration + mutation
    # atomically.
    if cursor is not None:
        state.mutation_id = uuid.uuid4().hex
        cursor.execute("UPDATE state_meta SET value = ? WHERE key = ?",
                       (state.to_json(), _meta_key(session_id)))
        return state

    def _txn(conn) -> Optional[GoalState]:
        # Never overwrite a command or verdict that raced the initial read.
        row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (_meta_key(session_id),)).fetchone()
        if row is None or not row[0]:
            return None
        live = GoalState.from_json(row[0])
        migrated = _migrate_legacy_revision_requirements(live)
        if migrate_autonomous_goal(live) or migrated:
            live.mutation_id = uuid.uuid4().hex
            conn.execute("UPDATE state_meta SET value = ? WHERE key = ?", (live.to_json(), _meta_key(session_id)))
        return live

    try:
        return db.state_meta.transaction(_txn)
    except Exception as exc:
        # The row existed and the migration was computed successfully. Returning None here makes
        # GoalManager believe there is no goal, so a following /goal <text> can overwrite the
        # unrestored durable row. Keep the migrated in-memory state and mark it so ordinary
        # mutations retry the migration transaction; set() explicitly refuses to replace it.
        state._legacy_migration_pending = True
        logger.warning("GoalManager: legacy requirement migration failed for %s: %s", session_id, exc, exc_info=True)
        return state


def save_goal(session_id: str, state: GoalState, *, cursor=None) -> None:
    """Persist a goal to the session store. No-op if the store is unavailable."""
    if not session_id:
        return
    db = _get_session_db()
    if db is None:
        if cursor is not None:
            raise RuntimeError("session-control store unavailable")
        _warn_dropped_write("GoalManager", "goal", session_id)
        return
    validate_peer_completion(state)
    try:
        state.mutation_id = uuid.uuid4().hex
        if cursor is None:
            db.state_meta.set(_meta_key(session_id), state.to_json())
        else:
            cursor.set(_meta_key(session_id), state.to_json())
    except Exception as exc:
        if cursor is not None:
            raise
        logger.debug("GoalManager: set_meta failed: %s", exc)


def clear_goal_wait_if_since(session_id: str, waiting_since: float) -> tuple[bool, Optional[GoalState]]:
    """Atomically clear the wait barrier iff the durable row is still the active wait parked at
    ``waiting_since``. Read, compare and write run in one ``BEGIN IMMEDIATE`` transaction, so a
    concurrent re-park, pause or clear (resumed turn, goal command) can never be overwritten by a
    stale snapshot. Returns ``(cleared, row_as_seen)``."""
    db = _get_session_db()
    if not session_id or db is None:
        return False, None
    key = _meta_key(session_id)

    def _txn(conn) -> tuple[bool, Optional[GoalState]]:
        row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
        if row is None or not row[0]:
            return False, None
        state = GoalState.from_json(row[0])
        has_wait = state.waiting_on_pid is not None or state.waiting_on_session is not None or getattr(state, "waiting_on_user_message", False) or state.waiting_until
        if state.status != "active" or not has_wait or state.waiting_since != waiting_since:
            return False, state
        state.clear_wait(preserve_notice_key=True)
        state.mutation_id = uuid.uuid4().hex
        conn.execute("UPDATE state_meta SET value = ? WHERE key = ?", (state.to_json(), key))
        return True, state

    try:
        return db.state_meta.transaction(_txn)
    except Exception as exc:
        logger.warning("GoalManager: conditional wait clear failed for %s: %s", session_id, exc)
        return False, None


def clear_goal(session_id: str) -> None:
    """Mark a goal cleared in the DB (preserved for audit, status=cleared)."""
    state = load_goal(session_id)
    if state is None:
        return
    state.status = "cleared"
    save_goal(session_id, state)


def migrate_goal_to_session(old_session_id: str, new_session_id: str, *, reason: str = "") -> bool:
    """Carry a persistent /goal from a parent session to its continuation. Best-effort, never raises
    (a failure here must not block compression). Returns True when a goal was migrated.

    Context compression rotates ``session_id`` to a fresh child session, but ``load_goal`` does a flat
    ``goal:<session_id>`` lookup with no parent-lineage walk — so an active goal silently dies at the
    compaction boundary (#33618). Copy the goal onto the new session and archive the old row as ``cleared``
    so exactly one active goal row exists per logical conversation (avoids the "two active goals" hazard of
    a pure copy).
    """
    if not old_session_id or not new_session_id or old_session_id == new_session_id:
        return False
    try:
        db = _get_session_db()
        if db is None:
            return False

        def migrate(cursor):
            if cursor.get(_meta_key(new_session_id)) is not None:
                return False
            state = load_goal(old_session_id, cursor=cursor, db=db)
            if state is None or state.status == "cleared":
                return False
            # A skipped write must roll back the transfer just like a failed write.
            for sid in (new_session_id, old_session_id):
                if sid == old_session_id:
                    state.status = "cleared"
                save_goal(sid, state, cursor=cursor)
                if cursor.get(_meta_key(sid)) != state.to_json():
                    raise GoalPersistenceError("goal transfer did not persist")
            return True

        if not db.state_meta.transaction(migrate):
            return False
        logger.debug("GoalManager: migrated goal %s -> %s (%s)", old_session_id, new_session_id, reason or "rotation")
        return True
    except Exception:  # pragma: no cover - defensive
        logger.debug("GoalManager: goal migration failed", exc_info=True)
        return False


# Opens every barrier-lift note. The note is generated, so memory gates drop it with the
# continuation it is appended to (agent.synthetic_prompt).
GOAL_WAIT_LIFTED_NOTE_OPEN = "[Goal wait lifted: "


def _barrier_lift_note(state: Optional[GoalState]) -> str:
    """One factual line appended to an idle-woken continuation, so the agent does not assume the
    awaited work succeeded. Never asks for a rerun: interrupted work may have side effects."""
    if state is None:
        return ""
    if state.waiting_on_session:
        sid = state.waiting_on_session
        outcome = _process_outcome(sid)
        if outcome is None:
            return (f"{GOAL_WAIT_LIFTED_NOTE_OPEN}background process {sid} is no longer tracked and its outcome "
                    "is unknown. Check its output or artifacts and verify the real state before rerunning; "
                    "do not assume it succeeded.]")
        if outcome.get("running"):
            return (f"{GOAL_WAIT_LIFTED_NOTE_OPEN}background process {sid} is still running. "
                    "Check its progress before waiting again.]")
        if outcome.get("completion_reason") == "killed":
            status = ("stopped" if outcome.get("termination_source") in {"kill_all", "gateway_shutdown"}
                      else "was killed by an explicit kill")
            return (f"{GOAL_WAIT_LIFTED_NOTE_OPEN}background process {sid} {status} before it finished "
                    f"(exit {outcome.get('exit_code')}). Its result is incomplete; check it with the process "
                    "tool and verify the real state before deciding whether to rerun that work.]")
        return (f"{GOAL_WAIT_LIFTED_NOTE_OPEN}background process {sid} finished "
                f"({outcome.get('completion_reason') or 'exited'}, exit {outcome.get('exit_code')}). "
                "Read its output with the process tool before continuing.]")
    if state.waiting_on_pid:
        if _pid_alive(state.waiting_on_pid):
            return (f"{GOAL_WAIT_LIFTED_NOTE_OPEN}pid {state.waiting_on_pid} is still running. "
                    "Check its progress before waiting again.]")
        return f"{GOAL_WAIT_LIFTED_NOTE_OPEN}pid {state.waiting_on_pid} has exited. Verify its result before continuing.]"
    return ""


def list_parked_goals() -> list[tuple[str, GoalState]]:
    """``[(session_id, GoalState)]`` for every ACTIVE goal carrying a wait barrier in the current
    profile's store; ``[]`` on any DB error. Used by the gateway's idle wakeup ticker."""
    db = _get_session_db()
    if db is None:
        return []
    out: list[tuple[str, GoalState]] = []
    try:
        rows = [(_e.key, _e.value) for _e in db.state_meta.list_prefix("goal:")]
    except Exception as exc:
        logger.debug("GoalManager: list_meta_prefix failed: %s", exc)
        return []
    for key, raw in rows:
        if not raw or ('"active"' not in raw and not goal_autonomy_enabled()):
            continue
        try:
            state = load_goal(key[len("goal:"):]) if goal_autonomy_enabled() else GoalState.from_json(raw)
        except Exception:
            continue
        if state is not None and state.status == "active" and (
                state.waiting_on_pid is not None or state.waiting_on_session is not None or getattr(state, "waiting_on_user_message", False) or state.waiting_until):
            out.append((key[len("goal:"):], state))
    return out


def store_has_parked_goal(db: Any) -> bool:
    """True when *db* holds an active goal with a wait barrier. Propagates read errors so an idle
    gate can tell "empty" from "unavailable" (callers fail open)."""
    for _key, raw in [(_e.key, _e.value) for _e in db.state_meta.list_prefix("goal:")]:
        if raw and ('"active"' in raw or goal_autonomy_enabled()):
            try:
                state = GoalState.from_json(raw)
            except Exception:
                return True
            if goal_autonomy_enabled() and migrate_autonomous_goal(state):
                return True
            if state.status == "active" and (
                    state.waiting_on_pid is not None or state.waiting_on_session is not None or getattr(state, "waiting_on_user_message", False) or state.waiting_until):
                return True
    return False


# ── GoalManager — the orchestration surface CLI + gateway talk to ──────

# Goal authority and recorded-user/evidence helpers live in a topical sibling.
# The imports keep the facade patch seam used by CLI, gateway, loops and tests.
_REVISION_EVIDENCE_MIN_CHARS = 12
from hermes_cli.goals_authority import (
    _AUTHORITY_PRESERVE_RE, _REPLACEMENT_ACTION_RE, _REPLACEMENT_BUDGET_TARGET_RE,
    _REPLACEMENT_GATE_TARGET_RE, _REPLACEMENT_NEGATION_RE, _REMOVAL_VERBS,
    _REVISION_QUOTE_MIN_CHARS, _REVISION_SOURCE_MAX_CHARS, _REPLY_QUOTE_RE,
    _NON_AUTHORITATIVE_QUOTE_RE, _NON_AUTHORITATIVE_SPANS_RE,
    _authority_unit_records, _authority_units, _bounded_authority_match,
    _bounded_evidence_match, _direct_authority_unit, _evidence_is_negated,
    _explicit_restriction_removals, _is_user_typed, _mask_non_authoritative_spans,
    _mask_replacement_objective_spans, _normalize_authority_text,
    _normalize_authority_value, _removal_authority_text, _removal_instruction_units,
    _replacement_action_is_authorized, _replacement_goal_is_negated, _requirement_diff,
    _typed_user_message_records_since, _typed_user_message_text, _unit_is_non_directive,
    user_messages_since,
)
from hermes_cli.goals_gate import DEFAULT_GATE_MAX_RETRIES, DEFAULT_GATE_TIMEOUT_SECONDS, GoalGate, freeze_digest, run_gate


# One notice per judge outage for the whole process, not one per goal: a provider outage
# hits every active goal at once. Require a later failed attempt; any success resets both flags.
_JUDGE_OUTAGE_LOCK = threading.Lock()
_JUDGE_OUTAGE_PENDING = _JUDGE_OUTAGE_ACTIVE = False
JUDGE_OUTAGE_NOTICE = "⚠ Goal judge unavailable; goals stay active and back off until it recovers."


def _judge_outage_notice(*, failed: bool) -> str:
    """Announce only consecutive failed attempts; ``failed=False`` ends the outage."""
    global _JUDGE_OUTAGE_PENDING, _JUDGE_OUTAGE_ACTIVE
    with _JUDGE_OUTAGE_LOCK:
        if not failed:
            _JUDGE_OUTAGE_PENDING = _JUDGE_OUTAGE_ACTIVE = False
            return ""
        if not _JUDGE_OUTAGE_PENDING:
            _JUDGE_OUTAGE_PENDING = True
            return ""
        if _JUDGE_OUTAGE_ACTIVE:
            return ""
        _JUDGE_OUTAGE_ACTIVE = True
        return JUDGE_OUTAGE_NOTICE


def _decision(status, should_continue: bool, prompt: Optional[str], verdict: str, reason: str, message: str) -> dict[str, Any]:
    return {"status": status, "should_continue": should_continue, "continuation_prompt": prompt,
            "verdict": verdict, "reason": reason, "message": ContextNotice(message) if verdict == "done" else message}


# Paused goals stay paused until the user resumes them; every surface's paused row names this.
GOAL_RESUME_HINT = "/goal resume to continue"
# A budget pause's paused_reason starts with this; Desktop's Continue button keys on it (goal-display-state.ts).
BUDGET_PAUSE_PREFIX = "turn budget exhausted"
# A judge pause records why in paused_reason; Desktop's goal badge keys on both (goal-display-state.ts).
UNACHIEVABLE_PAUSE_PREFIX = "judged unachievable: "
NEEDS_USER_PAUSE_PREFIX = "waiting on you: "
NEEDS_USER_HINT = "waiting on you — resumes when you reply that it is done, or /goal resume"
BLOCKED_VERDICTS = frozenset({"blocked", "needs_user"})
# Idle verify-turn delays after a needs-user pause and after each failed automatic check; past the
# last, it holds. Surfaces without an idle tick count reply checks instead.
BLOCKER_RECHECK_DELAYS = (120, 300, 600)
MAX_BLOCKER_CHECKS = len(BLOCKER_RECHECK_DELAYS)


_JUDGE_CONFIG_HINT = (
    "~/.hermes/config.yaml:\n  auxiliary:\n    goal_judge:\n      provider: {provider}\n      model: {model}\n"
    "Then /goal resume to continue."
)


class GoalPersistenceError(RuntimeError):
    """A durable goal change failed, so callers must not acknowledge or schedule it."""


class GoalRowCorrupt(GoalPersistenceError):
    """The stored goal row exists but cannot be parsed; only ``clear()`` may replace it."""


class _GoalMutationRefused(Exception):
    """A command mutation rejected the live row; carries the original error out of the txn."""

    def __init__(self, error: BaseException):
        super().__init__(str(error))
        self.error = error


def _live_goal(state: Optional[GoalState]) -> GoalState:
    if state is None or state.status not in {"active", "paused"}:
        raise RuntimeError("no active goal")
    return state


# Scope direct judge saves to their caller. Commands on the same manager can run
# concurrently while the model is deciding.
_judged_goal: ContextVar[tuple[object, str] | None] = ContextVar("judged_goal", default=None)


class GoalManager(GoalPeersMixin, GoalAutonomyMixin, GoalStatusMixin, GoalRevisionsMixin, GoalContractCommandsMixin):
    """Per-session goal state + continuation decisions.

    The CLI and gateway each hold one per live session. ``evaluate_after_turn`` calls the judge and
    returns the decision dict that drives the next turn; ``next_continuation_prompt`` is the
    canonical user-role message to feed back into ``run_conversation``.
    """

    def __init__(self, session_id: str, *, default_max_turns: int = DEFAULT_MAX_TURNS,
                 min_continuation_gap_seconds: Optional[float] = None, cursor=None):
        self._snapshot_lock = threading.RLock()
        self.session_id = session_id
        self.default_max_turns = normalize_goal_max_turns(default_max_turns)
        if min_continuation_gap_seconds is None:
            # Callers that own the gateway/config boundary pass the resolved
            # default explicitly. Keeping the manager's library default disabled
            # preserves direct CLI/TUI and test callers that intentionally drive
            # turns synchronously without a wall-clock scheduler.
            min_continuation_gap_seconds = 0
        self.min_continuation_gap_seconds = normalize_goal_continuation_gap(min_continuation_gap_seconds)
        # Session controls lend their write transaction; ordinary drivers keep independent writes.
        self._cursor = cursor
        # A row that exists but cannot be read must not break every user turn or the commands that
        # recover it. The manager holds no state (no continuation, judge, or revive) and remembers
        # why; writes still re-read the live row and refuse to overwrite it.
        self._unreadable: Optional[GoalPersistenceError] = None
        self._state: Optional[GoalState] = None
        self.refresh()
        self.superseded = False

    @contextlib.contextmanager
    def unless_replaced(self):
        """A direct judge save cannot overwrite a newer round, even for the same goal."""
        self.superseded = False
        binding = (self, self._state.to_json()) if self._state is not None else None
        token = _judged_goal.set(binding)
        try:
            yield
        finally:
            _judged_goal.reset(token)

    # --- introspection ------------------------------------------------

    @property
    def state(self) -> Optional[GoalState]:
        return self._state

    def is_active(self) -> bool:
        return self._state is not None and self._state.status == "active"

    def has_goal(self) -> bool:
        return self._state is not None and self._state.status in {"active", "paused"}

    @property
    def unreadable(self) -> bool:
        """True when a stored goal row exists but this manager could not load it."""
        return self._unreadable is not None

    def awaiting_user(self) -> bool:
        """Paused by a needs-user verdict whose blocker checks are not used up (those resume by themselves)."""
        s = self._state
        return (s is not None and s.status == "paused" and s.paused_by == "system"
                and (s.paused_reason or "").startswith(NEEDS_USER_PAUSE_PREFIX))

    def judges_after_turn(self) -> bool:
        """Every surface's post-turn hook runs ``evaluate_after_turn`` when this holds."""
        return self.is_active() or self.awaiting_user()

    def blocker_check_due(self) -> bool:
        return self.awaiting_user() and 0 < getattr(self._state, "next_blocker_check_at", 0.0) <= time.time()

    def has_contract(self) -> bool:
        return self._state is not None and self._state.has_contract()

    # --- mutation -----------------------------------------------------

    def _save(self) -> Optional[GoalState]:
        snapshot = getattr(self, "_evaluation_snapshot", None)
        if snapshot is not None:
            from hermes_cli.goals_evaluation import assert_goal_snapshot
            db, expected = snapshot
            assert_goal_snapshot(self.session_id, expected, db)
            return self._state
        judged = _judged_goal.get()
        if judged is not None and judged[0] is self and self._state is not None:
            from hermes_cli.goals_evaluation import GoalEvaluationConflict, commit_goal_snapshot
            db = _get_session_db()
            if db is None:
                self.superseded = True
                return self._state
            try:
                commit_goal_snapshot(self.session_id, judged[1], self._state, db, evaluation=True)
            except GoalEvaluationConflict:
                self.superseded = True
                self.refresh()
            else:
                _judged_goal.set((self, self._state.to_json()))
            return self._state
        if self._cursor is None:
            save_goal(self.session_id, self._state)
        else:
            save_goal(self.session_id, self._state, cursor=self._cursor)
        return self._state

    def _mutate_current(self, mutate, *, discard_corrupt: bool = False):
        """Apply ``mutate(state)`` to the CURRENT durable goal row in one write transaction.

        Commands and the evaluator run on different managers (the gateway loads the command
        manager and dispatches it in separate executor hops), so the in-memory snapshot can be
        stale. Saving it blindly would undo a concurrent verdict: re-activating a budget pause or
        refunding consumed turns. Instead the row is re-read under ``BEGIN IMMEDIATE``, the edit is
        applied to that live state (lifecycle fields stay whatever is current), and the result is
        written with a fresh mutation token. The caller's manager is refreshed from the row, so
        continuation decisions after a command see current state. ``mutate`` receives ``None``
        when no row exists, must validate before mutating, and must not touch the database (the
        transaction may be replayed on lock contention). Inside an evaluator snapshot the edit is
        staged locally; the evaluator's own compare-and-set commit settles it. A row that cannot be
        parsed refuses every mutation except ``discard_corrupt``, which tombstones it unparsed.
        """
        if getattr(self, "_evaluation_snapshot", None) is not None or getattr(self, "_staging_internal", False):
            # Evaluator-internal transitions (judge waits, no-progress parks) act on the judged
            # snapshot; the evaluator's compare-and-set commit settles them.
            result = mutate(self._state)
            if self._state is not None:
                self._save()
            return result
        db = _get_session_db() if self.session_id else None
        if db is None or not hasattr(db, "state_meta"):
            result = mutate(self._state)
            if self._state is not None:
                save_goal(self.session_id, self._state)   # warns on a dropped write
            return result
        key = _meta_key(self.session_id)
        seen: list[Optional[GoalState]] = []

        def _txn(conn):
            seen.clear()
            row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
            try:
                live = _parse_goal_row(self.session_id, row[0]) if row and row[0] else None
            except GoalRowCorrupt:
                if not discard_corrupt:
                    raise
                # A cleared tombstone keeps the instance fence monotonic for the next /goal set.
                tombstone = GoalState(goal="", status="cleared", created_at=time.time(),
                                      mutation_id=uuid.uuid4().hex)
                conn.execute("UPDATE state_meta SET value = ? WHERE key = ?", (tombstone.to_json(), key))
                return None, None
            # Compare normalized JSON so a no-op command never mints a token (which would
            # needlessly interrupt an in-flight evaluation).
            original = live.to_json() if live is not None else None
            if live is not None:
                _migrate_legacy_revision_requirements(live)
            seen.append(None if live is None else GoalState.from_json(live.to_json()))
            try:
                result = mutate(live)
                if live is not None:
                    validate_peer_completion(live)
            except Exception as exc:
                raise _GoalMutationRefused(exc) from exc   # rolls the transaction back
            if live is not None and live.to_json() != original:
                live.mutation_id = uuid.uuid4().hex
                conn.execute("UPDATE state_meta SET value = ? WHERE key = ?", (live.to_json(), key))
            return live, result

        if self._cursor is not None:
            try:
                live, result = _txn(self._cursor)
            except _GoalMutationRefused as refused:
                if seen:
                    self._adopt(seen[0])
                raise refused.error from None
            except GoalRowCorrupt:
                raise
            except Exception as exc:
                logger.warning("GoalManager: atomic goal mutation for %s not persisted: %s", self.session_id, exc)
                raise GoalPersistenceError("goal change was not saved; try again") from exc
            self._adopt(live)
            return result

        try:
            live, result = db.state_meta.transaction(_txn)
        except _GoalMutationRefused as refused:
            if seen:
                self._adopt(seen[0])
            raise refused.error from None
        except GoalRowCorrupt:
            raise
        except Exception as exc:
            logger.warning("GoalManager: atomic goal mutation for %s not persisted: %s", self.session_id, exc)
            raise GoalPersistenceError("goal change was not saved; try again") from exc
        self._adopt(live)
        return result

    def _adopt(self, live: Optional[GoalState]) -> None:
        """Refresh from the written row, keeping object identity for callers holding ``state``."""
        if live is None or self._state is None:
            self._state = live
        else:
            self._state.__dict__.update(live.__dict__)
            if not hasattr(live, "_legacy_migration_pending"):
                self._state.__dict__.pop("_legacy_migration_pending", None)

    def _require_goal(self) -> GoalState:
        if self._state is None or not self.has_goal():
            raise RuntimeError("no active goal")
        return self._state

    def _require_active(self) -> GoalState:
        if self._state is None or self._state.status != "active":
            raise RuntimeError("no active goal to park")
        return self._state

    def _pause_state(self, reason: str) -> None:
        if self._state is None:
            return
        self._state.clear_wait()
        self._state.status = "paused"
        self._state.paused_reason = reason
        self._state.paused_by = "system"
        self._save()

    def _pause_decision(self, paused_reason: str, verdict: str, reason: str, message: str) -> dict[str, Any]:
        if goal_autonomy_enabled():
            return self._autonomy_retry(paused_reason)
        self._pause_state(paused_reason)
        return _decision("paused", False, None, verdict, reason, message)

    def _next_instance_time(self) -> float:
        """A new goal instance's created_at, strictly after the one it supersedes.

        created_at is the continuation instance fence, so a coarse or frozen clock must not let a
        replacement or re-set reuse the previous instance's value.
        """
        prior = self._state.created_at if self._state is not None else getattr(self, "_cleared_instance", 0.0)
        # Another manager may have set a newer instance since this one loaded: include the stored
        # row (cleared rows stay stored) so two instances never share a created_at.
        try:
            stored = load_goal(self.session_id) if self._cursor is None else load_goal(
                self.session_id, cursor=self._cursor)
        except Exception:
            stored = None
        prior = max(float(prior or 0.0), float(getattr(stored, "created_at", 0.0) or 0.0))
        return max(time.time(), prior + 1e-6)

    @snapshot_control
    def set(self, goal: str, *, max_turns: Optional[int] = None, contract: Optional[GoalContract] = None) -> GoalState:
        goal = (goal or "").strip()
        if not goal:
            raise ValueError("goal text is empty")
        # A cached manager may predate a restored row or a failed read. Re-read before replacing
        # rather than interpreting its stale None as proof that the durable goal is absent.
        live = load_goal(self.session_id)
        if live is not None and live.pending_peers and live.status not in {"cleared", "done"}:
            raise ValueError("resolve pending peer work or explicitly clear the goal before setting another")
        if getattr(live, "_legacy_migration_pending", False):
            self._state = live
            raise GoalPersistenceError(
                "existing goal migration was not saved; refusing to overwrite it; try again"
            )
        if goal_autonomy_enabled() and live is not None and live.status in {"active", "paused"}:
            raise ValueError("Use revise or replace to preserve the existing goal contract")
        self._state = GoalState(
            goal=goal, status="active", turns_used=0, created_at=self._next_instance_time(), last_turn_at=0.0,
            max_turns=self.default_max_turns if max_turns is None else normalize_goal_max_turns(max_turns),
            contract=contract if contract is not None else GoalContract(),
            revisions=self._history_for_next_goal(live),
        )
        return self._save()

    @snapshot_control
    def set_contract(self, contract: GoalContract) -> Optional[GoalState]:
        """Attach or replace the completion contract on the active goal."""
        def _apply(state):
            if state is not None:
                state.contract = contract or GoalContract()
            return state
        return self._mutate_current(_apply)

    @snapshot_control
    def pause(self, reason: str = "user-paused", *, by: str = "user") -> Optional[GoalState]:
        def _apply(state):
            if state is None or state.status == "cleared":
                return None   # a concurrent /goal clear stays cleared
            state.status = "paused"
            state.paused_reason = reason
            state.paused_by = by
            state.clear_wait()   # a wait barrier is meaningless once paused
            state.consecutive_no_progress = 0
            state.backoff_level = 0
            return state
        return self._mutate_current(_apply)

    @snapshot_control
    def resume(self, *, reset_budget: bool = True, user_override: bool = True,
               by: str = "user", max_turns: Optional[int] = None) -> Optional[GoalState]:
        """Resume through a live-row mutation, optionally recording a user override.

        ``by="agent"`` lifts only the agent's own pause, never a user or system pause."""
        def _apply(state):
            if state is None or state.status == "cleared":
                return None
            if by == "agent" and not (state.status == "paused" and state.paused_by == "agent"):
                return None
            prior_block_reason = state.last_reason or state.paused_reason or "unknown blocker"
            record_override = user_override and (
                state.status == "paused" and state.last_verdict == "blocked"
                and (state.paused_reason or "").startswith((_BLOCKED_PAUSE_PREFIX, _LEGACY_BLOCKED_PAUSE_PREFIX))
            )
            if record_override:
                before = {"goal": state.goal, **state.contract.to_dict(), "subgoals": list(state.subgoals)}
                state.revisions.append({
                    "at": time.time(), "actor": "user", "user_command": "/goal resume",
                    "reason": f"Brian resumed over block: {prior_block_reason}",
                    "user_quote": "", "user_message": "", "before": before, "after": before,
                })
            if by == "user" and max_turns is not None:
                state.max_turns = normalize_goal_max_turns(max_turns, state.max_turns)
            self._resume_state(state, reset_budget=reset_budget)
            return state
        return self._mutate_current(_apply)

    @snapshot_control
    def resume_for_user_input(self) -> bool:
        """Reactivate a goal paused by the judge for required user input.

        Runs on every admitted user turn, so a goal that cannot be read or saved stays as it is and
        the turn proceeds; it never raises into the turn."""
        if self._unreadable is not None:
            return False

        def _apply(state):
            if state is None or state.status != "paused" or state.last_verdict != "blocked":
                return False
            if not (state.paused_reason or "").startswith((_BLOCKED_PAUSE_PREFIX, _LEGACY_BLOCKED_PAUSE_PREFIX)):
                return False
            self._resume_state(state, reset_budget=False)
            return True
        try:
            return self._mutate_current(_apply)
        except GoalPersistenceError as exc:
            logger.warning("GoalManager: blocked goal for %s not revived: %s", self.session_id, exc)
            return False

    @snapshot_control
    def clear(self, *, reason: str = "", actor: str = "user", authority: str = "") -> None:
        def _apply(state):
            if state is not None:
                retire_goal(state, reason, actor, authority)
        self._mutate_current(_apply, discard_corrupt=True)
        if self._state is not None:
            self._cleared_instance = self._state.created_at
        self._state = None
        self._unreadable = None

    # --- /goal wait barrier -------------------------------------------

    def _park(self, reason: str, **barrier) -> GoalState:
        self._require_active()

        def _apply(state):
            if state is None or state.status != "active":
                raise RuntimeError("no active goal to park")
            # Re-parking is not progress: keep the last notice key so an unchanged judge WAIT
            # remains silent, while clearing barrier fields before applying the new target.
            state.clear_wait(preserve_notice_key=True)
            for k, v in barrier.items():
                setattr(state, k, v)
            if goal_autonomy_enabled() and (state.waiting_on_pid or state.waiting_on_session):
                state.waiting_until = time.time() + self._autonomy_wait_seconds()
            if state.waiting_on_pid is not None:
                state.waiting_on_pid_live_at_park = _pid_alive(state.waiting_on_pid)
            if state.waiting_on_session is not None:
                state.waiting_on_session_live_at_park = _session_waiting(state.waiting_on_session)
            state.waiting_reason = (reason or "").strip() or None
            state.waiting_since = state.last_wake_control_at = time.time()
            # A live barrier's first recheck is derived from waiting_since below rather than
            # persisted here.  The three goal surfaces can park the same state in separate
            # calls, so storing a wall-clock value at park time makes their state snapshots
            # differ even though the durable behavior is identical.
            return state
        return self._mutate_current(_apply)

    @snapshot_control
    def wait_on(self, pid: int, reason: str = "") -> GoalState:
        """Park the goal loop until a background PID exits (no turn burned, no judge call). For a
        process with a watch/notify trigger prefer ``wait_on_session``. Requires an active goal."""
        self._require_active()
        pid = int(pid)
        if pid <= 0:
            raise ValueError("pid must be a positive integer")
        if not _pid_alive(pid):
            raise ValueError("pid is not alive on this host")
        return self._park(reason, waiting_on_pid=pid)

    @snapshot_control
    def wait_on_session(self, session_id: str, reason: str = "") -> GoalState:
        """Park on a process_registry session's OWN trigger: exit OR ``watch_patterns`` match. The
        right barrier for a long-lived watcher/poller that signals mid-run and may never exit."""
        self._require_active()
        session_id = str(session_id or "").strip()
        if not session_id:
            raise ValueError("session_id must be a non-empty string")
        return self._park(reason, waiting_on_session=session_id)

    @snapshot_control
    def wait_for_seconds(
        self, seconds: int, reason: str = "", *, on_delegations: int = 0, explicit: bool = True,
    ) -> GoalState:
        """Park until ``seconds`` from now (backoff/cooldown waits with no process to track). With
        ``on_delegations`` the wait is FOR those live delegation batches: it also lifts as soon as
        fewer are live (a batch result came back), so the loop re-judges with the result in hand
        instead of sleeping out a 20-minute timer (independent review: results arrived with 1,199 s
        left on the timer and nothing re-judged)."""
        self._require_active()
        seconds = int(seconds)
        if seconds <= 0:
            raise ValueError("seconds must be a positive integer")
        return self._park(
            reason, waiting_until=time.time() + seconds,
            waiting_on_delegations=max(0, int(on_delegations)), waiting_seconds=seconds,
            waiting_explicit=bool(explicit) and not on_delegations,
        )

    @snapshot_control
    def mark_automatic_continuation_dispatched(
        self, dispatched_at: Optional[float] = None, *,
        expected_instance: Optional[float] = None,
        expected_fingerprint: Optional[str] = None,
    ) -> bool:
        """Stamp an accepted idle-watcher continuation when its admission is accepted.

        The post-turn evaluator stamps continuations it decides to emit, but the lifted-barrier
        watcher dispatches before that evaluator runs. Recording the admission here makes that wake
        the automatic-chain anchor too. Expected identity fields prevent a stale wake from pacing a
        replacement goal, and a compressed successor is followed only when it carries the same goal
        instance."""
        stamp = time.time() if dispatched_at is None else float(dispatched_at)
        expected_created_at = None if expected_instance is None else float(expected_instance)

        def _apply(state):
            if state is None or state.status != "active":
                return False
            if expected_created_at is not None and state.created_at != expected_created_at:
                return False
            if expected_fingerprint is not None:
                from hermes_cli.session_controls import _definition_fingerprint
                if _definition_fingerprint("goal", state.to_json()) != expected_fingerprint:
                    return False
            state.last_automatic_continuation_at = max(
                float(state.last_automatic_continuation_at or 0.0), stamp,
            )
            return True

        marked = self._mutate_current(_apply)
        if marked or expected_created_at is None:
            return bool(marked)

        # Compression can archive the original row after admission but before this mutation. Follow
        # the validated successor and preserve the same instance fence instead of stamping a stale
        # parent or an unrelated replacement.
        from hermes_cli.session_controls import migrated_successor
        successor = migrated_successor("goal", self.session_id or "")
        moved = load_goal(successor) if successor else None
        if moved is None or moved.created_at != expected_created_at:
            return False
        self.session_id = successor
        return self.mark_automatic_continuation_dispatched(
            dispatched_at=stamp, expected_instance=expected_created_at,
            expected_fingerprint=expected_fingerprint,
        )

    @snapshot_control
    def clear_lifted_wait(self, waiting_since: float) -> bool:
        """Clear the barrier an idle surface just resumed, only if it is still that same wait
        (matched by ``waiting_since`` on the durable row). The resumed turn may already have finished
        and parked again; a blind ``stop_waiting`` would erase that newer barrier.

        Compression can migrate the goal between the barrier check and admission; admission then
        rebinds the continuation to the successor, so the wait it lifted lives there too."""
        cleared, current = clear_goal_wait_if_since(self.session_id, waiting_since)
        if not cleared and current is not None and current.status == "cleared":
            from hermes_cli.session_controls import migrated_successor

            successor = migrated_successor("goal", self.session_id or "", {"status": "cleared"})
            moved = load_goal(successor) if successor else None
            if moved is not None and moved.created_at == current.created_at:
                self.session_id = successor
                cleared, current = clear_goal_wait_if_since(successor, waiting_since)
        if current is not None:
            self._state = current
        return cleared

    def is_parked(self) -> bool:
        """True when an active goal carries a wait barrier, whether or not it still holds."""
        s = self._state
        return bool(s is not None and s.status == "active" and (
            s.waiting_on_pid is not None or s.waiting_on_session is not None or getattr(s, "waiting_on_user_message", False) or s.waiting_until))

    def automatic_continuation_floor_remaining(self) -> float:
        """Return the remaining automatic-chain floor for a possible idle-watcher wake."""
        state = self._state
        if state is None or state.status != "active":
            return 0.0
        previous = float(state.last_automatic_continuation_at or 0.0)
        if previous <= 0:
            return 0.0
        floor = max(float(self.min_continuation_gap_seconds), float(DEFAULT_MIN_CONTINUATION_GAP_SECONDS))
        return max(0.0, floor - (time.time() - previous))

    def _barrier_holds(self) -> bool:
        """Pure check: True iff a barrier is set AND not yet satisfied (never mutates state)."""
        s = self._state
        if s is None:
            return False
        if self._autonomy_timer_elapsed():
            return False
        if s.waiting_on_session is not None:
            still = _session_waiting(s.waiting_on_session)
        elif s.waiting_on_pid is not None:
            still = _pid_alive(s.waiting_on_pid)
        elif s.waiting_on_user_message:
            return True
        elif s.waiting_until:
            still = time.time() < s.waiting_until
            if still and s.waiting_on_delegations > 0:
                # Set because of live delegations: lift the moment one of them returned.
                live = count_active_delegations(self.session_id)
                if live < s.waiting_on_delegations:
                    still = False
        else:
            return False
        return still

    def _stage_live_barrier(self) -> tuple[bool, Optional[str], Optional[str]]:
        s = self._state
        if s is None or s.status != "active" or not s.waiting_since:
            return False, None, None
        if self._autonomy_timer_elapsed():
            s.clear_wait(preserve_notice_key=True)
            return False, None, None
        if s.waiting_on_session is not None:
            still = _session_waiting(s.waiting_on_session)
        elif s.waiting_on_pid is not None:
            still = _pid_alive(s.waiting_on_pid)
        else:
            return False, None, None
        if not still:
            s.clear_wait(preserve_notice_key=True)
            return False, None, None
        return True, None, None

    def is_waiting(self) -> bool:
        """True iff a barrier is set AND not yet satisfied; never mutates durable state."""
        s = self._state
        if s is None or not (s.waiting_on_pid is not None or s.waiting_on_session is not None or getattr(s, "waiting_on_user_message", False) or s.waiting_until):
            return False
        return self._barrier_holds()

    def lifted_barrier_prompt(self) -> Optional[str]:
        """Pure prompt check for a parked goal whose barrier has lifted.

        Live pid/session barriers are checked only for their actual target status; they
        have no hidden age ceiling or re-arm state.
        """
        if not self.is_parked():
            return None
        if self._barrier_holds():
            return None
        # A timed wait requested by a user or external event may be shorter than the automatic
        # continuation floor. Keep the expired timer quiet until that floor elapses; pid/session
        # lifts and delegation completions remain immediate event wakes.
        state = self._state
        if state is not None and state.waiting_until \
                and state.waiting_on_pid is None and state.waiting_on_session is None \
                and not state.waiting_on_user_message:
            if state.waiting_on_delegations:
                # A delegation completion is an event wake, but timer expiry while the same batch
                # remains live is still an automatic continuation and must obey the floor.
                delegation_count = count_active_delegations(self.session_id)
                if delegation_count >= state.waiting_on_delegations \
                        and self.automatic_continuation_floor_remaining() > 0:
                    return None
            elif self.automatic_continuation_floor_remaining() > 0:
                return None
        if state is not None and state.waiting_on_session \
                and state.waiting_on_session_live_at_park is not True \
                and self.automatic_continuation_floor_remaining() > 0:
            return None
        if state is not None and state.waiting_on_pid \
                and state.waiting_on_pid_live_at_park is not True \
                and self.automatic_continuation_floor_remaining() > 0:
            return None
        if self._state.waiting_on_session and _completion_notice_pending(self._state.waiting_on_session):
            return None
        prompt = self.next_continuation_prompt()
        if not prompt:
            return None
        note = _barrier_lift_note(self._state)
        # A barrier-lift note describes the target outcome directly; avoid adding the generic
        # release-recheck wording when the wake also carries a diagnostic note.
        if note:
            prompt = prompt.replace(_UNCHANGED_AUTONOMOUS_RECHECK_RULE, "")
        return f"{prompt}\n\n{note}" if note else prompt

    # --- the main entry point called after every turn -----------------

    def _wait_notice_key(self, state: GoalState) -> str:
        """Stable identity for the current wait barrier, excluding elapsed presentation text."""
        reason = state.waiting_reason or ""
        if state.waiting_on_session is not None:
            target = f"session:{state.waiting_on_session}"
        elif state.waiting_on_pid is not None:
            target = f"pid:{state.waiting_on_pid}"
        elif state.waiting_on_user_message:
            target = "user-message"
        elif state.waiting_on_delegations:
            target = "delegations"
        else:
            target = "timed"
        return f"{target}|reason:{reason}"

    @staticmethod
    def _waiting_target(state: GoalState) -> str:
        if state.waiting_on_session is not None:
            return f"session {state.waiting_on_session}"
        if state.waiting_on_pid is not None:
            return f"pid {state.waiting_on_pid}"
        if state.waiting_on_user_message:
            return "your next message"
        return f"{max(0, int(state.waiting_until - time.time()))}s remaining"

    def _wait_notice_decision(
        self, state: GoalState, *, verdict: str, message: str, notify: bool = True,
    ) -> dict[str, Any]:
        key = self._wait_notice_key(state)
        if not notify or state.last_wait_notice_key == key:
            message = ""
        else:
            state.last_wait_notice_key = key
            self._save()
        return _decision("active", False, None, verdict, state.waiting_reason or self._waiting_target(state), message)

    def _waiting_decision(self, state: GoalState, *, notice: Optional[str] = None) -> dict[str, Any]:
        tgt = self._waiting_target(state)
        reason = state.waiting_reason or tgt
        if notice is None:
            notice = getattr(self, "_last_live_barrier_notice", None)
            self._last_live_barrier_notice = None
        if notice:
            # Age notices are a separate delivery domain from the initial parked notice. They
            # must reach the user even when the parked barrier key was already announced.
            return _decision("active", False, None, "waiting", reason, notice)
        return self._wait_notice_decision(
            state, verdict="waiting",
            message=f"⏳ Goal parked — waiting on {tgt}: {reason}",
        )

    def _apply_wait_directive(self, *args, **kwargs):
        prior = getattr(self, "_staging_internal", False)
        self._staging_internal = True
        try:
            return self._apply_wait_directive_impl(*args, **kwargs)
        finally:
            self._staging_internal = prior

    def _apply_wait_directive_impl(
        self, wait_directive: dict[str, Any], reason: str, *, active_delegations: int = 0,
        automatic: bool = False, min_seconds: int = 0,
    ) -> Optional[dict[str, Any]]:
        """Judge said WAIT: set the barrier and park. The counted turn stands (the judge ran) but no
        continuation fires; the loop resumes once the barrier clears. ``None`` = the barrier is
        unobservable here, so the caller continues instead."""
        state = self._require_active()
        if goal_autonomy_enabled() and wait_directive.get("user_message"):
            wait_directive = {"seconds": self._autonomy_wait_seconds()}
        if wait_directive.get("session_id"):
            tgt = f"session {self.wait_on_session(str(wait_directive['session_id']), reason=reason).waiting_on_session}"
        elif wait_directive.get("pid"):
            pid = int(wait_directive["pid"])
            try:
                tgt = f"pid {self.wait_on(pid, reason=reason).waiting_on_pid}"
            except ValueError:
                # A remote or already-exited pid is a barrier this host can never observe lifting
                # (#110826): the judge sees the same pid next turn and would re-park forever.
                # Catching wait_on's own liveness check (rather than probing first) closes the
                # window where the pid exits between a pre-check and the park. Treat it as stale
                # state, not a fresh event, and use the same automatic floor as other stale waits.
                floor = max(float(self.min_continuation_gap_seconds), float(DEFAULT_MIN_CONTINUATION_GAP_SECONDS))
                previous = float(state.last_automatic_continuation_at or 0.0)
                remaining = floor - (time.time() - previous) if previous else floor
                seconds = max(1, math.ceil(remaining))
                logger.info("goal judge: wait_on_pid %s is not alive on this host; using %ss floor wait", pid, seconds)
                self.wait_for_seconds(seconds, reason=_MIN_CONTINUATION_GAP_REASON, explicit=False)
                tgt = f"pid {pid} (stale; {seconds}s floor)"
        elif wait_directive.get("until"):
            raw_until = wait_directive["until"]
            until = _parse_wait_until(raw_until) if isinstance(raw_until, str) else float(raw_until)
            if until is None or until <= time.time():
                return None
            until = min(until, time.time() + _MAX_TIMED_WAIT_S)
            self._park(reason, waiting_until=until, waiting_seconds=max(0, int(until - time.time())),
                      waiting_explicit=True)
            tgt = datetime.fromtimestamp(until, tz=UTC).isoformat()
        elif wait_directive.get("user_message"):
            self._park(reason, waiting_on_user_message=True)
            tgt = "your next message"
        else:
            requested = max(1, int(wait_directive["seconds"]))
            level = min(max(0, state.backoff_level), len(_NO_PROGRESS_BACKOFF_S) - 1)
            if automatic:
                requested = max(requested, _NO_PROGRESS_BACKOFF_S[level])
                state.backoff_level = min(level + 1, len(_NO_PROGRESS_BACKOFF_S) - 1)
            delegation_floor = 10 * 60 if active_delegations else 0
            seconds = min(max(requested, delegation_floor, min_seconds), _MAX_TIMED_WAIT_S)
            self.wait_for_seconds(seconds, reason=reason, on_delegations=active_delegations, explicit=False)
            tgt = f"{seconds}s"
        return self._wait_notice_decision(
            state, verdict="wait",
            message=f"⏳ Goal parked (judge) — waiting on {tgt}: {reason}",
        )

    def _no_progress_wait(self, *args, **kwargs):
        prior = getattr(self, "_staging_internal", False)
        self._staging_internal = True
        try:
            return self._no_progress_wait_impl(*args, **kwargs)
        finally:
            self._staging_internal = prior

    def _no_progress_wait_impl(
        self, state: GoalState, reason: str, *, active_delegations: int = 0, min_seconds: int = 0,
    ) -> dict[str, Any]:
        """Park after an automatic no-progress turn as a quiet, durable backoff."""
        level = min(max(0, state.backoff_level), len(_NO_PROGRESS_BACKOFF_S) - 1)
        state.backoff_level = min(level + 1, len(_NO_PROGRESS_BACKOFF_S) - 1)
        seconds = max(_NO_PROGRESS_BACKOFF_S[level], min_seconds)
        self.wait_for_seconds(seconds, reason=reason, on_delegations=active_delegations, explicit=False)
        return self._wait_notice_decision(
            state, verdict="wait",
            message="",
        )

    def _delegation_no_progress_wait(self, *args, **kwargs):
        prior = getattr(self, "_staging_internal", False)
        self._staging_internal = True
        try:
            return self._delegation_no_progress_wait_impl(*args, **kwargs)
        finally:
            self._staging_internal = prior

    def _delegation_no_progress_wait_impl(
        self, state: GoalState, reason: str, active_delegations: int, *, min_seconds: int = 0,
    ) -> dict[str, Any]:
        """Park immediately when live delegations leave an automatic turn with no action."""
        level = min(max(0, state.backoff_level), len(_NO_PROGRESS_BACKOFF_S) - 1)
        seconds = max(10 * 60, _NO_PROGRESS_BACKOFF_S[level], min_seconds)
        state.backoff_level = min(level + 1, len(_NO_PROGRESS_BACKOFF_S) - 1)
        self.wait_for_seconds(seconds, reason=reason, on_delegations=active_delegations, explicit=False)
        return self._wait_notice_decision(
            state, verdict="wait",
            message=f"⏳ Goal parked — waiting for {active_delegations} active delegation(s): {reason}",
        )

    def _budget_pause(self, state: GoalState, verdict: str, reason: str, note: str = "") -> dict[str, Any]:
        if goal_autonomy_enabled():
            return self._autonomy_budget_checkpoint(state, reason)
        return self._pause_decision(
            f"{BUDGET_PAUSE_PREFIX} ({_goal_budget_label(state.turns_used, state.max_turns)})", verdict, reason,
            f"⏸ Goal paused — {_goal_budget_label(state.turns_used, state.max_turns)} turns used{note}. "
            f"Use /goal continue for {state.max_turns} more turns (or /goal continue <N>), or /goal clear to stop.",
        )

    def start_blocker_verify(self) -> dict[str, Any]:
        """A due idle re-check: one short goal turn (on the goal's budget) in which the agent verifies the
        blocker with its tools and does nothing else; ``check_blocker`` judges that turn's report. The
        turn's deadline is the next check time: a verify turn still pending then never reported (failed,
        interrupted, or a restart lost it) and counts as a failed check."""
        state = self._state
        if state is None or not self.blocker_check_due():
            return _decision(state.status if state else None, False, None, "inactive", "no blocker check due", "")
        blocker = (state.paused_reason or "")[len(NEEDS_USER_PAUSE_PREFIX):]
        if state.blocker_verify_pending:
            return self._blocker_miss(state, blocker, "the verify turn never reported")
        if state.max_turns > 0 and state.turns_used >= state.max_turns:
            return self._budget_pause(state, "needs_user", "no turn left to check the blocker")
        state.blocker_verify_pending = True
        state.next_blocker_check_at = time.time() + BLOCKER_RECHECK_DELAYS[state.blocker_checks]
        self._save()
        return _decision("paused", True, BLOCKER_VERIFY_PROMPT_TEMPLATE.format(goal=state.goal, blocker=blocker),
                         "verify", blocker,
                         f"⟳ Checking whether the blocker is cleared ({state.blocker_checks + 1}/{MAX_BLOCKER_CHECKS})…")

    def abandon_blocker_verify(self) -> dict[str, Any]:
        """The queued verify turn failed, was interrupted or answered nothing: a failed check, and the
        next one is scheduled (or the goal holds) without waiting for the turn's deadline."""
        state = self._state
        if state is None or not (self.awaiting_user() and state.blocker_verify_pending):
            return _decision(state.status if state else None, False, None, "inactive", "no verify turn pending", "")
        state.blocker_verify_pending = False
        return self._blocker_miss(state, (state.paused_reason or "")[len(NEEDS_USER_PAUSE_PREFIX):],
                                  "the verify turn did not finish")

    def _blocker_miss(self, state: GoalState, blocker: str, reason: str) -> dict[str, Any]:
        """One counted failed check: the next is scheduled, or the last turns the pause into a plain hold."""
        state.blocker_verify_pending = False
        state.blocker_checks += 1
        if state.blocker_checks >= MAX_BLOCKER_CHECKS:
            state.next_blocker_check_at = 0.0
            return self._pause_decision(
                f"still blocked after {state.blocker_checks} checks: {blocker}", "needs_user", reason,
                f"⏸ Still waiting on you after {state.blocker_checks} checks — the goal holds until /goal resume.")
        state.next_blocker_check_at = time.time() + BLOCKER_RECHECK_DELAYS[state.blocker_checks]
        self._save()
        return _decision("paused", False, None, "needs_user", reason, "")

    def check_blocker(self, last_response: str = "", *, count_miss: bool = True) -> dict[str, Any]:
        """One judge call on a needs-user pause, over a verify turn's report or the user's latest reply.
        Cleared resumes the goal (budget kept, as /goal resume without the reset). A verify turn's miss
        counts toward MAX_BLOCKER_CHECKS; a reply's only with ``count_miss`` (surfaces with no idle verify
        turns). The result applies only if the stored goal is still this pause: another writer that
        paused, resumed, cleared or replaced it while the judge ran wins."""
        state = self._state
        if state is None or not self.awaiting_user():
            return _decision(state.status if state else None, False, None, "inactive", "not waiting on the user", "")
        snapshot = (state.created_at, state.goal, state.status, state.paused_reason)
        blocker = (state.paused_reason or "")[len(NEEDS_USER_PAUSE_PREFIX):]
        verify = state.blocker_verify_pending
        if verify:
            evidence = f"The agent checked the blocker with its tools and reported:\n{last_response}"
        else:
            user = last_user_message_from_db(self.session_id)
            if isinstance(user, list):
                user = " ".join(str(b.get("text", "")) for b in user if isinstance(b, dict))
            evidence = (f"User's latest message:\n{_truncate(str(user or ''), 2000)}\n\n"
                        f"Agent's latest response:\n{last_response}")
        # The goal judge itself: is "the blocker is cleared" DONE by this evidence?
        verdict, reason, *_ = judge_goal(
            f"The user has done or answered what this goal was waiting on: {blocker}\n(Goal: {state.goal})", evidence)
        current = load_goal(self.session_id)
        if current is None or (current.created_at, current.goal, current.status, current.paused_reason) != snapshot:
            self._state, self.superseded = current, True
            return _decision(current.status if current else None, False, None, "superseded",
                             "the goal changed while its blocker was checked", "")
        with self.unless_replaced():
            return self._apply_blocker_verdict(state, blocker, verdict, reason, verify=verify, count_miss=count_miss)

    def _apply_blocker_verdict(self, state: GoalState, blocker: str, verdict: str, reason: str, *,
                               verify: bool, count_miss: bool) -> dict[str, Any]:
        state.last_reason = reason
        if verify:
            state.blocker_verify_pending = False
            state.turns_used, state.last_turn_at = state.turns_used + 1, time.time()
        if verdict == "done":
            self.resume(reset_budget=False, user_override=False)
            if self.superseded:
                return _decision(None, False, None, "superseded", "the goal changed while its blocker was checked", "")
            if state.max_turns > 0 and state.turns_used >= state.max_turns:
                # The verify turn spent the last turn: cleared, but no budget left to carry on.
                return self._budget_pause(state, "cleared", reason, " (blocker cleared)")
            return _decision("active", True, self.next_continuation_prompt(), "cleared", reason,
                             "▶ Blocker cleared, resuming the goal.")
        if verify or count_miss:
            return self._blocker_miss(state, blocker, reason)
        self._save()
        return _decision("paused", False, None, "needs_user", reason, "")

    def evaluate_after_turn(
        self, last_response: str, *, user_initiated: bool = True,
        external_event: bool = False,
        notice_event: bool = False,
        turn_started_at: Optional[float] = None,
        background_processes: Optional[list[dict[str, Any]]] = None,
        active_delegations: int = 0, count_reply_misses: bool = True,
        evidence_session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Evaluate an isolated snapshot and atomically commit against its durable state.

        ``external_event`` marks a watched-process/delegation notification. These
        events are allowed to pierce a timed continuation gap because they carry
        new evidence; ordinary continuation-only turns are throttled. A wait armed
        during this turn survives its own input when ``turn_started_at`` is supplied.
        """
        from hermes_cli.goals_evaluation import evaluate_goal_snapshot
        decision = evaluate_goal_snapshot(
            self, last_response, user_initiated=user_initiated, external_event=external_event, notice_event=notice_event,
            background_processes=background_processes, active_delegations=active_delegations,
            evidence_session_id=evidence_session_id, turn_started_at=turn_started_at,
            count_reply_misses=count_reply_misses,
        )

        # The snapshot commit already fences all concurrent edits, including replacements.
        self.superseded = decision.get("verdict") == "interrupted"
        return decision

    def _wait_before_judging(
        self, state: GoalState, *, turn_started_at: Optional[float], external_event: bool,
        notice_event: bool, user_initiated: bool,
    ) -> Optional[dict[str, Any]]:
        """Settle an older wait or return the decision that keeps the goal parked."""
        # Only input newer than the wait may pierce it. The agent can park again in
        # response to that input, so the current turn must not undo its own wait.
        # A timed wait is a real deadline, not the automatic no-progress backoff.  A typed
        # message still gets its own normal response, but it must not turn the wait into an
        # immediate goal continuation.  Otherwise every message while a goal is parked adds a
        # second delay and the scheduled wake is no longer the single owner of the next turn.
        # Kanban notices (``notice_event``) get their own reply too, but the explicit
        # deadline still owns the next continuation. Process, delegation, cron and relay
        # deliveries still pierce.  Live process/session barriers keep their
        # older behavior because the message or event can be the evidence they needed.
        timed_wait_active = bool(
            state.waiting_explicit and state.waiting_until and state.waiting_until > time.time()
        )
        newer_than_wait = turn_started_at is None or state.waiting_since < turn_started_at
        pierce_wait = newer_than_wait and (
            (external_event and not (timed_wait_active and notice_event))
            or (user_initiated and not timed_wait_active)
        )
        if state.waiting_on_pid is not None or state.waiting_on_session is not None or getattr(state, "waiting_on_user_message", False):
            holds, age_notice, pause_reason = self._stage_live_barrier()
            # A real user message or delivered external event is fresh evidence: it pierces
            # every older wait kind. Synthetic continuation wakes do not.
            if pierce_wait:
                state.clear_wait(preserve_notice_key=True)
                holds, age_notice, pause_reason = False, None, None
            elif getattr(state, "waiting_on_user_message", False):
                return self._waiting_decision(state)
            if pause_reason:
                return _decision("paused", False, None, "blocked", pause_reason,
                                 f"⏸ Goal paused — blocker: {pause_reason}. Use /goal resume after checking the target.")
            if holds:
                return self._waiting_decision(state, notice=age_notice)
        elif state.waiting_until:
            if self._barrier_holds():
                # A real user message or delivered external event is fresh evidence and re-judges
                # an older waiting goal immediately, never a wait armed during this turn.
                if pierce_wait:
                    state.clear_wait(preserve_notice_key=True)
                else:
                    return self._waiting_decision(state)
            else:
                state.clear_wait(preserve_notice_key=True)

        return None

    def _gate_decision_after_turn(
        self, state: GoalState, *, gap_floor: float, user_initiated: bool, external_event: bool,
    ) -> Optional[dict[str, Any]]:
        """Apply the turn budget and pacing floor to a failed quality gate."""
        # Gates run BEFORE the judge: a failing gate is deterministic evidence the goal is not done,
        # so the judge is skipped and the gate's output drives the next turn (same turn budget).
        gate_decision = self._check_gates()
        if gate_decision is not None:
            if gate_decision.get("should_continue") and state.max_turns > 0 and state.turns_used >= state.max_turns:
                return self._budget_pause(state, "gate_failed", gate_decision.get("reason", ""), note=" (a quality gate is still failing)")
            if gate_decision.get("should_continue"):
                if not user_initiated and not external_event:
                    previous = float(state.last_automatic_continuation_at or 0.0)
                    remaining = gap_floor - (time.time() - previous) if previous else 0.0
                    if remaining > 0:
                        self.wait_for_seconds(max(1, math.ceil(remaining)), reason=_MIN_CONTINUATION_GAP_REASON, explicit=False)
                        return self._wait_notice_decision(state, verdict="waiting", message="", notify=False)
                state.last_automatic_continuation_at = time.time()
                self._save()
            return gate_decision
        return None

    def _evaluate_after_turn(
        self, last_response: str, *, user_initiated: bool = True,
        external_event: bool = False,
        notice_event: bool = False,
        turn_started_at: Optional[float] = None,
        background_processes: Optional[list[dict[str, Any]]] = None,
        active_delegations: int = 0, count_reply_misses: bool = True,
        evidence_session_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Run gates + judge and update state. Return a decision dict (``status``, ``should_continue``,
        ``continuation_prompt``, ``verdict``, ``reason``, ``message``). Both real user prompts and our
        own continuations increment ``turns_used`` — both consume model budget.

        ``evidence_session_id`` names the transcript whose tool results feed the judge's evidence
        ledger when it differs from the goal's key (the TUI keys goals by session key)."""
        state = self._state
        if self.awaiting_user():
            # A reply (or a queued verify turn) is a blocker check; ``count_reply_misses`` is False on a
            # surface whose idle verify turns are the automatic checks.
            return self.check_blocker(last_response, count_miss=count_reply_misses)
        if state is None or not self.is_active():
            return _decision(state.status if state else None, False, None, "inactive", "no active goal", "")

        # A real break in silence resets the no-progress ladder. Discover the current
        # turn's evidence before any wait or gate return so an actionable result can reset it
        # even when this evaluator does not reach the judge.
        silent = is_intentional_silence_response(last_response)
        silent_automatic = not user_initiated and silent
        previous_turn_at = state.last_turn_at
        evidence = collect_goal_evidence(evidence_session_id or self.session_id, since=state.created_at, max_entries=None)
        turn_evidence = _evidence_for_turn(evidence, previous_turn_at)
        evidence_scan_truncated_for_turn = _evidence_scan_truncated_for_turn(evidence, previous_turn_at)
        new_eligible_non_read_only = (
            evidence_scan_truncated_for_turn or not _evidence_only_read_only_status(turn_evidence)
        )
        wait = self._wait_before_judging(
            state, turn_started_at=turn_started_at, external_event=external_event,
            notice_event=notice_event, user_initiated=user_initiated,
        )
        if wait is not None:
            return wait

        state.turns_used += 1
        state.last_turn_at = time.time()
        state.consecutive_continuation_failures = 0  # this turn produced a response
        if self._autonomy_budget_exhausted(state):
            return self._autonomy_budget_checkpoint(state, "turn pacing checkpoint reached")
        gap_floor = max(float(self.min_continuation_gap_seconds), float(DEFAULT_MIN_CONTINUATION_GAP_SECONDS))

        gate_decision = self._gate_decision_after_turn(
            state, gap_floor=gap_floor, user_initiated=user_initiated, external_event=external_event,
        )
        if gate_decision is not None:
            return gate_decision

        # Keep the judge-facing ledger bounded even though progress classification needs the
        # complete current-turn slice. A bounded scan that omitted rows fails closed below.
        evidence = evidence[-_EVIDENCE_MAX_ENTRIES:]
        # Gates that just passed are deterministic evidence too, but their timestamp is a
        # presentation detail and must not affect no-progress identity.
        now = time.time()
        evidence += acted_tools_row(turn_evidence, now)
        evidence += [
            {"tool": "quality gate", "call": f"$ {g.command}", "timestamp": now,
             "output": f"exit {g.last_exit_code} (passed)\n{_tail((g.last_output_tail or '').strip(), _EVIDENCE_OUTPUT_CHARS)}".strip()}
            for g in state.gates
        ]
        visible_report = (last_visible_report(evidence_session_id or self.session_id, since=state.created_at)
                          if silent_automatic else "")
        citations = resolve_cited_evidence(evidence_session_id or self.session_id, visible_report or last_response,
                                           since=state.created_at)
        progress_fingerprint = _goal_progress_fingerprint(turn_evidence)
        new_progress = bool(progress_fingerprint and progress_fingerprint != state.last_progress_fingerprint)
        # A bare silence marker is an explicit quiet repeat from a gateway-authored continuation.
        # It still reaches the judge: recorded evidence, not visible prose, is authoritative for completion.
        verdict, reason, parse_failed, wait_directive, transport_failed = judge_goal(
            state.goal, last_response, subgoals=state.subgoals or None, background_processes=background_processes,
            contract=state.contract if state.has_contract() else None, active_delegations=active_delegations,
            evidence=evidence or None, citations=citations,
            last_visible_report=visible_report,
            resume_override=state.resume_override_reasons(),
            user_messages_block=_render_user_messages_block(self.session_id, state.created_at),
        )
        # Track attempts before early returns so successes reset the outage; parse failures stay silent.
        outage_notice = "" if parse_failed else _judge_outage_notice(failed=bool(transport_failed))

        verdict, reason, wait_directive = autonomous_verdict(
            state, verdict, reason, wait_directive, evidence=turn_evidence)
        state.last_verdict = verdict
        state.last_reason = reason
        if verdict == "continue" and not silent_automatic:
            state.last_wait_notice_key = None
        if progress_fingerprint:
            state.last_progress_fingerprint = progress_fingerprint
        if user_initiated or external_event:
            state.consecutive_no_progress = 0
            state.backoff_level = 0
        # An automatic turn makes progress only with new, actionable tool evidence the judge could
        # assess. Read-only status checks, a repeated evidence fingerprint, or a judge that could not
        # answer all count as no progress, so the turn backs off on the shared ladder.
        automatic_read_only = not user_initiated and not external_event and (
            not new_eligible_non_read_only
            or not (new_progress or evidence_scan_truncated_for_turn)
            or bool(transport_failed) or bool(parse_failed)
        )
        if automatic_read_only:
            # WAIT and CONTINUE share one durable no-progress streak. Changing status output,
            # judge wording, and a repeated parked turn are not actionable progress.
            state.consecutive_no_progress += 1
        else:
            state.consecutive_no_progress = 0
            state.backoff_level = 0
        # Judge failure counters are diagnostics only; neither kind pauses a goal.
        state.consecutive_parse_failures = state.consecutive_parse_failures + 1 if parse_failed else 0
        state.consecutive_transport_failures = state.consecutive_transport_failures + 1 if transport_failed else 0

        # Automatic no-progress waits already provide the sole pacing ladder. Fresh evidence
        # bypasses it by resetting backoff_level above; the hard floor still applies to the
        # resulting continuation.
        if verdict == "wait" and wait_directive:
            parked = self._apply_wait_directive(
                wait_directive, reason, active_delegations=active_delegations,
                automatic=not user_initiated and not external_event,
                min_seconds=(gap_floor if not user_initiated and not external_event else 0),
            )
            if parked is not None:
                return parked

        # BLOCKED / NEEDS_USER are NOT done: pause with the judge's reason instead of burning turns or
        # waving the goal through (#100954). Only a needs-user pause re-checks its blocker by itself.
        if verdict == "needs_user":
            state.blocker_verify_pending = False
            state.blocker_checks, state.next_blocker_check_at = 0, time.time() + BLOCKER_RECHECK_DELAYS[0]
            return self._pause_decision(
                f"{NEEDS_USER_PAUSE_PREFIX}{reason}", verdict, reason,
                f"⏸ Goal waiting on you — paused: {reason} Reply once it's done and I'll check and resume, "
                "or /goal resume.",
            )
        if verdict == "blocked":
            from hermes_cli.goals_evaluation import blocked_goal_decision
            return blocked_goal_decision(self, reason)

        if verdict == "done":
            return self._finish_judged_goal(reason)

        def _with_outage(decision: dict[str, Any]) -> dict[str, Any]:
            if outage_notice and decision.get("status") == "active":
                decision["message"] = outage_notice
            return decision

        # Every automatic no-progress CONTINUE parks on the shared quiet ladder immediately. The
        # per-goal floor below also covers fresh-but-routine automatic evidence; visible silence
        # remains eligible for evidence-based completion on a silent recheck.
        if verdict == "continue" and automatic_read_only:
            return _with_outage(self._no_progress_wait(
                state, reason, active_delegations=active_delegations, min_seconds=gap_floor))

        # Fresh evidence does not make a goal exempt from the per-goal automatic-chain floor.
        # User messages and trusted external events remain immediate wake sources, but the
        # continuation they produce becomes the next automatic-chain anchor.
        if verdict == "continue" and not user_initiated and not external_event:
            previous = float(state.last_automatic_continuation_at or 0.0)
            remaining = gap_floor - (time.time() - previous) if previous else 0.0
            if remaining > 0:
                self.wait_for_seconds(max(1, math.ceil(remaining)), reason=_MIN_CONTINUATION_GAP_REASON, explicit=False)
                return _with_outage(self._wait_notice_decision(
                    state, verdict="waiting", message="", notify=False))

        if state.max_turns > 0 and state.turns_used >= state.max_turns:
            return self._budget_pause(state, "continue", reason)

        # Live delegation results are an explicit external wake source. If an automatic turn produced no
        # actionable evidence, use the same quiet ladder as every other no-progress turn.
        if verdict == "continue" and not user_initiated and active_delegations > 0 and (
            not new_progress or _evidence_only_read_only_status(turn_evidence)
        ):
            return _with_outage(self._delegation_no_progress_wait(
                state, reason, active_delegations, min_seconds=gap_floor))

        return self._record_continuation(state, reason, silent_automatic=silent_automatic,
                                         outage_notice=outage_notice, judge_failed=transport_failed or parse_failed)

    def _record_continuation(
        self, state: GoalState, reason: str, *, silent_automatic: bool, outage_notice: str, judge_failed: bool,
    ) -> dict[str, Any]:
        """Save the next automatic continuation and suppress duplicate notices."""
        reason_text = (reason or "").strip()
        # Reuse S1's durable notice identity so continuation and parked-state notices
        # remain coordinated across internal turns and gateway restarts.
        notice_key = f"continuation|reason:{reason_text}"
        if silent_automatic or state.last_continuation_notice_key == notice_key:
            notice = ""
        else:
            state.last_continuation_notice_key = notice_key
            notice = f"↻ Continuing toward goal ({_goal_budget_label(state.turns_used, state.max_turns)}): {reason}"
        if outage_notice:
            notice = outage_notice
        elif judge_failed:
            notice = ""
        state.last_automatic_continuation_at = time.time()
        self._save()
        return _decision(
            "active", True, self.next_continuation_prompt(), "continue", reason,
            notice,
        )

    def next_continuation_prompt(self) -> Optional[str]:
        s = self._state
        if not s or s.status != "active":
            return None
        return self._current_continuation_prompt(s)

    @staticmethod
    def _current_continuation_prompt(s: GoalState) -> str:
        if goal_autonomy_enabled():
            return AUTONOMY_CONTINUATION_TEMPLATE.format(
                goal=s.goal, contract_block=s.contract.render_block(), subgoals_block=s.render_subgoals_block())
        # Contract first (it carries the verification surface); subgoals fold in as extra criteria.
        if s.has_contract():
            contract_block = s.contract.render_block()
            if s.subgoals:
                contract_block = f"{contract_block}\n{_render_extra_criteria(s.subgoals)}"
            return CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE.format(goal=s.goal, contract_block=contract_block)
        if s.subgoals:
            return CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE.format(goal=s.goal, subgoals_block=s.render_subgoals_block())
        return CONTINUATION_PROMPT_TEMPLATE.format(goal=s.goal)

    def render_contract(self) -> str:
        """Public helper for the /goal show + /goal draft slash commands."""
        if self._state is None:
            return "(no active goal)"
        return self._state.contract.render_block() if self._state.has_contract() else (
            "(no completion contract — set one with /goal draft <objective> or inline field: value lines)")

__all__ = [
    "BLOCKED_VERDICTS",
    "CONTINUATION_PROMPT_TEMPLATE",
    "CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE",
    "CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE",
    "DEFAULT_JUDGE_TIMEOUT",
    "DEFAULT_MAX_TURNS",
    "DRAFT_CONTRACT_SYSTEM_PROMPT",
    "GOAL_ALREADY_SEEN_KICK",
    "JUDGE_USER_PROMPT_TEMPLATE",
    "JUDGE_USER_PROMPT_WITH_CONTRACT_TEMPLATE",
    "JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE",
    "GoalContract",
    "GoalGate",
    "GoalManager",
    "GoalState",
    "clear_goal",
    "count_active_delegations",
    "draft_contract",
    "gather_background_processes",
    "goal_kick_prompt",
    "judge_goal",
    "last_user_message_content",
    "last_user_message_from_db",
    "load_goal",
    "migrate_goal_to_session",
    "normalize_goal_max_turns",
    "parse_contract",
    "run_gate",
    "save_goal",
]
