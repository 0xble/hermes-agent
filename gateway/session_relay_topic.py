"""Session-relay's private Telegram DM topic admission, not a connector event."""
import asyncio
import json
import logging
import re
import sqlite3
import weakref
from enum import Enum
from typing import Callable, NamedTuple, Optional

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session import RouteRemovalUnconfirmed
from gateway.session_authorities import active_authority
from hermes_state_errors import is_sqlite_lock_error
from hermes_state_runtime import RuntimeStoreError

logger = logging.getLogger(__name__)

PRODUCER = 'session-relay'
# Router correlations, Relay receipt UUIDv4s and the mailbox's compact UUID/digest keys.
_CORRELATION = re.compile(
    r'rt-[0-9a-f]{16}|[0-9a-f]{32}|'
    r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}'
)


class TopicRoute(Enum):
    HUMAN = 'human'        # a human turn committed here: the ordinary keyed lane
    WAKE = 'wake'          # a relay wake opened it and no human turn has committed since
    EMPTY = 'empty'        # a route with no transcript and no admission: nothing to protect
    EXISTING = 'existing'  # an older session with its own history: stays on its existing route


WAKEABLE = frozenset({TopicRoute.WAKE, TopicRoute.EMPTY})

# One relay wake at a time per topic, so two wakes on a sessionless topic cannot both create it
# and a refused wake cannot take back a route a concurrent wake is about to use.
_topic_locks = weakref.WeakValueDictionary()


def _topic_lock(authority, key):
    lock = _topic_locks.get((authority.profile_id, key))
    if lock is None:
        lock = _topic_locks[(authority.profile_id, key)] = asyncio.Lock()
    return lock


def correlation_valid(value):
    return isinstance(value, str) and _CORRELATION.fullmatch(value) is not None


def _positive_id(value):
    return isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,18}', value) is not None


def origin_allowed(origin):
    # No caller-supplied sender, transport hints, message anchor, or delegated grant.
    return (set(origin) == {'platform', 'chat_type', 'chat_id', 'thread_id'}
            and origin['platform'] == 'telegram' and origin['chat_type'] == 'dm'
            and _positive_id(origin['chat_id']) and _positive_id(origin['thread_id']))


def _topic(source):
    if (source is not None and source.platform == Platform.TELEGRAM and source.chat_type == 'dm'
            and _positive_id(source.chat_id) and _positive_id(source.thread_id)
            and source.user_id == source.chat_id and not source.delivered_via_upstream_relay
            and not source.role_authorized):
        return source.chat_id, source.thread_id
    return None


def classify(authority, entry):
    """Which lane *entry*'s topic is on. Only a topic a relay wake opened, or one with nothing in it
    at all, may be woken: a session with history of its own (a pre-ledger or non-relay turn) stays
    on the route it already has. Reads state.db, so it runs off the loop."""
    from gateway.session_automation import committed_route_envelope
    from hermes_state_runtime import latest_session_admission

    if committed_route_envelope(authority, entry) is not None:
        return TopicRoute.HUMAN
    owner = authority.logical_owner(entry.session_id)
    # The newest admission decides: a relay wake that a later non-relay admission (without
    # connector provenance) followed no longer owns the topic.
    newest = latest_session_admission(authority.db, session_id=owner, accept=lambda payload: True)
    if newest is not None:
        return TopicRoute.WAKE if _is_relay_topic(newest['payload']) else TopicRoute.EXISTING
    row = authority.db.get_session(entry.session_id) or {}
    return TopicRoute.EXISTING if row.get('message_count') else TopicRoute.EMPTY


def _is_relay_topic(payload):
    return ((payload.get('native_text_v1') or {}).get('automation') or {}).get('relay_topic') is True


def human_first(owner):
    """Write-transaction guard: any admission on the topic that is not a relay wake (a human turn
    that committed after the wake looked at the topic) wins it. The note then takes the keyed lane
    instead of a relay-topic envelope."""
    def guard(conn):
        if conn.execute(
                "SELECT 1 FROM session_admissions WHERE target_session_id=? "
                "AND COALESCE(json_extract(payload_json, '$.native_text_v1.automation.relay_topic'), 0) != 1 LIMIT 1",
                (owner,)).fetchone() is not None:
            raise RuntimeStoreError('admission_conflict', field='human_first')
    return guard


def no_twin(key, owner, other_identity):
    """Write-transaction guard: this wake already committed under the other lane's identity (an
    origin wake and a keyed retry of one correlation overlap), so this write is a duplicate, not a
    second note. The caller settles it from the ledger."""
    def guard(conn):
        if conn.execute(
                'SELECT 1 FROM session_admissions WHERE principal_id=? AND target_session_id=? '
                'AND request_id=? LIMIT 1', ('automation:' + key, owner, other_identity)).fetchone() is not None:
            raise RuntimeStoreError('duplicate', field='twin')
    return guard


class TopicGuard:
    """Keep the concrete route stable through commit and run ledger checks inside SQLite."""

    def __init__(self, *checks):
        self.checks = tuple(check for check in checks if check is not None)

    def __call__(self, conn):
        for check in self.checks:
            check(conn)

    def commit(self, store, key, expected, write):
        # Reset publishes the new binding before ending the old row. Take the flight in the
        # write worker, before SQLite, so we never acquire the index lock inside a transaction.
        with store.exclusive_route(key):
            if store.peek_session_id(key) != expected:
                raise RuntimeStoreError('admission_conflict', field='automation_target_rebound')
            return write()


def _other_identity(request_id):
    """The same wake's identity on the other lane (origin ``relay-topic`` / keyed ``plugin``)."""
    identity = json.loads(request_id)
    if identity[0] == 'relay-topic':
        return json.dumps(['plugin', PRODUCER, identity[1], identity[2]], separators=(',', ':'))
    return json.dumps(['relay-topic', identity[2], identity[3]], separators=(',', ':'))


def _retire_identity(conn, admission_id):
    """Free a copy's (principal, target, request) identity once it can no longer run, so the live copy
    of the same wake may later move onto its conversation. The suffix keeps the original readable."""
    conn.execute("UPDATE session_admissions SET request_id=request_id || '~' || admission_id "
                 "WHERE admission_id=?", (admission_id,))


def _move_write(authority, row, old_owner, new_owner, new_session_id):
    """Move the queued note *row* from *old_owner*'s FIFO to *new_owner*'s in one transaction: the
    same admission (id, seq, correlation), its target, lineage, owner and digest re-keyed.
    'moved', 'gone' (claimed or settled meanwhile), 'duplicate' (the same wake is live on the new
    conversation, so this copy retires and that one runs) or 'full' (the new conversation's FIFO is
    at its cap: nothing changed, retry once it drains). A copy of the wake cancelled there unrun
    never counts: its identity is freed and this one moves."""
    from copy import deepcopy
    from hermes_state_keys import admission_fingerprint
    from hermes_state_runtime import ADMISSION_QUEUE_MAX, _epoch

    def write(conn):
        _epoch(conn, authority.epoch)
        if not conn.execute('SELECT 1 FROM sessions WHERE id=? AND ended_at IS NULL', (new_session_id,)).fetchone():
            raise RuntimeStoreError('admission_conflict', field='session_ended')
        current = conn.execute("SELECT status, target_session_id FROM session_admissions WHERE admission_id=?",
                               (row['admission_id'],)).fetchone()
        if current is None or current[0] != 'queued' or current[1] != old_owner:
            return 'gone'
        for identity in (row['request_id'], _other_identity(row['request_id'])):
            twin = conn.execute('SELECT admission_id, status, outcome FROM session_admissions WHERE principal_id=? '
                                'AND target_session_id=? AND request_id=?',
                                (row['principal_id'], new_owner, identity)).fetchone()
            if twin is None:
                continue
            if (twin[1], twin[2]) == ('terminal', 'cancelled'):
                _retire_identity(conn, twin[0])
                continue
            conn.execute("UPDATE session_admissions SET status='terminal',outcome='cancelled' "
                         "WHERE admission_id=? AND status='queued'", (row['admission_id'],))
            _retire_identity(conn, row['admission_id'])
            return 'duplicate'
        queued = conn.execute("SELECT COUNT(*) FROM session_admissions WHERE target_session_id=? AND status='queued'",
                              (new_owner,)).fetchone()[0]
        if queued >= ADMISSION_QUEUE_MAX:
            return 'full'
        payload = deepcopy(row['payload'])
        payload['native_text_v1']['automation']['owner'] = new_owner
        digest = admission_fingerprint(canonical_target=new_owner, payload={'input': payload, 'intent': row['intent']})
        conn.execute("UPDATE session_admissions SET target_session_id=?,lineage_json=?,payload_json=?,payload_digest=? "
                     "WHERE admission_id=? AND status='queued'",
                     (new_owner, json.dumps([new_owner]), json.dumps(payload), digest, row['admission_id']))
        for sid in (old_owner, new_owner):
            conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (sid,))
        return 'moved'
    return authority.db._execute_write(write, session_ids=(old_owner, new_owner))


def topic_note(row):
    """Whether *row* is a session-relay note into a Telegram DM topic: its principal is the topic's
    route and its identity a wake's, pinned or not."""
    envelope = (row.get('payload') or {}).get('native_text_v1') or {}
    return row['principal_id'] == 'automation:' + str(envelope.get('route')) and str(row['request_id']).startswith('[')


def follows(row):
    """Whether the queued *row* is an unpinned topic note: it belongs to its topic, not to the
    conversation the topic routed to when it was accepted."""
    automation = ((row.get('payload') or {}).get('native_text_v1') or {}).get('automation') or {}
    return automation.get('follows_topic') is True and topic_note(row)


def relay_note(row):
    """Whether *row* is this relay's note into a topic, pinned or not, on either lane."""
    if not topic_note(row):
        return False
    identity = json.loads(row['request_id'])
    return identity[0] == 'relay-topic' or identity[:2] == ['plugin', PRODUCER]


# A copy of the wake that never ran: cancelled before any claim gave it a generation.
_UNRUN = "status='terminal' AND outcome='cancelled' AND generation IS NULL"


def _ran_elsewhere(conn, row):
    """Whether another copy of *row*'s wake (either lane's identity, any conversation) was claimed:
    a wake runs once, so this copy must not."""
    identities = (row['request_id'], _other_identity(row['request_id']))
    return conn.execute(
        f"SELECT 1 FROM session_admissions WHERE principal_id=? AND request_id IN (?,?) AND admission_id!=? "
        f"AND status!='queued' AND NOT ({_UNRUN}) LIMIT 1",
        (row['principal_id'], *identities, row['admission_id'])).fetchone() is not None


def _retire_if_ran(authority, row, session_id):
    """Cancel and retire the queued *row* on *session_id* when another copy of its wake already ran."""
    from hermes_state_runtime import _epoch

    def write(conn):
        _epoch(conn, authority.epoch)
        current = conn.execute('SELECT status, target_session_id FROM session_admissions WHERE admission_id=?',
                               (row['admission_id'],)).fetchone()
        if current is None or tuple(current) != ('queued', session_id) or not _ran_elsewhere(conn, row):
            return False
        conn.execute("UPDATE session_admissions SET status='terminal',outcome='cancelled' "
                     "WHERE admission_id=? AND status='queued'", (row['admission_id'],))
        _retire_identity(conn, row['admission_id'])
        return True
    return authority.db._execute_write(write, session_ids=(session_id,))


class NoteDeferred(Exception):
    """The topic's current conversation cannot take the note yet (its FIFO is at the cap): nothing
    changed, and the drain retries with its storage backoff."""


class Retarget(Enum):
    MOVED = 'moved'  # moved, gone, retired as a duplicate, or the route changed again: re-read
    STAY = 'stay'    # the topic names this FIFO: the head's refusal is about something else
    REFUSE = 'refuse'  # a pinned note whose topic left its conversation: refuse it, never move it
    NONE = 'none'    # not a topic note


def claim_while_routed(authority, ref, row, claim):
    """*claim*, run in the route's flight when *row* is a relay note, pinned or not: only while the
    topic still routes to *ref*'s live (unsuspended) conversation and no other copy of the wake ran.
    Every copy of one wake claims under the same flight, so two copies never both start. Any other
    row's claim is unchanged."""
    if not relay_note(row):
        return claim
    store, key = authority.runner.session_store, row['payload']['native_text_v1']['route']

    def guarded():
        with store.exclusive_route(key):
            entry = store.lookup_by_session_key(key)
            if (entry is None or entry.suspended
                    or authority.logical_owner(entry.session_id) != ref.session_id):
                raise RuntimeStoreError('admission_conflict', field='automation_target_rebound')
            with authority.db._read_ctx() as conn:
                if _ran_elsewhere(conn, row):
                    raise RuntimeStoreError('admission_conflict', field='wake_ran')
            return claim()
    return guarded


async def retarget(authority, ref, row):
    """The single owner of a topic note's destination: its own drain, when the topic no longer
    routes to the FIFO holding it (a /new, a failed switch's restore, a handoff's release, a
    suspension, an ended row's recovery). Under the topic lock and the route's flight, the SAME row
    moves to the topic's current conversation (opened if the topic has none or it is suspended),
    which then drains it. Nothing is admitted twice or cancelled unrun. A held writer raises for the
    drain's storage retry to repeat, and a full destination FIFO raises :class:`NoteDeferred`.
    A pinned note never moves: once its topic left the pinned conversation it is refused, so it
    never strands the notes behind it."""
    from gateway.session import SessionSource
    from gateway.session_authority import LiveSession
    from gateway.session_contract import SessionRef
    from gateway.session_runtime_workers import tracked_write
    from gateway.session_store_async import run_store_call

    if not relay_note(row):
        return Retarget.NONE
    envelope = row['payload']['native_text_v1']
    key, runner = envelope['route'], authority.runner
    source = SessionSource.from_dict(envelope['source'])
    if _topic(source) is None or runner._session_key_for_source(source) != key:
        return Retarget.NONE
    store = runner.session_store
    async with _topic_lock(authority, key):
        def retire():
            with store.exclusive_route(key):
                return _retire_if_ran(authority, row, ref.session_id)
        if await tracked_write(authority, retire):
            # Another copy of this wake already ran (a retry on the conversation a rollback left):
            # this one never runs.
            authority._settle_cancelled(ref, row['admission_id'])
            return Retarget.MOVED
        entry = await run_store_call(store.settled_live_route, key)
        if not follows(row):
            here = (entry is not None and not entry.suspended
                    and await run_store_call(authority.logical_owner, entry.session_id) == ref.session_id)
            return Retarget.STAY if here else Retarget.REFUSE
        reopened = entry is None or entry.suspended
        if reopened:
            previous = entry.session_id if entry is not None else None
            entry, _created = await runner.async_session_store.open_route(source, touch_activity=False)
            if entry.session_id != previous:
                await clear_boundary(runner, entry)
                await bind_kept(runner, source, entry)
        owner = await run_store_call(authority.logical_owner, entry.session_id)
        if owner == ref.session_id:
            # The topic names this FIFO: re-read it once this call reopened the route, else the
            # head's refusal is about something other than the route.
            return Retarget.MOVED if reopened else Retarget.STAY
        if owner not in authority.sessions:
            authority.sessions[owner] = LiveSession(runner._restored_source(entry), key)

        def move():
            with store.exclusive_route(key):
                if store.peek_session_id(key) != entry.session_id:
                    return 'rebound'
                return _move_write(authority, row, ref.session_id, owner, entry.session_id)
        outcome = await tracked_write(authority, move)
    if outcome == 'full':
        raise NoteDeferred(owner)
    if outcome == 'moved':
        logger.info('Topic note %s moved with route %s to %s', row['admission_id'], key, entry.session_id)
        authority._schedule(SessionRef(authority.profile_id, owner))
    elif outcome == 'duplicate':
        authority._settle_cancelled(ref, row['admission_id'])
    return Retarget.MOVED


async def clear_boundary(runner, entry):
    """A conversation this relay opened on a topic starts with none of the topic's earlier live
    permissions: a /yolo or pending approvals keyed by the route, which a reset would have cleared."""
    from gateway.session_store_async import run_store_call
    runner._clear_session_boundary_security_state(entry.session_key, persist_yolo=False)
    await run_store_call(runner._persist_boundary_yolo_clear, entry.session_key)


async def bind_kept(runner, source, entry):
    """Once a note keeps the route this relay opened, the topic's binding names it, so a later turn
    never heals back to an ended predecessor. Written in the route's flight while the route still
    names *entry*: a /new or switch that moved the topic since owns the binding, and a route given
    back is never bound."""
    from gateway.session_store_async import run_store_call
    if not runner._is_telegram_topic_lane(source):
        return
    store = runner.session_store

    def bind():
        with store.exclusive_route(entry.session_key):
            if store.peek_session_id(entry.session_key) == entry.session_id:
                runner._record_telegram_topic_binding(source, entry)
    await run_store_call(bind)


def live_session(session_id):
    """Do not inherit permissions from a route that ended before the write."""
    def guard(conn):
        if not conn.execute('SELECT 1 FROM sessions WHERE id=? AND ended_at IS NULL', (session_id,)).fetchone():
            raise RuntimeStoreError('admission_conflict', field='session_ended')
    return guard


# A reset can win before ownership validation or after it, at the write guard.
STALE_TARGET = frozenset({'automation_target_rebound', 'session_ended'})


class TopicEnded(Exception):
    """The topic's session ended before the note was written; the topic's dispatch reopens it."""


# The reclaim runs on the delivery's path, so it waits for the state.db writer only briefly: a held
# writer refuses it and the background retry below takes over. It never holds the route store's
# lock while it waits, so routing lookups do not queue behind it.
_RECLAIM_PATIENCE_S = 0.25


def _release_unadmitted(authority, key, session_id):
    """Take back a route this wake created when its admission was refused, so no empty session is
    left for the topic. A per-key flight excludes recovery while the row is removed transactionally.
    An admission that committed first keeps both, one that comes after finds the
    row gone and is refused instead of landing on a dropped route."""
    store = authority.runner.session_store
    if not store.release_untouched_route(
            key, session_id,
            reclaim=lambda: authority.db.discard_unused_session(session_id, patience_s=_RECLAIM_PATIENCE_S)):
        return None
    return authority.logical_owner(session_id)


def _forget(authority, owner):
    """Drop a reclaimed route's live entry: authority.sessions is the owner loop's."""
    if owner is not None:
        authority.sessions.pop(owner, None)


async def _release_until_done(authority, key, session_id):
    """Rerun the reclaim for as long as the writer stays held: a lock refuses it before anything
    changes, so a rerun is safe. It ends once the route is gone or taken by another caller. The
    empty route is wakeable meanwhile, so a note that arrives first uses it."""
    from gateway.session_store_async import run_store_call
    delay = 0.5
    while True:
        try:
            _forget(authority, await run_store_call(_release_unadmitted, authority, key, session_id))
            return
        except (sqlite3.OperationalError, RouteRemovalUnconfirmed) as exc:
            if not reclaim_retryable(exc):
                logger.warning('Relay topic wake refused; its empty route stays', exc_info=True)
                return
        await asyncio.sleep(delay)
        delay = min(delay * 2, 30.0)


async def reclaim(runner, authority, key, session_id):
    """Give back the route a refused wake opened. A writer that is held, now or when this first
    tries, moves the work off the delivery's path, where it waits without a deadline."""
    from gateway.session_store_async import run_store_call
    try:
        _forget(authority, await run_store_call(_release_unadmitted, authority, key, session_id))
        return
    except (sqlite3.OperationalError, RouteRemovalUnconfirmed) as exc:
        if not reclaim_retryable(exc):
            logger.warning('Relay topic wake refused; its empty route stays', exc_info=True)
            return
    task = asyncio.get_running_loop().create_task(_release_until_done(authority, key, session_id))
    runner._background_tasks.add(task)
    task.add_done_callback(runner._background_tasks.discard)


def reclaim_retryable(exc):
    """Whether the reclaim should retry: the writer was held, or the route's removal
    did not reach state.db and still needs a routing save."""
    return isinstance(exc, RouteRemovalUnconfirmed) or lock_refusal(exc)


def lock_refusal(exc):
    """Whether *exc* is the state.db writer staying held: the write was refused or rolled back, so
    nothing committed. Any other storage error may follow a commit and stays indeterminate."""
    from gateway.session_authority import AdmissionStorageBusy
    return isinstance(exc, AdmissionStorageBusy) or (
        isinstance(exc, sqlite3.OperationalError) and is_sqlite_lock_error(exc))


class _Copy(NamedTuple):
    admission_id: str
    target: str
    text: Optional[str]
    unrun: bool  # cancelled before it ever ran


def _copies(authority, key, identities):
    """Every copy of this wake in the ledger, on any conversation, under either lane's identity."""
    with authority.db._read_ctx() as conn:
        rows = conn.execute(
            f"SELECT admission_id, target_session_id, payload_json, ({_UNRUN}) FROM session_admissions "
            f"WHERE principal_id=? AND request_id IN (?,?) ORDER BY seq",
            ('automation:' + key, *identities)).fetchall()
    return [_Copy(row[0], row[1], json.loads(row[2]).get('text'), bool(row[3])) for row in rows]


def _held(authority, key, owner, identities, content):
    """``(adopted, reason, admission_id)`` for a retry of this wake, or None when nothing holds it.
    Other text under a correlation any live copy carries is a conflict, wherever that copy is. The
    ledger's identity is (principal, target, request), so only *owner*, the topic's current
    conversation, can adopt it: a copy elsewhere is deduplicated when one of them claims (no two
    copies of a wake ever both run). A copy here that was cancelled before it ran is reported
    cancelled, never adopted."""
    copies = _copies(authority, key, identities)
    if any(copy.text != content for copy in copies if not copy.unrun):
        return False, 'admission_conflict', None
    here = sorted((copy for copy in copies if copy.target == owner), key=lambda copy: copy.unrun)
    if not here:
        return None
    if here[0].unrun:
        return False, 'cancelled', None
    if here[0].text != content:
        return False, 'admission_conflict', None
    return True, 'adopted', here[0].admission_id


def _identity(key, delivery):
    return json.dumps(['relay-topic', key, delivery.correlation_id], separators=(',', ':'))


def _keyed_identity(key, delivery):
    """The same wake's identity on the keyed lane: a plugin admission, so it waits for the session's
    background work like any plugin note, yet stable across retries."""
    return json.dumps(['plugin', PRODUCER, key, delivery.correlation_id], separators=(',', ':'))


async def settle_held(authority, delivery, key, session_id, content):
    """Settle a retry of a wake that already committed, whichever lane took it: True when the same
    note is adopted, False when the correlation ID was used for other text, None when nothing is
    held and the note still has to be admitted."""
    from gateway.session_store_async import run_store_call

    def read():
        return _held(authority, key, authority.logical_owner(session_id),
                     (_identity(key, delivery), _keyed_identity(key, delivery)), content)
    held = await run_store_call(read)
    if held is None:
        return None
    delivery.session_key, delivery.session_id = key, session_id
    delivery.started = True
    accepted, reason, admission_id = held
    delivery.finish(accepted, reason, admission_id=admission_id)
    return accepted


def _authorized(runner, source, adapter):
    return (_topic(source) is not None and adapter is not None
            and getattr(adapter, 'platform', None) == Platform.TELEGRAM
            and runner._delivery_adapter_for(source) is adapter
            and runner._plugin_injection_authorized(source, plugin_id=PRODUCER, target='Telegram DM topic'))


async def recover_keyed(runner, source, key, content, plugin_home, pinned):
    """A cached key may outlive the conversation. Only an unpinned note follows the topic."""
    from hermes_cli.plugin_injection import active_delivery

    delivery = active_delivery()
    if pinned or runner._session_key_for_source(source) != key:
        if delivery is not None:
            delivery.finish(False, 'session_mismatch')
        return False
    if delivery is not None and not correlation_valid(delivery.producer_correlation_id):
        delivery.finish(False, 'invalid_correlation')
        return False
    return await dispatch(runner, source, content, plugin_home, scheduled=delivery is None)


async def dispatch(runner, source, content, plugin_home, *, scheduled=False):
    """Retry only a proven pre-insert loss, after releasing the topic lock."""
    from hermes_cli.plugin_injection import active_delivery

    for attempt in range(2):
        try:
            return await _dispatch_once(runner, source, content, plugin_home, scheduled=scheduled)
        except TopicEnded:
            if attempt:
                if delivery := active_delivery():
                    delivery.finish(False, 'session_ended')
                return False


async def _dispatch_once(runner, source, content, plugin_home, *, scheduled=False):
    from hermes_cli.plugin_injection import active_delivery

    delivery = active_delivery()
    if delivery is None and not scheduled:
        return False
    if not runner._plugin_injection_accepting():
        if delivery is not None:
            delivery.finish(False, 'gateway_draining')
        return False
    async with runner._plugin_injection_scope(source, home=plugin_home):
        authority = active_authority(runner)
        adapter = runner._delivery_adapter_for(source)
        if authority is None or not _authorized(runner, source, adapter):
            if delivery is not None:
                delivery.finish(False, 'not_authorized')
            return False
        key = runner._session_key_for_source(source)
        async with _topic_lock(authority, key):
            accepted, entry, created = await _dispatch_locked(runner, authority, adapter, source, key, content,
                                                              plugin_home, delivery)
            if accepted and created:
                await bind_kept(runner, source, entry)
            return accepted


async def _dispatch_locked(runner, authority, adapter, source, key, content, plugin_home, delivery):
    """``(accepted, entry, created)`` for one note under the topic lock."""
    from gateway.session_store_async import run_store_call
    entry = await run_store_call(runner.session_store.settled_live_route, key)
    created = False
    if entry is None:
        # Only the store operation that published the route owns it: a route a human opened
        # meanwhile, joined in flight, or recovered from state.db is never this wake's to take back.
        entry, created = await runner.async_session_store.open_route(source, touch_activity=False)
        if created:
            await clear_boundary(runner, entry)
    if delivery is None:
        # The mailbox schedules without a receipt and owns retries on the keyed lane.
        try:
            accepted = await _keyed_lane(runner, key, content, plugin_home, entry)
        except Exception as exc:
            # A held writer committed nothing: give back the route it opened, then let the
            # mailbox retry. Any other failure may follow a commit, so the route stays.
            if created and lock_refusal(exc):
                await reclaim(runner, authority, key, entry.session_id)
            raise
        if created and not accepted:
            await reclaim(runner, authority, key, entry.session_id)
        return accepted, entry, created
    if not created:
        if (settled := await settle_held(authority, delivery, key, entry.session_id, content)) is not None:
            return settled, entry, created
        if await run_store_call(classify, authority, entry) not in WAKEABLE:
            # A human turn, or an older session, already owns this topic: keep its route.
            return await _keyed_lane(runner, key, content, plugin_home, entry), entry, created
    return await _admit(runner, authority, adapter, source, key, entry, content, plugin_home, created), entry, created


def committed_source(authority, entry, source):
    """*source* with the chat and sender fields of the topic's committed human turn, when there is
    one. A route a wake opened stores a nameless origin, while a keyed admission is compared with the
    committed human source, which carries the names Telegram sends. The admission still revalidates
    it against the live connector."""
    from gateway.session import SessionSource
    from gateway.session_automation import route_rebound, wake_route_envelope
    from gateway.session_identity import replace_source

    envelope = wake_route_envelope(authority, entry)
    if envelope is None or route_rebound(entry, envelope):
        return source
    stored = SessionSource.from_dict(envelope['source'])
    fields = {name: getattr(stored, name) for name in envelope['source'] if name not in ('platform', 'message_id')}
    return replace_source(source, **fields)


class KeyedRoute(NamedTuple):
    """What a session-relay note into a Telegram DM topic carries on the keyed lane, whoever sent it
    there. *source* has the committed human turn's names. *identity* is the wake's own, so a retry
    is the same admission, not a new note. *guard* refuses the write once the origin wake's twin
    committed. *settled* is the outcome of a retry that already committed, else None. *refusal* is
    set for a note into a wakeable topic without a valid correlation ID: without it a retry has no
    identity, so it could run twice."""
    source: object
    identity: Optional[str] = None
    settled: Optional[bool] = None
    guard: Optional[Callable] = None
    refusal: Optional[str] = None


async def committed_names(runner, authority, key, source):
    """*source* with the names of the topic's committed human turn, read now."""
    from gateway.session_store_async import run_store_call

    entry = await runner.async_session_store.lookup_by_session_key(key)
    if entry is None:
        return source
    return await run_store_call(committed_source, authority, entry, source)


async def keyed_route(runner, authority, delivery, key, session_id, content, source):
    from gateway.session_store_async import run_store_call

    if _topic(source) is None:
        return KeyedRoute(source)
    source = await committed_names(runner, authority, key, source)
    live = live_session(session_id)
    if delivery is None:
        # Legacy keyed injection is scheduled without a dispatch receipt. The mailbox owns
        # retries here, so keep the gateway's ordinary per-injection identity.
        return KeyedRoute(source, guard=TopicGuard(live))
    if not correlation_valid(delivery.producer_correlation_id):
        entry = await runner.async_session_store.lookup_by_session_key(key)
        wakeable = entry is not None and await run_store_call(classify, authority, entry) in WAKEABLE
        return KeyedRoute(source, guard=TopicGuard(live), refusal='invalid_correlation' if wakeable else None)
    if (settled := await settle_held(authority, delivery, key, session_id, content)) is not None:
        return KeyedRoute(source, settled=settled)
    owner = await run_store_call(authority.logical_owner, session_id)
    return KeyedRoute(source, _keyed_identity(key, delivery), None,
                      TopicGuard(no_twin(key, owner, _identity(key, delivery)), live))


async def settle_failure(authority, delivery, key, session_id, content, reason):
    """Settle a refusal that proves nothing committed, unless the same wake already did (adopted,
    or refused when its correlation ID carried other text). Returns whether it was accepted."""
    if delivery.receipt is None and await settle_held(authority, delivery, key, session_id, content) is None:
        delivery.session_key, delivery.session_id = key, session_id
        delivery.finish(False, reason)
    return delivery.receipt.accepted


async def _keyed_lane(runner, key, content, plugin_home, entry):
    """The topic's ordinary keyed lane; its admission settles its own refusals."""
    return await runner._dispatch_plugin_message_injection(
        session_key=key, content=content, plugin_id=PRODUCER, plugin_home=plugin_home,
        expected_session_id=entry.session_id, topic_locked=True)


async def _admit(runner, authority, adapter, source, key, entry, content, plugin_home, created):
    from hermes_cli.plugin_injection import active_delivery
    from gateway.session_authority import AdmissionStorageBusy
    from gateway.session_store_async import run_store_call

    delivery = active_delivery()
    event = MessageEvent(text=content, source=source, internal=True, allow_gateway_control=False,
                         metadata={'gateway_session_key': key, 'gateway_session_id': entry.session_id})
    identity = _identity(key, delivery)
    delivery.session_key, delivery.session_id = key, entry.session_id
    delivery.started = True
    owner = await run_store_call(authority.logical_owner, entry.session_id)
    guard = TopicGuard(human_first(owner), no_twin(key, owner, _keyed_identity(key, delivery)),
                    live_session(entry.session_id))
    try:
        receipt = await authority.admit_automation(adapter, event, identity, relay_topic=True, authorize_write=guard,
                                                   follows_topic=True)
    except (RuntimeStoreError, AdmissionStorageBusy, sqlite3.OperationalError) as exc:
        if getattr(exc, 'field', None) in STALE_TARGET:
            raise TopicEnded(key) from exc
        if getattr(exc, 'field', None) == 'human_first':
            return await _keyed_lane(runner, key, content, plugin_home, entry)
        if not isinstance(exc, RuntimeStoreError) and not lock_refusal(exc):
            raise  # an arbitrary storage failure may follow a commit: indeterminate, route kept
        # Nothing committed unless the same wake already did (settled from the ledger). The route
        # this wake created goes back only while nothing was admitted or touched there.
        reason = exc.reason if isinstance(exc, RuntimeStoreError) else 'storage_busy'
        accepted = await settle_failure(authority, delivery, key, entry.session_id, content, reason)
        if created and not accepted:
            await reclaim(runner, authority, key, entry.session_id)
        return accepted
    delivery.finish(True, 'adopted', admission_id=receipt.admission_id)
    return True


def _same_route(left, right):
    """Whether two sources name one route. Chat and sender names are display fields: a human who
    opened the route carries Telegram's, the wake's origin has none."""
    from gateway.session_automation import _route_identity

    def identity(source):
        return {name: value for name, value in _route_identity(source).items()
                if name not in ('chat_name', 'user_name')}
    return identity(left) == identity(right)


def snapshot(authority, adapter, event, identity, entry, owner):
    runner = authority.runner
    source = runner._restored_source(entry)
    if not _authorized(runner, source, adapter) or _topic(source) != _topic(event.source):
        raise RuntimeStoreError('permission_denied')
    if (not _same_route(source, event.source)
            or runner._session_key_for_source(source) != entry.session_key):
        raise RuntimeStoreError('admission_conflict')
    encoded = source.to_dict()
    encoded.pop('message_id', None)
    encoded['is_bot'] = False
    return {'text': event.text, 'native_text_v1': {
        'source': encoded, 'route': entry.session_key, 'timestamp': '1970-01-01T00:00:00+00:00',
        'event': {'message_id': identity, 'allow_gateway_control': False, 'reply_expected': False},
        'automation': {'identity': identity, 'owner': owner, 'relay_topic': True},
        'absorbed_synthetic': [],
    }}


def restore_source(runner, stored, route):
    """The topic's own restored origin. The envelope names the topic; the route entry, not the
    stored copy, supplies the receiving-bot identity, so a restart restores it like any route."""
    from copy import copy

    entry = runner.session_store.lookup_by_session_key(route)
    source = runner._restored_source(entry) if entry is not None else None
    if (source is None or _topic(source) is None or _topic(source) != _topic(stored)
            or runner._session_key_for_source(source) != route):
        raise RuntimeStoreError('admission_conflict')
    source = copy(source)
    source.message_id = None
    return source


def check_source(runner, envelope, entry, adapter):
    from gateway.session import SessionSource

    source = runner._restored_source(entry)
    stored = SessionSource.from_dict(envelope['source'])
    if ('provenance' in envelope or not _authorized(runner, source, adapter)
            or _topic(source) != _topic(stored) or envelope['route'] != entry.session_key):
        raise RuntimeStoreError('permission_denied')
    return source
