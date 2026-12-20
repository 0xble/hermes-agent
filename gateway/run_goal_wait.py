"""Goal admission and execution checks. Only durable admission can acknowledge a parked wait."""
import asyncio
import copy
import json
import logging
import uuid
from time import monotonic
from typing import Any

from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal
from gateway.config import Platform
from gateway.platforms.event import is_goal_continuation_event

logger = logging.getLogger(__name__)
# Strong references for fenced admissions whose observer was cancelled.
_SETTLING = set()


def _settled(task):
    _SETTLING.discard(task)
    if not task.cancelled():
        task.exception()  # the observer may already have been cancelled


def goal_round_key(state: Any) -> str:
    """The goal round a continuation serves (the goal's identity and its round), as a digest so no
    goal text lands in an admission id."""
    import hashlib
    ident = [getattr(state, "created_at", None), getattr(state, "round", 0), getattr(state, "last_wake_control_at", 0.0)]
    return hashlib.sha256(json.dumps(ident, default=str).encode()).hexdigest()[:16]


async def goal_continuation_is_current(runner, event, session_entry) -> bool:
    """At execution: False drops a queued /goal continuation wake whose goal is no longer active, is
    parked on a wait barrier, moved to another round, or whose session still has a live delegation
    (its completion wakes the parent, whose judgment queues the next one). Its still-queued
    siblings on the same route (duplicates an older build stacked) are cancelled first, so a
    backlog collapses to the one now running; user input and other producers are untouched."""
    from gateway.session_automation import goal_wake_round
    if is_goal_continuation_event(event):
        return True  # refresh_goal_continuation already checked the stamped event
    row_round = getattr(event, "_goal_round", None)
    if not row_round:
        if not getattr(event, "internal", False):
            return True
        is_goal, row_round = goal_wake_round(getattr(event, "message_id", None))
        if not is_goal:
            return True
    if row_round is None:  # Only old builds could stack duplicates; never cancel a newer round.
        await _cancel_waiting_goal_wakes(runner, session_entry.session_key)
    sid = session_entry.session_id

    def current() -> str:
        from hermes_cli.goals import GoalManager, count_active_delegations
        mgr = GoalManager(session_id=sid)
        if mgr.state is None or not mgr.is_active():
            return "goal no longer active"
        if row_round is None and not event.text.partition("\n")[2].startswith(f"Goal: {mgr.state.goal}\n\n"):
            return "legacy reminder for a replaced goal"
        if row_round is not None and goal_round_key(mgr.state) != row_round:
            return "goal replaced or a new round began"
        if mgr.is_waiting():
            return "goal parked on a wait barrier"
        if count_active_delegations(sid):
            return "a delegation of this session is still running"
        return ""
    try:
        reason = await runner._run_in_executor_with_context(current)
    except Exception:  # health: allow BLE001 -- unreadable goal state never runs an automatic turn
        logger.debug("goal continuation: execution recheck failed", exc_info=True)
        reason = "goal state unreadable"
    if reason:
        logger.info("Dropping a queued goal continuation for session %s: %s", sid, reason)
    return not reason


async def _cancel_waiting_goal_wakes(runner, session_key: str) -> None:
    from gateway.session_authorities import active_authority
    from gateway.session_automation import _route_owner, queued_goal_wakes, withdraw_queued
    from gateway.session_detached import route_entry
    authority = active_authority(runner)
    entry = route_entry(authority, session_key) if authority is not None else None
    if entry is None or (store := authority_persistence(authority)) is None:
        return
    rows = await asyncio.to_thread(store.admissions.list, session_id=_route_owner(authority, entry))
    for row in queued_goal_wakes(rows, session_key):
        await withdraw_queued(authority, row)


async def admit_goal_continuation(runner, source, mgr, prompt, adapter, route, *, stop_epoch=None):
    """Return whether a durable row or the adapter FIFO owns the wake, and its request ID if any."""
    from gateway.session_authorities import active_authority
    from gateway.session_automation import goal_wake_round
    event = runner._synthetic_prompt_event(
        source, prompt, reply_expected=False, goal_continuation=True,
        goal_session_id=mgr.session_id, goal_state=mgr.state,
    )
    authority = active_authority(runner)
    round_key = goal_round_key(mgr.state)
    event._goal_round = round_key
    event.metadata["goal_continuation_round"] = getattr(mgr.state, "round", 0)
    managed = authority is not None or hasattr(runner, "session_authority") or hasattr(runner, "session_authorities")
    if not managed and source.platform != Platform.LOCAL:
        # Bookkeeping can outlive the adapter's join timeout. Check and enqueue without
        # yielding: after the drain releases this key, a slot would block the idle watcher.
        task = getattr(adapter, "_session_tasks", {}).get(route)
        if task is not None and not task.done() and not task.cancelling():
            pending = getattr(adapter, "_pending_messages", {}).get(route)
            if any(is_goal_continuation_event(e) and getattr(e, "_goal_round", None) in (None, round_key)
                   for e in (pending, *(runner._overflow_queue(route) or ()))):
                return True, None
            runner._enqueue_fifo(route, event, adapter)
        return getattr(event, "_gateway_accepted", False) is True, None
    # The adapter slot would jump ahead of already durable human rows.
    from gateway.session_route_wake import admit_route_wake_receipt
    from persistence.authority.admissions import GoalContinuation
    event.metadata.update(gateway_session_strict=True, gateway_session_id=mgr.session_id)
    identity = json.dumps(["goal-continuation", route, f"{round_key}:{uuid.uuid4().hex}"], separators=(",", ":"))

    def waiting(row) -> bool:  # runs inside the ordered admission write
        is_goal, row_round = goal_wake_round(row.request_id)
        if not is_goal or row.principal_id != "automation:" + route:
            return False
        if row_round is not None:
            return row_round == round_key
        # An older stamped wake expires at the next judgment. Only an unstamped
        # legacy reminder can still serve the identical prompt.
        envelope = row.payload.get("local_automation_v1") or row.payload.get("native_text_v1", {})
        return "synthetic" not in envelope and row.payload.get("text") == prompt

    try:
        guard = GoalContinuation(mgr.session_id, mgr.state.to_json())
        receipt = await admit_route_wake_receipt(runner, adapter, source, prompt, "goal-continuation",
                                                 event=event, identity=identity,
                                                 goal_wait_factory=lambda: guard,
                                                 coalesce=waiting, stop_epoch=stop_epoch)
    except Exception:  # health: allow BLE001 -- the watcher handoff owns every refusal
        logger.warning("goal continuation: admission failed for session %s; handing to goal watcher",
                       mgr.session_id, exc_info=True)
        return False, identity
    if receipt is None:
        logger.warning("goal continuation: no durable admission for session %s; handing to goal watcher",
                       mgr.session_id)
        return False, identity
    return True, identity


def settlement_event(event):
    """Keep the delivery anchor intact, but never retry a chain's opener for its tail's failure."""
    identity = getattr(event, "_post_turn_goal_identity", None)
    if not isinstance(identity, dict):
        return event
    wake = identity.get("terminal_wake")
    if not wake:
        return None
    terminal = copy.copy(event)
    terminal.metadata = dict(wake)
    return terminal


def pause_failed_goal(session_id, metadata, reason):
    from hermes_cli.goals import GoalManager, _get_session_db
    from hermes_cli.session_controls import _wake_session_matches, compression_successor

    stamped = metadata.get("goal_continuation_session_id")
    instance = metadata.get("goal_continuation_instance")
    if not stamped or not session_id or instance is None:
        return

    def settle(conn):
        if not _wake_session_matches(stamped, session_id, cursor=conn):
            return
        target = compression_successor(session_id, cursor=conn) or session_id
        manager = GoalManager(target, cursor=conn)
        state = manager.state
        stamp = metadata.get("goal_continuation_created_at", 0)
        if (state is not None and state.status == "active" and state.created_at == instance
                and not state.waiting_since and type(stamp) in (int, float)
                and max(state.last_turn_at, state.last_wake_control_at) <= stamp):
            manager.pause(reason, by="system")

    db = _get_session_db()
    if db is None:
        raise RuntimeError("goal store unavailable during retry settlement")
    db.state_meta.transaction(settle)


def goal_wait_identity(authority, session_id, state):
    """A goal instance and wait generation survive retries; no per-attempt UUID."""
    owner = authority.logical_owner(session_id) if authority is not None else session_id
    return json.dumps(['goal-wait', owner, state.created_at, state.waiting_since],
                      separators=(',', ':'))


class _TerminalGoalWait(AuthorityRefusal):
    """This wait cannot use durable admission; retain it for explicit repair."""

    def __init__(self, reason):
        super().__init__('admission_conflict', field='goal_route', detail=reason)


def _terminal_detail(exc):
    """The terminal reason of a refusal that names no durable route (``field='goal_route'``): raised here or by
    the store's own ``GoalWaitAck`` check inside the admission write. None for any other refusal."""
    return exc.detail if isinstance(exc, AuthorityRefusal) and exc.field == 'goal_route' else None


def _route_snapshot(authority, key):
    store = authority.runner.session_store
    # Routing saves take Store -> DB; finish both reads before the authority writer.
    with store._lock:
        entry = store._entry_locked(key)
        session_id = entry.session_id if entry is not None else None
        suspended = bool(entry.suspended) if entry is not None else True
    routing, scope = store._routing_persistence, store._routing_scope()
    if entry is not None and entry.platform == Platform.LOCAL:
        # Local chats commit their route in the authority's own store under the empty scope.
        routing, scope = authority_persistence(authority), ""
    if routing is None:
        raise _TerminalGoalWait('missing_durable_route')
    raw = routing.routing.load_routing_entries(routing_scope=scope).get(key)
    if raw is None:
        raise _TerminalGoalWait('missing_durable_route')
    route = json.loads(raw)
    if (not session_id or suspended or route.get('session_id') != session_id
            or bool(route.get('suspended', False)) != suspended):
        raise AuthorityRefusal('admission_conflict', field='goal_session')
    return session_id, scope, routing.serves_same_store(authority_persistence(authority))


def goal_wait_ack(authority, event):
    """The ``GoalWaitAck`` the store commits in the same writer transaction as a NEW admission.

    Exact durable replays do not acknowledge twice. The store re-reads the route, the session and
    the goal inside that write, so a change after this snapshot refuses the admission."""
    from persistence.authority.admissions import GoalWaitAck
    metadata = copy.deepcopy(event.metadata)
    key = metadata.get('gateway_session_key')
    session_id, scope, same_store = _route_snapshot(authority, key)
    owners = {session_id, authority.logical_owner(session_id)}
    if event.source.platform == Platform.LOCAL and event.source.chat_id:
        owners.add(event.source.chat_id)
    return GoalWaitAck(session_id=session_id, route_scope=scope, route_key=key, route_in_store=same_store,
                       stamped_session_id=metadata.get('goal_continuation_session_id'),
                       instance=metadata.get('goal_continuation_instance'),
                       waiting_since=metadata.get('goal_waiting_since', 0),
                       human_owners=tuple(sorted(owners)),
                       retry_count=metadata.get("gateway_internal_retry_count", 0),
                       fingerprint=metadata.get('goal_continuation_fingerprint'))


def _retry_due(runner, sid, identity):
    retries = getattr(runner, '_goal_wait_retries', {})
    if getattr(runner, '_goal_wait_terminal', {}).get(sid, (None,))[0] == identity:
        return False
    prior = retries.get(sid)
    return prior is None or prior[0] != identity or monotonic() >= prior[2]


def _retry_later(runner, sid, identity):
    retries = getattr(runner, '_goal_wait_retries', None)
    if retries is None:
        retries = runner._goal_wait_retries = {}
    prior = retries.get(sid)
    attempts = min(4, prior[1] + 1) if prior and prior[0] == identity else 0
    retries[sid] = (identity, attempts, monotonic() + min(60, 5 * 2 ** attempts))


def forget_goal_wait(runner, sid):
    for name in ('_goal_wait_retries', '_goal_wait_terminal'):
        getattr(runner, name, {}).pop(sid, None)


def prune_goal_wait_attempts(runner, parked_sids):
    """A cleared/reset goal no longer appears in the watcher's parked-goal scan."""
    for name in ('_goal_wait_retries', '_goal_wait_terminal'):
        attempts = getattr(runner, name, {})
        for sid in set(attempts) - parked_sids:
            attempts.pop(sid, None)


def _refuse_wait(runner, sid, key, identity, reason):
    getattr(runner, '_goal_wait_retries', {}).pop(sid, None)
    terminal = getattr(runner, '_goal_wait_terminal', None)
    if terminal is None:
        terminal = runner._goal_wait_terminal = {}
    if terminal.get(sid) != (identity, reason):
        logger.warning('goal wakeup: session %s route %s wait %s terminal refusal (%s); '
                       'wait retained; check the session route and re-arm the wait', sid, key, identity, reason)
    terminal[sid] = (identity, reason)


async def dispatch_goal_wait(runner, adapter, source, key, sid, manager, prompt, resume_marker):
    from gateway.session_authorities import active_authority
    authority = active_authority(runner)
    managed = authority is not None or hasattr(runner, 'session_authority') or hasattr(runner, 'session_authorities')
    state = manager.state
    identity = await runner._run_in_executor_with_context(goal_wait_identity, authority, sid, state)
    if not _retry_due(runner, sid, identity):
        return
    event = runner._synthetic_prompt_event(source, prompt, reply_expected=False, goal_continuation=True,
                                           goal_session_id=sid, goal_state=state)
    event.metadata.update(gateway_session_key=key, gateway_session_id=sid, gateway_session_strict=True,
                          goal_continuation_created_at=state.waiting_since,
                          goal_waiting_since=state.waiting_since)
    # A still-parked wait can survive an edit. Its stable id stays tied to the wait,
    # but its eventual turn must reflect the decision the watcher actually observed.
    decision = max(state.last_turn_at, state.last_wake_control_at)
    if decision > state.waiting_since:
        event.metadata.update(goal_wait_decision_at=decision, goal_continuation_created_at=decision)
    if state.waiting_retry_count:
        # A handed-off failed-turn retry: a second failure pauses instead of retrying again.
        event.metadata['gateway_internal_retry_count'] = state.waiting_retry_count
    reservation = runner._reserve_background_turn(key, event)
    if reservation is None:
        return

    # A shielded task holds the fence until settlement even if its observer is cancelled.

    async def fenced():
        with runner._get_replay_scheduler().gate.admitting(reservation):
            try:
                cleared = await runner._clear_stale_resume_pending(key, resume_marker, sid, 'goal wakeup')
            except BaseException:
                runner._release_background_turn(reservation)
                raise
            if not cleared:
                runner._release_background_turn(reservation)
                return
            # The admission owns the reservation even if its observer is cancelled while
            # its shielded writer continues. A successful reservation stays until claim.
            operation = _dispatch_reserved(runner, authority, managed, adapter, source, key, sid,
                                           manager, prompt, event, identity, reservation)
            if authority is not None:
                from gateway.session_runtime_workers import track_mutation
                await track_mutation(authority, operation)
            else:
                await operation

    task = asyncio.create_task(fenced())
    _SETTLING.add(task)
    task.add_done_callback(_settled)
    await asyncio.shield(task)


async def _dispatch_reserved(runner, authority, managed, adapter, source, key, sid,
                             manager, prompt, event, identity, reservation):
    from gateway.session_route_wake import admit_route_wake_receipt
    admitted = False
    try:
        if managed:
            if authority is None:
                _retry_later(runner, sid, identity)
                return
            # Classify unfenceable routes even if capture cannot borrow provenance.
            await runner._run_in_executor_with_context(_route_snapshot, authority, key)
            def check():
                from gateway.session_viewer_automation import viewer_driven
                if source.platform == Platform.LOCAL and viewer_driven(authority, source.chat_id):
                    raise AuthorityRefusal('admission_conflict', field='goal_viewer')

            receipt = await admit_route_wake_receipt(
                runner, adapter, source, prompt, 'goal-wait', event=event, identity=identity,
                goal_wait_factory=lambda: goal_wait_ack(authority, event), check=check)
            if receipt is None:
                _retry_later(runner, sid, identity)
                return
            # Durable transaction already stamped dispatch and cleared only this wait.
        else:
            await _classic_dispatch(runner, adapter, event, manager, sid, manager.state.waiting_since)
        admitted = True
        forget_goal_wait(runner, sid)
        logger.info('goal wakeup: continuation for session %s admitted', sid)
    except Exception as exc:
        terminal = _terminal_detail(exc)
        if terminal is not None:
            _refuse_wait(runner, sid, key, identity, terminal)
        else:
            # A producer can lose its receipt after commit. Keep capacity for that row,
            # not for a failed attempt, while the stable identity prevents another row.
            if authority is not None:
                try:
                    row = await asyncio.to_thread(lambda: authority_persistence(authority).admissions.find(
                        principal_id='automation:' + key, session_id=authority.logical_owner(sid),
                        request_id=identity))
                    admitted = row is not None
                except Exception:
                    logger.debug('goal wakeup: receipt lookup failed for session %s', sid, exc_info=True)
            _retry_later(runner, sid, identity)
            logger.info('goal wakeup: continuation for session %s refused (%s); retrying admission',
                        sid, exc, exc_info=True)
    finally:
        if not admitted:
            runner._release_background_turn(reservation)


async def _classic_dispatch(runner, adapter, event, manager, sid, since):
    """Unmanaged embeddings retain their adapter-only contract, never a managed fallback."""
    from gateway.wake import admit_internal_event
    from hermes_cli.goals import GoalManager
    await admit_internal_event(adapter, event)
    accepted_sid = str(event.metadata.get('goal_continuation_session_id') or sid)
    anchor = manager if accepted_sid == sid else GoalManager(session_id=accepted_sid)
    await runner._run_in_executor_with_context(lambda: anchor.mark_automatic_continuation_dispatched(
        expected_instance=event.metadata.get('goal_continuation_instance'),
        expected_fingerprint=event.metadata.get('goal_continuation_fingerprint')))
    await runner._run_in_executor_with_context(manager.clear_lifted_wait, since)
