"""Authority-backed producer receipts; an adapter task is not durable admission."""
import asyncio
import json
import uuid

from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal


async def admit_route_wake_receipt(runner, adapter, source, text, producer, metadata=None, *,
                                   event=None, identity=None, request_id=None, replay=None,
                                   goal_wait_factory=None, check=None, heartbeat_session_id=None,
                                   coalesce=None, stop_epoch=None):
    """Return a committed receipt, or None without borrowing a classic adapter path.

    Strict producers keep their original session pin. On a transient route miss, refresh
    once; automation's owner check and the producer's typed write check retain their fences.
    ``request_id`` names the wake's identity (its replay dedupe; ``replay`` reads created-versus-
    existing); ``goal_wait_factory()`` builds the ``GoalWaitAck`` committed with the admission. ``check()`` runs inside the admission gate and raises
    ``AuthorityRefusal`` to refuse the write (a producer's own fence, such as a pending privacy switch).
    """
    from gateway.session_authorities import active_authority
    from gateway.session_local_recovery import restore_completion_route
    authority = active_authority(runner)
    key = runner._session_key_for_source(source)
    await restore_completion_route(runner, key)  # a closed local session boot left unrestored has no store entry yet
    if authority is None:
        return None
    identity = identity or json.dumps([producer, key, request_id or uuid.uuid4().hex], separators=(',', ':'))
    for attempt in range(2):
        # LiveSession publication belongs to this loop, not the capture worker.
        captured_source = source
        if source.platform == Platform.LOCAL:
            live = authority.sessions.get(source.chat_id)
            if live is None or live.route != key:
                return None
            captured_source = live.source
        wake = await asyncio.to_thread(_capture, authority, adapter, captured_source, text, key, identity,
                                       metadata, event)
        if wake is None:
            return None
        if stop_epoch is not None:
            wake._stop_epoch = stop_epoch  # ty: ignore[missing-attribute]  # transient stop fence
        if heartbeat_session_id is not None:
            wake._heartbeat_session_id = heartbeat_session_id
        try:
            # Refresh the immutable check snapshot for each route retry, outside
            # the writer. The transaction will reject any later durable change.
            goal_wait = None if goal_wait_factory is None else await asyncio.to_thread(goal_wait_factory)
            return await authority.admit_automation(adapter, wake, identity, replay=replay, goal_wait=goal_wait,
                                                    check=check, **({"coalesce": coalesce} if coalesce is not None else {}))
        except AuthorityRefusal as exc:
            if exc.reason != 'not_found' or attempt:
                raise
    return None


def _capture(authority, adapter, source, text, key, identity, metadata, event):
    from gateway.session_automation import committed_route_envelope, route_rebound
    from gateway.session_envelope import restore_native
    from gateway.session_synthetic import project_synthetic, restore_synthetic
    runner = authority.runner
    from gateway.session_detached import detached_route_of, route_entry
    entry = route_entry(authority, key)
    if entry is None:
        return None
    if source.platform != Platform.LOCAL and not detached_route_of(source):
        envelope = committed_route_envelope(authority, entry)
        if envelope is None:
            return None
        source = (runner._restored_source(entry) if route_rebound(entry, envelope) else
                  restore_native({'text': text, 'native_text_v1': {
                      k: v for k, v in envelope.items() if k != 'media'}}, runner).source)
    wake = MessageEvent(text=text, message_type=MessageType.TEXT, source=source, internal=True,
                        message_id=identity, metadata=dict(metadata or {}))
    if event is not None and (synthetic := project_synthetic(event)) is not None:
        restore_synthetic(wake, synthetic)
        wake._goal_round = getattr(event, '_goal_round', None)
        wake.reply_expected = event.reply_expected
        wake.inherit_channel_pin = event.inherit_channel_pin
    strict = wake.metadata.get('gateway_session_strict')
    pinned = wake.metadata.get('gateway_session_id')
    if strict and pinned:
        if not compression_ancestor(authority_persistence(authority), pinned, entry.session_id):
            raise AuthorityRefusal('admission_conflict', field='goal_session')
    if wake.metadata.get('goal_waiting_since'):
        # Canonical root pins keep a retry's payload stable even when compression
        # migrated the wait between the two producer observations.
        owner = authority.logical_owner(pinned)
        wake.metadata.update(gateway_session_id=owner, goal_continuation_session_id=owner,
                             goal_continuation_created_at=wake.metadata.get(
                                 'goal_wait_decision_at', wake.metadata['goal_waiting_since']))
    wake.metadata['gateway_session_key'] = key
    if not strict:
        wake.metadata['gateway_session_id'] = entry.session_id
    return wake


def compression_ancestor(store, stamped, session_id):
    """Only compression may carry a queued wake into a different running session: *stamped* is
    *session_id* itself or one of its compression ancestors (never a branch, delegate or reset edge)."""
    if not session_id or stamped == session_id:
        return True
    lineage = store.lineage.lineage(session_id)
    return session_id in lineage and stamped in lineage[:lineage.index(session_id)]
