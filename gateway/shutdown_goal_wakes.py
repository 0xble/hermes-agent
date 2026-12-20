"""Identify regenerable goal wakes without discarding absorbed human follow-ups."""

import logging
import math

logger = logging.getLogger("gateway.run")


def retire_regenerable_goal_continuation(session_key, data, *, hand_off_slot_wake=False):
    """Decide once before route/admission; never require a chat notice for a wake."""
    from gateway.shutdown_flush import has_user_content

    if not session_key or not has_user_content(data):
        return False
    superseded = regenerable_goal_continuation(data)
    if (not (superseded or hand_off_slot_wake)
            or not _ensure_durable_owner(data, hand_off_slot_wake=hand_off_slot_wake)):
        return False
    # Polling owns the next goal wake. Replaying duplicates it; waiting for a
    # successful turn or a user-facing notice leaves a suppressed wake immortal.
    logger.info("Restart recovery outcome: session=%s outcome=%s",
                session_key, "skipped:superseded-goal-continuation" if superseded else "handed-off:goal-watcher")
    return True


def goal_continuation_only(event):
    """Persist provenance while process-local synthetic/merge capabilities still exist."""
    from gateway.session_synthetic import project_synthetic

    pending, seen = [event], set()
    while pending:
        candidate = pending.pop()
        if id(candidate) in seen:
            continue  # merge trails flatten transitive descendants as well as direct children
        seen.add(id(candidate))
        projection = project_synthetic(candidate)
        if (not projection or not isinstance(projection.get("metadata"), dict)
                or projection["metadata"].get("goal_continuation") is not True
                or getattr(candidate, "reply_expected", None) is not False):
            return False
        absorbed = getattr(candidate, "_native_absorbed_synthetic", [])
        if not isinstance(absorbed, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("metadata"), dict)
                or item["metadata"].get("goal_continuation") is not True for item in absorbed):
            return False
        pending.extend(getattr(candidate, "_hermes_absorbed_events", ()))
    return True


def goal_wake_identities(event) -> list[dict]:
    """Preserve every merged wake's supersession fence, not just the head's."""
    pending, seen, identities = [event], set(), []
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        metadata = getattr(item, "metadata", None) or {}
        projections = [metadata, *(row.get("metadata") or {} for row in
                                  getattr(item, "_native_absorbed_synthetic", ()) or ())]
        for row in projections:
            identities.append({key: row.get(key) for key in (
                "goal_continuation_session_id", "goal_continuation_instance",
                "goal_continuation_created_at", "goal_continuation_round", "gateway_internal_retry_count",
            )})
        pending.extend(getattr(item, "_hermes_absorbed_events", ()) or ())
    return identities


def _dispatched_at(state, metadata):
    from hermes_cli.session_controls import goal_dispatch_time
    return goal_dispatch_time(metadata, last_turn=state.last_turn_at,
                              dispatched=state.last_automatic_continuation_at, round_number=state.round)


def _goal_wake_superseded(state, metadata):
    """An active, unparked goal may depend on its one outstanding continuation."""
    if state is None or state.status != "active":
        return True
    instance = metadata.get("goal_continuation_instance")
    if instance is None:
        return False
    if instance != state.created_at or metadata.get("goal_continuation_round") not in (None, state.round):
        return True
    queued_at = metadata.get("goal_continuation_created_at")
    # A later evaluated turn owns the successor continuation or persisted wait.
    # Age alone is never sufficient: only parked goals have a polling backstop.
    return (isinstance(queued_at, (int, float)) and not isinstance(queued_at, bool)
            and math.isfinite(queued_at) and queued_at > 0
            and (state.last_wake_control_at > queued_at or state.last_turn_at > _dispatched_at(state, metadata)))


def _wake_identities(data):
    return data.get("goal_continuation_wakes") or [data["metadata"]]


def _same_goal_row(sid, target, conn=None):
    """Members stamped on any session of the head's compression chain own the same goal row.

    Compression rebinds a slot's head while absorbed wakes keep their original session id; a
    reset or fork child never qualifies because only compression edges are followed."""
    from hermes_cli.session_controls import compression_successor

    known = {sid: True, target: True}

    def same(row_sid):
        if not isinstance(row_sid, str) or not row_sid:
            return False
        if row_sid not in known:
            known[row_sid] = compression_successor(row_sid, cursor=conn) == target
        return known[row_sid]
    return same


def _all_wakes_superseded(state, data, same=None):
    sid = data["metadata"]["goal_continuation_session_id"]
    same = same or _same_goal_row(sid, sid)
    identities = _wake_identities(data)
    return isinstance(identities, list) and all(
        isinstance(row, dict) and same(row.get("goal_continuation_session_id"))
        and _goal_wake_superseded(state, row) for row in identities
    )


_SUPERSEDED_WAKE = "Resume goal after superseded shutdown wake"
_SLOT_WAKE = "Resume goal after shutdown slot flush"


# Only live callbacks count. A historical terminal admission, including one from a
# previous gateway process, cannot promise to settle a recovered wake.
_SETTLING_WAKES = {}


def track_goal_settlement(callback, event):
    import weakref
    from hermes_constants import hermes_home_key

    metadata = getattr(event, "metadata", None) or {}
    if metadata.get("goal_continuation") is not True:
        return None
    token = object()
    _SETTLING_WAKES[token] = (hermes_home_key(), dict(metadata))
    # A requeued shutdown claim discards its terminal-only callback without invoking it.
    return weakref.finalize(callback, _SETTLING_WAKES.pop, token, None)


def _successor_metadata(conn):
    import json
    from hermes_constants import hermes_home_key

    for (encoded,) in conn.execute(
            "SELECT payload_json FROM session_admissions WHERE status IN ('queued','started') "
            "AND principal_id LIKE 'automation:%'"):
        payload = json.loads(encoded)
        descriptor = payload.get('local_automation_v1') or payload.get('native_text_v1') or {}
        yield (descriptor.get('synthetic') or {}).get('metadata') or {}
    home = hermes_home_key()
    for owner, metadata in _SETTLING_WAKES.copy().values():
        if owner == home:
            yield metadata


def _pending_successor(conn, state, same):
    for metadata in _successor_metadata(conn):
        if (metadata.get('goal_continuation') is True
                and metadata.get('goal_continuation_instance') == state.created_at
                and same(metadata.get('goal_continuation_session_id'))
                and not _goal_wake_superseded(state, metadata)):
            return metadata
    return None


def _ensure_durable_owner(data, *, hand_off_slot_wake=False):
    """Atomically re-arm the idle poller before deleting an active goal's last spool."""
    import time
    import uuid
    from hermes_cli.goals import GoalState, _get_session_db

    db = _get_session_db()
    if db is None:
        return False
    metadata = data.get("metadata") or {}
    sid = metadata.get("goal_continuation_session_id") if isinstance(metadata, dict) else None
    if not isinstance(sid, str) or not sid or not _pure_goal_wake(data):
        return False
    key = "goal:" + sid
    spool_id = _spool_identity(data)

    def transaction(conn):
        from hermes_cli.session_controls import compression_successor

        target_key = key
        row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (target_key,)).fetchone()
        state = GoalState.from_json(row[0]) if row else None
        if state is None or state.status == "cleared":
            successor = compression_successor(key[len("goal:"):], cursor=conn)
            if successor:
                target_key = "goal:" + successor
                row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (target_key,)).fetchone()
                if not row:
                    return False  # The migration may still be in progress.
                state = GoalState.from_json(row[0])
            elif conn.execute("SELECT 1 FROM sessions WHERE parent_session_id = ? LIMIT 1",
                              (key[len("goal:"):],)).fetchone():
                return False  # Ambiguous/forked lineage is not deletion authority.
        if state is not None and spool_id is not None and spool_id in state.handed_off_wakes:
            return True  # an earlier recovery already transferred this spool; its unlink failed
        same = _same_goal_row(sid, target_key[len("goal:"):], conn)
        superseded = _all_wakes_superseded(state, data, same)
        if not superseded and not (hand_off_slot_wake and _slot_wake_matches(state, data, same)):
            return False
        if state is None or state.status != "active" or (superseded and not _current_instance_wake(state, data)):
            return True  # a replaced or ended goal's wake retires; the current goal owns its own wakes
        parked = (state.waiting_on_pid is not None or state.waiting_on_session is not None
                  or state.waiting_on_user_message or state.waiting_until)
        pending = None if parked else _pending_successor(conn, state, same)
        lifecycle_change = True
        if not parked and pending is None:
            # Persist the poller's ownership of the wake before removing the spool.
            now = time.time()
            state.waiting_until = state.waiting_since = now
            state.waiting_reason = _SUPERSEDED_WAKE if superseded else _SLOT_WAKE
            if not superseded:
                # A flushed failed-turn retry already spent the one retry; keep that budget.
                state.waiting_retry_count = _retry_count(state, data)
            # That evaluator stamped the automatic-chain floor for the successor it was
            # dispatching. The successor never ran, so the floor would hold this owner for a
            # whole min_continuation_gap_seconds after the restart instead of resuming now.
            state.last_automatic_continuation_at = 0.0
        elif (not superseded and state.waiting_until and state.waiting_failed_wake_at
              and state.waiting_failed_wake_at >= max(state.last_turn_at, state.last_wake_control_at)
              and _retry_count(state, data)):
            from hermes_cli.goals_revisions import pause_continuation_failure
            pause_continuation_failure(state, "synthetic turn retry exhausted")
        elif (not superseded and state.waiting_until and not state.waiting_explicit
              and state.waiting_reason in {_SUPERSEDED_WAKE, _SLOT_WAKE, "Shutdown before continuation started"}):
            # Slot and overflow files may arrive in either order. Only merge into a recovery wait.
            state.waiting_retry_count = max(state.waiting_retry_count, _retry_count(state, data))
        elif pending and not superseded and _retry_count(state, data):
            # The admission may already be executing. Its payload is immutable, so transfer
            # the spent retry to that exact wake on the goal, not to a second runnable wait.
            stamp = _dispatched_at(state, pending)
            if not stamp:
                return False
            state.spent_retry_wake_at = stamp
            lifecycle_change = False
        elif spool_id is None:
            return True  # an existing wait already owns the wake and there is nothing to fence
        else:
            lifecycle_change = False
        if spool_id is not None:
            state.handed_off_wakes = [*state.handed_off_wakes, spool_id][-_HANDED_OFF_WAKES_KEPT:]
        if lifecycle_change:
            state.mutation_id = uuid.uuid4().hex
        conn.execute("UPDATE state_meta SET value = ? WHERE key = ?", (state.to_json(), target_key))
        return True

    try:
        return db.state_meta.transaction(transaction)
    except Exception:
        logger.warning("Could not persist pending goal recovery owner", exc_info=True)
        return False


def _slot_wake_matches(state, data, same):
    """The still-current wake can transfer ownership only to its exact goal instance.

    A proven same-session merge may also carry superseded wakes (a replaced goal's, an older
    evaluation's); those retire and the current member transfers once."""
    identities = _wake_identities(data)
    return (data.get("goal_continuation_only") is True and state is not None
            and isinstance(identities, list) and identities and all(
                isinstance(row, dict) and same(row.get("goal_continuation_session_id"))
                and (row.get("goal_continuation_instance") == state.created_at
                     or _goal_wake_superseded(state, row)) for row in identities)
            and _current_instance_wake(state, data))


def _current_instance_wake(state, data):
    """A later evaluation of this same goal superseded the wake and may have lost its successor."""
    identities = _wake_identities(data)
    return isinstance(identities, list) and any(
        isinstance(row, dict) and row.get("goal_continuation_instance") == state.created_at
        for row in identities)


_HANDED_OFF_WAKES_KEPT = 16


def _spool_identity(data):
    """The flush-time transport id (or recovery id) that names one spooled wake across reads."""
    for field in ("message_id", "recovery_id"):
        value = data.get(field)
        if isinstance(value, str) and value:
            return f"{field}:{value}"
    return None


def _retry_count(state, data):
    """The spent retry budget of the surviving wake(s), not the slot head's or a superseded member's."""
    def spent(row):
        count = row.get("gateway_internal_retry_count", 0) if isinstance(row, dict) else 0
        return count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 0
    identities = data.get("goal_continuation_wakes")
    if not isinstance(identities, list) or not any(
            isinstance(row, dict) and "gateway_internal_retry_count" in row for row in identities):
        return spent(data.get("metadata") or {})  # spooled before members carried their budget
    return max((spent(row) for row in identities if isinstance(row, dict)
                and row.get("goal_continuation_instance") == state.created_at
                and not _goal_wake_superseded(state, row)), default=0)


def _legacy_prompt_matches(data: dict, state) -> bool:
    """Require the entire formatter output, independent of current autonomy settings."""
    from hermes_cli.goals import (
        CONTINUATION_PROMPT_TEMPLATE, CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE,
        CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE, _render_extra_criteria,
    )
    from hermes_cli.goals_autonomy import AUTONOMY_CONTINUATION_TEMPLATE

    contract = state.contract.render_block()
    if state.has_contract():
        if state.subgoals:
            contract = f"{contract}\n{_render_extra_criteria(state.subgoals)}"
        plain = CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE.format(goal=state.goal, contract_block=contract)
    elif state.subgoals:
        plain = CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE.format(
            goal=state.goal, subgoals_block=state.render_subgoals_block())
    else:
        plain = CONTINUATION_PROMPT_TEMPLATE.format(goal=state.goal)
    return data.get("text") in (
        plain,
        AUTONOMY_CONTINUATION_TEMPLATE.format(
            goal=state.goal, contract_block=state.contract.render_block(),
            subgoals_block=state.render_subgoals_block(),
        ),
    )


def regenerable_goal_continuation(data: dict) -> bool:
    """Only a proved, human-free and superseded goal wake can be retired.

    A later goal turn owns the replacement wake or wait; a current unparked
    goal may still need this continuation. Legacy spools did not persist merge
    provenance: require an exact generated prompt match, not a prefix or a quiet
    reply contract, which can also describe human input.
    """
    if not _pure_goal_wake(data):
        return False
    metadata = data["metadata"]
    if data.get("goal_continuation_only") is False:
        return False
    sid = metadata.get("goal_continuation_session_id")
    if not isinstance(sid, str) or not sid:
        return False
    try:
        from hermes_cli.goals import _get_session_db, load_goal

        db = _get_session_db()
        if db is None:
            return False  # load_goal also returns None for an unavailable store, not just absence.
        state = load_goal(sid, db=db)
        proven = data.get("goal_continuation_only") is True
        if not proven:
            proven = (state is not None
                      and metadata.get("goal_continuation_instance") == state.created_at
                      and _legacy_prompt_matches(data, state))
        return proven and _all_wakes_superseded(state, data)
    except Exception:
        # A missing definition or unavailable profile store is not deletion authority.
        logger.debug("Legacy pending goal wake identity unavailable for %s", sid, exc_info=True)
        return False


def _pure_goal_wake(data: dict) -> bool:
    metadata = data.get("metadata")
    # A flush-time proven synthetic wake (``goal_continuation_only``) may carry its producer's
    # admission identity as message_id (a restored native retry); only an unproven legacy spool
    # treats message_id as human transport provenance.
    return (isinstance(metadata, dict) and metadata.get("goal_continuation") is True
            and data.get("reply_expected") is False
            and (not data.get("message_id") or data.get("goal_continuation_only") is True)
            and not data.get("media_urls") and not data.get("media"))
