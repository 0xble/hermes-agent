"""Optimistic goal evaluation, with no database lock held over gates or model calls."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any, Callable

from hermes_cli.lifecycle_snapshot import commit_and_publish_snapshot, snapshot_control

if TYPE_CHECKING:
    from hermes_cli.goals.manager import GoalManager, GoalState
    from hermes_state import SessionDB

logger = logging.getLogger(__name__)


def render_background_block(background_processes: list[dict[str, Any]] | None) -> str:
    """Render running background processes for the goal judge prompt."""
    from hermes_cli.goals.manager import JUDGE_BACKGROUND_BLOCK_TEMPLATE, _truncate

    lines: list[str] = []
    for process in background_processes or []:
        if not isinstance(process, dict) or process.get("status") == "exited" or not process.get("pid"):
            continue
        command = _truncate(str(process.get("command") or "").replace("\n", " ").strip(), 120)
        tail = _truncate(str(process.get("output_preview") or "").replace("\n", " ").strip(), 120)
        line = f"- pid {process['pid']}"
        if process.get("session_id"):
            line += f" / session {process['session_id']}"
        line += f": {command}"
        if process.get("uptime_seconds") is not None:
            line += f" (running {process['uptime_seconds']}s)"
        watch_patterns = process.get("watch_patterns")
        if watch_patterns:
            matched = " [already matched]" if process.get("watch_hit") else ""
            line += f" | watch_patterns={watch_patterns}{matched}"
        elif process.get("notify_on_complete"):
            line += " | notify_on_complete"
        if tail:
            line += f" | recent output: {tail}"
        lines.append(line)
    return JUDGE_BACKGROUND_BLOCK_TEMPLATE.format(background_lines="\n".join(lines)) if lines else ""


class GoalEvaluationConflict(Exception):
    """A command or another evaluator changed the state being judged."""


class GoalEvaluationPersistenceError(Exception):
    """The evaluator could not read or commit durable state."""


def _read_goal(session_id: str, db: SessionDB) -> GoalState | None:
    from hermes_cli.goals.manager import GoalState, _meta_key, goal_autonomy_enabled, load_goal

    try:
        if goal_autonomy_enabled():
            return load_goal(session_id, db=db)
        raw = db.state_meta.get(_meta_key(session_id))
        return GoalState.from_json(raw) if raw else None
    except Exception as exc:
        raise GoalEvaluationPersistenceError from exc


def _matches_evaluation(current: GoalState | None, expected: str) -> bool:
    # A reconnect may record spool receipts while the judge runs. Keep the lifecycle
    # token in the comparison so even a pause/resume back to equal values still wins.
    if current is None:
        return False
    if current.to_json() == expected:
        return True
    original = type(current).from_json(expected)
    return replace(current, handed_off_wakes=original.handed_off_wakes,
                   spent_retry_wake_at=original.spent_retry_wake_at).to_json() == expected


# Commands can use the same manager while the model decides. Only the caller
# performing that evaluation should compare against its starting snapshot.
_judged_goal: ContextVar[tuple[GoalManager, str] | None] = ContextVar("judged_goal", default=None)


def is_judging(manager: GoalManager) -> bool:
    judged = _judged_goal.get()
    return judged is not None and judged[0] is manager


@contextmanager
def judge_snapshot(manager: GoalManager):
    manager.superseded = False
    manager._edited_turn = None
    state = manager.state
    token = _judged_goal.set((manager, state.to_json()) if state is not None else None)
    try:
        yield
    finally:
        _judged_goal.reset(token)


def save_during_evaluation(manager: GoalManager) -> bool:
    """Handle an evaluator's save. Return False only for ordinary command writes."""
    snapshot = getattr(manager, "_evaluation_snapshot", None)
    if snapshot is not None:
        db, expected = snapshot
        assert_goal_snapshot(manager.session_id, expected, db)
        return True  # the evaluator publishes the result at its outer commit
    judged = _judged_goal.get()
    state = manager.state
    if judged is None or judged[0] is not manager or state is None:
        return False
    from hermes_cli.goals.manager import _get_session_db

    db = _get_session_db()
    if db is None:
        manager.superseded = True
        return True
    try:
        commit_goal_snapshot(manager.session_id, judged[1], state, db, evaluation=True)
    except GoalEvaluationConflict:
        manager.superseded = True
        manager._edited_turn = (judged[1], state)
        manager.refresh()
    else:
        _judged_goal.set((manager, state.to_json()))
    return True


def assert_goal_snapshot(session_id: str, expected: str, db: SessionDB) -> None:
    current = _read_goal(session_id, db)
    if not _matches_evaluation(current, expected):
        raise GoalEvaluationConflict


@snapshot_control
def _reload_if_readable(manager: GoalManager, db: SessionDB | None) -> None:
    if db is not None:
        try:
            manager._state = _read_goal(manager.session_id, db)
        except GoalEvaluationPersistenceError:
            # An unreadable DB is not evidence that the goal was deleted.
            logger.warning("Could not reload goal %s; retaining in-memory state", manager.session_id)


def commit_goal_snapshot(session_id: str, expected: str, state: GoalState, db: SessionDB, *, precondition=None, evaluation=False) -> None:
    """Validate and commit in the SessionDB writer transaction, including unchanged results."""
    from hermes_cli.goals.manager import GoalState, NEEDS_USER_PAUSE_PREFIX, _meta_key, _stamp_blocker

    def commit(cursor):
        raw = cursor.get(_meta_key(session_id))
        current = GoalState.from_json(raw) if raw else None
        if current is None:
            raise GoalEvaluationConflict
        if evaluation and _matches_evaluation(current, expected):
            state.handed_off_wakes = current.handed_off_wakes
            state.spent_retry_wake_at = current.spent_retry_wake_at
        elif current.to_json() != expected:
            raise GoalEvaluationConflict
        if precondition is not None:
            precondition(cursor)
        from hermes_cli.goals_peers import validate_peer_completion
        validate_peer_completion(state)
        if state.to_json() != expected:
            state.mutation_id = uuid.uuid4().hex
            if (current.status == "active" and state.status == "paused"
                    and (state.paused_reason or "").startswith(NEEDS_USER_PAUSE_PREFIX)):
                _stamp_blocker(cursor, state)
            cursor.set(_meta_key(session_id), state.to_json())

    try:
        db.state_meta.transaction(commit)
    except GoalEvaluationConflict:
        raise
    except Exception as exc:
        raise GoalEvaluationPersistenceError from exc


def continuation_pending(state: GoalState | None, decided: GoalState) -> bool:
    # A recovery wait may already have been consumed. Its acknowledgement advances the
    # dispatch stamp even before the next evaluation, so neither producer can re-arm it.
    return (state is not None and state.status == "active" and not state.waiting_since
            and state.created_at == decided.created_at and state.last_turn_at == decided.last_turn_at
            and state.last_wake_control_at == decided.last_wake_control_at
            and state.last_automatic_continuation_at == decided.last_automatic_continuation_at)


@snapshot_control
def hand_off_continuation_to_watcher(
    manager: GoalManager, is_current: Callable[[], bool], *,
    db: Any = None, committed: Callable[[Any], bool] | None = None,
) -> bool:
    """Give the exact saved CONTINUE decision to the gateway's idle wait watcher.

    ``committed(conn)`` reports whether the original admission row exists. It runs in the
    same write transaction that installs the wait, so an admission whose receipt was lost
    (or whose lookup failed) can never also be handed to the watcher under a new identity.
    """
    from hermes_cli.goals import GoalState, _get_session_db, _meta_key

    decided = manager.state
    store = db if db is not None else _get_session_db()
    if decided is None or store is None or not manager.session_id:
        return False
    # The deciding evaluation stamped (instance, last_turn_at). Only a newer evaluation, a
    # replacement or a lifecycle change supersedes it; an authored edit (subgoal, revision) keeps
    # it, and the watcher's prompt is built from the current definition at admission.
    sid = manager.session_id
    own_key = _meta_key(sid)

    def transaction(conn):
        from hermes_cli.session_controls import compression_successor

        if committed is not None and committed(conn):
            return None
        key = own_key
        raw = conn.get(key)
        state = GoalState.from_json(raw) if raw else None
        if state is None or state.status == "cleared":
            # Compression may have rotated the session while admission was in flight: the goal
            # row moved to the child unchanged. Follow compression edges only (never reset or
            # fork) and fence the child's row exactly as the original.
            successor = compression_successor(sid, cursor=conn)
            if successor:
                key = _meta_key(successor)
                raw = conn.get(key)
                state = GoalState.from_json(raw) if raw else None
        if state is None or not continuation_pending(state, decided) or not is_current():
            return None
        state.waiting_since = state.waiting_until = time.time()
        state.waiting_reason = "Continue after adapter turn settled"
        # The evaluator stamped the chain floor for this very wake, not a prior turn.
        state.last_automatic_continuation_at = 0.0
        state.mutation_id = uuid.uuid4().hex
        conn.set(key, state.to_json())
        return state

    live = store.state_meta.transaction(transaction)
    if live is None:
        return False
    manager._adopt(live)
    return True


def evaluate_goal_snapshot(manager: GoalManager, last_response: str, **kwargs: Any) -> dict[str, Any]:
    from hermes_cli.goals.manager import GoalState, _decision, _get_session_db, goal_autonomy_enabled

    state = manager.state
    if state is None or not manager.judges_after_turn():
        return _decision(state.status if state else None, False, None, "inactive", "no active goal", "")
    if goal_autonomy_enabled() and getattr(state, "_legacy_migration_pending", False):
        return _decision("active", False, None, "persistence_failed", "goal migration was not saved",
                         "Goal migration could not be saved. The next load will retry it.")
    if not manager.session_id:
        return manager._evaluate_after_turn(last_response, **kwargs)
    expected = state.to_json()
    evaluator = None
    manager._edited_turn = None
    db = None
    try:
        try:
            db = _get_session_db()
        except Exception as exc:
            raise GoalEvaluationPersistenceError from exc
        if db is None:
            raise GoalEvaluationPersistenceError("session DB unavailable")
        assert_goal_snapshot(manager.session_id, expected, db)
        # Commands can use the original manager while the judge runs. Only this
        # isolated evaluator stages writes, so those commands still persist normally.
        evaluator = object.__new__(type(manager))
        evaluator.__dict__ = manager.__dict__.copy()
        evaluator._state = GoalState.from_json(expected)
        evaluator._evaluation_snapshot = (db, expected)
        decision = evaluator._evaluate_after_turn(last_response, **kwargs)
        result = evaluator.state

        published = commit_and_publish_snapshot(
            manager, result, lambda: commit_goal_snapshot(manager.session_id, expected, result, db, evaluation=True),
            lambda: _read_goal(manager.session_id, db), preserve_reference=False,
        )
        if not published:
            return _decision(
                manager.state.status if manager.state else None, False, None, "interrupted",
                "goal changed after evaluation committed", "",
            )
        return decision
    except GoalEvaluationConflict:
        if evaluator is not None and evaluator.state is not None:
            manager._edited_turn = (expected, evaluator.state)
        _reload_if_readable(manager, db)
        return _decision(
            manager.state.status if manager.state else None, False, None, "interrupted",
            "goal changed during evaluation", "Goal state changed during evaluation; the current goal was preserved.",
        )
    except GoalEvaluationPersistenceError:
        logger.warning("Goal evaluation could not read or commit durable state for %s", manager.session_id, exc_info=True)
        _reload_if_readable(manager, db)
        return _decision(
            manager.state.status if manager.state else None, False, None, "persistence_failed",
            "goal state could not be read or saved", "Goal state could not be read or saved; automatic continuation stopped.",
        )


def blocked_goal_decision(manager, reason):
    from hermes_cli.goals.manager import _BLOCKED_ON_USER_RE, _BLOCKED_PAUSE_RE, _BLOCKED_PAUSE_PREFIX

    # Only a real irreversible-constraint breach or a goal with nothing left to try
    # pauses. Every other BLOCKED (approval, decision, credentials, an answer) is a
    # wait on the user's next message: the goal stays active and no /goal resume chore.
    needs_user = bool(_BLOCKED_ON_USER_RE.search(reason or "")) and not _BLOCKED_PAUSE_RE.search(reason or "")
    if needs_user:
        return manager._apply_wait_directive({"user_message": True}, reason)
    return manager._pause_decision(
        f"{_BLOCKED_PAUSE_PREFIX}{reason}", "blocked", reason,
        f"⏸ Goal blocked — paused: {reason} If input is needed, supply it to continue; "
        "use /goal set to re-scope or /goal resume to override this block (counts as your approval of it).",
    )
