"""The exact parked-goal wait is acknowledged only by its durable admission transaction."""
import copy
import json
import logging
from time import monotonic

from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal
from gateway.config import Platform

logger = logging.getLogger(__name__)
# Strong references for fenced admissions whose observer was cancelled.
_SETTLING = set()


def _settled(task):
    _SETTLING.discard(task)
    if not task.cancelled():
        task.exception()  # the observer may already have been cancelled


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
        private = bool(entry and entry.incognito)
    from agent.incognito import is_incognito
    if private or is_incognito(session_id) or is_incognito(key):
        # Incognito keeps its tail in RAM. Never persist its prompt into the FIFO
        # or fall back to the public route that preceded the private interval.
        raise _TerminalGoalWait('incognito')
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
                       'wait retained; repair route/privacy mode and re-arm the wait', sid, key, identity, reason)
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

    # /incognito refuses while this admission is pending (gate.admission_pending), so a privacy
    # switch cannot land between the private-session check and the durable write. One shielded
    # task owns the fence from the marker clear through physical settlement; a cancelled
    # observer returns at once without ending the fence early.
    import asyncio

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
        if terminal == 'incognito':
            # A privacy switch that raced past the watcher's suspend check: the goal is only
            # suspended while private (#1033), so retry instead of parking the wait until restart.
            _retry_later(runner, sid, identity)
        elif terminal is not None:
            _refuse_wait(runner, sid, key, identity, terminal)
        else:
            # A producer can lose its receipt after commit. Keep capacity for that row,
            # not for a failed attempt, while the stable identity prevents another row.
            if authority is not None:
                import asyncio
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
