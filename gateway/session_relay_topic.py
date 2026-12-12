"""Session-relay's private Telegram DM topic admission, not a connector event."""
import asyncio
import json
import logging
import re
import sqlite3
import weakref
from enum import Enum

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session_authorities import active_authority
from hermes_state_errors import is_sqlite_lock_error
from hermes_state_runtime import RuntimeStoreError

logger = logging.getLogger(__name__)

PRODUCER = 'session-relay'
# Relay's own request-id shape (`rt-` + 16 lowercase hex, relay/internal/route newCorr). The
# correlation ID is the wake's idempotency identity, so a missing or free-form one must never reach
# it: an uncorrelated retry would admit the note twice.
_CORRELATION = re.compile(r'rt-[0-9a-f]{16}')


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


def _release_unadmitted(authority, key, session_id):
    """Take back a route this wake created when its admission was refused, so no empty session is
    left for the topic. The route check and the row removal share the store lock and the row's own
    write transaction: an admission that committed first keeps both, one that comes after finds the
    row gone and is refused instead of landing on a dropped route."""
    store = authority.runner.session_store
    if not store.release_untouched_route(key, session_id,
                                         reclaim=lambda: authority.db.discard_unused_session(session_id)):
        return False
    authority.sessions.pop(authority.logical_owner(session_id), None)
    return True


def _release_when_writable(authority, key, session_id):
    """:func:`_release_unadmitted`, waiting out a held state.db writer: a lock refuses the reclaim
    before it changes anything, so rerunning it once the writer clears is safe. Anything else the
    reclaim raises is not retried."""
    from gateway.session_authority import _patient_write
    return _patient_write(lambda: _release_unadmitted(authority, key, session_id), lambda: None, lambda: None)


def _reclaim_later(runner, authority, key, session_id):
    async def reclaim():
        from gateway.session_authority import AdmissionStorageBusy
        from gateway.session_store_async import run_store_call
        try:
            await run_store_call(_release_when_writable, authority, key, session_id)
        except AdmissionStorageBusy:
            logger.warning('Relay topic wake refused; its empty route stays: state.db stayed locked')
    task = asyncio.get_running_loop().create_task(reclaim())
    runner._background_tasks.add(task)
    task.add_done_callback(runner._background_tasks.discard)


def lock_refusal(exc):
    """Whether *exc* is the state.db writer staying held: the write was refused or rolled back, so
    nothing committed. Any other storage error may follow a commit and stays indeterminate."""
    from gateway.session_authority import AdmissionStorageBusy
    return isinstance(exc, AdmissionStorageBusy) or (
        isinstance(exc, sqlite3.OperationalError) and is_sqlite_lock_error(exc))


def _held(authority, key, owner, identities):
    """(admission id, text) this wake already holds in *owner*, the topic's current conversation,
    under either lane's identity. The ledger's identity is (principal, target, request): a key since
    rebound to another session holds nothing for this wake."""
    with authority.db._read_ctx() as conn:
        for identity in identities:
            row = conn.execute('SELECT admission_id, payload_json FROM session_admissions '
                               'WHERE principal_id=? AND target_session_id=? AND request_id=?',
                               ('automation:' + key, owner, identity)).fetchone()
            if row is not None:
                return row[0], json.loads(row[1]).get('text')
    return None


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
                     (_identity(key, delivery), _keyed_identity(key, delivery)))
    held = await run_store_call(read)
    if held is None:
        return None
    delivery.session_key, delivery.session_id = key, session_id
    delivery.started = True
    if held[1] != content:
        delivery.finish(False, 'admission_conflict')
        return False
    delivery.finish(True, 'adopted', admission_id=held[0])
    return True


def _authorized(runner, source, adapter):
    return (_topic(source) is not None and adapter is not None
            and getattr(adapter, 'platform', None) == Platform.TELEGRAM
            and runner._delivery_adapter_for(source) is adapter
            and runner._plugin_injection_authorized(source, plugin_id=PRODUCER, target='Telegram DM topic'))


async def dispatch(runner, source, content, plugin_home):
    from hermes_cli.plugin_injection import active_delivery
    from gateway.session_store_async import run_store_call

    delivery = active_delivery()
    if delivery is None:
        return False
    if not runner._plugin_injection_accepting():
        delivery.finish(False, 'gateway_draining')
        return False
    async with runner._plugin_injection_scope(source, home=plugin_home):
        authority = active_authority(runner)
        adapter = runner._delivery_adapter_for(source)
        if authority is None or not _authorized(runner, source, adapter):
            delivery.finish(False, 'not_authorized')
            return False
        key = runner._session_key_for_source(source)
        async with _topic_lock(authority, key):
            entry = await runner.async_session_store.lookup_by_session_key(key)
            created = False
            if entry is None:
                # Only the store operation that published the route owns it: a route a human opened
                # meanwhile, joined in flight, or recovered from state.db is never this wake's to take back.
                entry, created = await runner.async_session_store.open_route(source, touch_activity=False)
            if not created:
                if (settled := await settle_held(authority, delivery, key, entry.session_id, content)) is not None:
                    return settled
                if await run_store_call(classify, authority, entry) not in WAKEABLE:
                    # A human turn, or an older session, already owns this topic: keep its route.
                    return await _keyed_lane(runner, authority, delivery, key, content, plugin_home, entry)
            return await _admit(runner, authority, adapter, source, key, entry, content, plugin_home, created)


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


async def keyed_route(runner, authority, delivery, key, session_id, content, source):
    """What a session-relay note into a Telegram DM topic needs on the keyed lane, whoever sent it
    there: (source, identity, settled). The source carries the committed human turn's names, the
    identity is the wake's own (so a retry is the same admission, not a new note) and *settled* is
    the outcome of a retry that already committed, else None. Any other note passes through."""
    from gateway.session_store_async import run_store_call

    if _topic(source) is None:
        return source, None, None
    entry = await runner.async_session_store.lookup_by_session_key(key)
    if entry is not None:
        source = await run_store_call(committed_source, authority, entry, source)
    if delivery is None or not correlation_valid(delivery.correlation_id):
        return source, None, None
    if (settled := await settle_held(authority, delivery, key, session_id, content)) is not None:
        return source, None, settled
    return source, _keyed_identity(key, delivery), None


async def _keyed_lane(runner, authority, delivery, key, content, plugin_home, entry):
    """Admit on the topic's ordinary keyed lane (:func:`keyed_route` gives it the wake's own
    identity) and settle a refusal the lane reported without a receipt."""
    from gateway.session_authority import AdmissionStorageBusy

    try:
        admitted = await runner._dispatch_plugin_message_injection(
            session_key=key, content=content, plugin_id=PRODUCER, plugin_home=plugin_home,
            expected_session_id=entry.session_id)
        reason = delivery.refusal
    except (AdmissionStorageBusy, sqlite3.OperationalError) as exc:
        if not lock_refusal(exc):
            raise
        admitted, reason = False, 'storage_busy'
    if admitted or delivery.receipt is not None or not delivery.started or reason is None:
        return admitted
    # The refusal came before any insert, unless the admission committed and the failure followed.
    if (settled := await settle_held(authority, delivery, key, entry.session_id, content)) is not None:
        return settled
    delivery.finish(False, reason)
    return False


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
    try:
        receipt = await authority.admit_automation(adapter, event, identity, relay_topic=True,
                                                   authorize_write=human_first(owner))
    except (RuntimeStoreError, AdmissionStorageBusy, sqlite3.OperationalError) as exc:
        if getattr(exc, 'field', None) == 'human_first':
            return await _keyed_lane(runner, authority, delivery, key, content, plugin_home, entry)
        if isinstance(exc, sqlite3.OperationalError) and not lock_refusal(exc):
            raise  # an arbitrary storage failure may follow a commit: indeterminate, route kept
        # A refusal settles the delivery, unless the failure followed the commit: then it is adopted.
        # The route this wake created goes back only while nothing was admitted or touched there.
        if await settle_held(authority, delivery, key, entry.session_id, content):
            return True
        delivery.finish(False, getattr(exc, 'reason', 'storage_busy'))
        if created and lock_refusal(exc):
            # The writer is held: the reclaim waits for it off the delivery's path. The empty route
            # is wakeable meanwhile, so a note that arrives first uses it instead of being refused.
            _reclaim_later(runner, authority, key, entry.session_id)
        elif created:
            await run_store_call(_release_unadmitted, authority, key, entry.session_id)
        return False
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
