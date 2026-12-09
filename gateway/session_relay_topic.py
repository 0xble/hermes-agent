"""Session-relay's private Telegram DM topic admission, not a connector event."""
import json
import re

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session_authorities import active_authority
from hermes_state_runtime import RuntimeStoreError

PRODUCER = 'session-relay'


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


def _authorized(runner, source, adapter):
    return (_topic(source) is not None and adapter is not None
            and getattr(adapter, 'platform', None) == Platform.TELEGRAM
            and runner._delivery_adapter_for(source) is adapter
            and runner._plugin_injection_authorized(source, plugin_id=PRODUCER, target='Telegram DM topic'))


async def dispatch(runner, source, content, plugin_home):
    from gateway.session_automation import committed_route_envelope
    from hermes_cli.plugin_injection import active_delivery
    from gateway.session_store_async import run_store_call

    delivery = active_delivery()
    if delivery is None or not runner._plugin_injection_accepting():
        return False
    async with runner._plugin_injection_scope(source, home=plugin_home):
        authority = active_authority(runner)
        adapter = runner._delivery_adapter_for(source)
        if authority is None or not _authorized(runner, source, adapter):
            return False
        key = runner._session_key_for_source(source)
        entry = await runner.async_session_store.lookup_by_session_key(key)
        if entry is not None and await run_store_call(committed_route_envelope, authority, entry):
            # A real message won the race to open the topic. Keep the ordinary keyed lane.
            return await runner._dispatch_plugin_message_injection(
                session_key=key, content=content, plugin_id=PRODUCER, plugin_home=plugin_home,
                expected_session_id=entry.session_id)
        if entry is None:
            entry = await runner.async_session_store.get_or_create_session(source, touch_activity=False)
        event = MessageEvent(text=content, source=source, internal=True, allow_gateway_control=False,
                             metadata={'gateway_session_key': key, 'gateway_session_id': entry.session_id})
        identity = json.dumps(['relay-topic', key, delivery.correlation_id], separators=(',', ':'))
        delivery.session_key, delivery.session_id = key, entry.session_id
        delivery.started = True
        try:
            receipt = await authority.admit_automation(adapter, event, identity, relay_topic=True)
        except RuntimeStoreError as exc:
            if exc.reason in {'queue_full', 'admission_conflict', 'permission_denied', 'invalid_params', 'not_found'}:
                delivery.finish(False, exc.reason)
            return False
        delivery.finish(True, 'adopted', admission_id=receipt.admission_id)
        return True


def snapshot(authority, adapter, event, identity, entry, owner):
    from gateway.session_automation import _route_identity

    runner = authority.runner
    source = runner._restored_source(entry)
    if not _authorized(runner, source, adapter) or _topic(source) != _topic(event.source):
        raise RuntimeStoreError('permission_denied')
    if (_route_identity(source) != _route_identity(event.source)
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
