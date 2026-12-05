"""Opt-in resolution of a lost native chat turn, never execution of its input."""
import asyncio
import logging

from gateway.bot_peer_notices import automatic_notices_allowed
from gateway.config import Platform
from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)
NOTICE = ('An interrupted turn was not re-run. Its actions may have taken effect; '
          'your saved messages can now continue.')
_NOTICE_TIMEOUT_S = 5


def _enabled(authority):
    runner = authority.runner
    registry = getattr(runner, 'session_authorities', None)
    profile = registry.profile_name(authority) if registry is not None else None
    config = ((getattr(runner, '_profile_configs', None) or {}).get(profile) if profile is not None
              else getattr(runner, 'config', None))
    return getattr(config, 'auto_discard_lost_chat_turns', False) is True


def eligible(authority, live, row):
    """Only ordinary native chat input. Keep other producers and ambiguous merges on their own paths."""
    if not _enabled(authority) or live is None or live.detached:
        return False
    payload = row['payload']
    native = payload.get('native_text_v1')
    if (not row['principal_id'].startswith('messaging:') or not isinstance(native, dict)
            or native.get('route') != live.route or 'kanban_card_v1' in payload
            or 'local_automation_v1' in payload
            or any(key in native for key in ('automation', 'webhook_delivery', 'synthetic'))
            or native.get('absorbed_synthetic', []) != []):
        return False
    source = live.source
    return (bool(getattr(source, 'chat_id', None)) and automatic_notices_allowed(source)
            and source.platform not in (Platform.LOCAL, Platform.API_SERVER, Platform.WEBHOOK))


async def settle_lost_chat(authority, ref, live):
    """Resolve the lost head on its authorized route. True asks the drain to re-read the FIFO."""
    if not _enabled(authority) or authority._drain_stopping(ref, live):
        return False
    route_epoch = authority.route_epoch(live.route)
    from gateway.session_authority import admission_row
    admissions = authority_persistence(authority).admissions
    records = await asyncio.to_thread(admissions.list, session_id=ref.session_id)
    row = admission_row(next((record for record in records if record.status == 'unknown'), None))
    if row is None:
        return True  # a concurrent resolver removed the fence after the failed claim
    if not eligible(authority, live, row):
        return False
    from gateway.session_envelope import check_native_route
    runner = authority.runner
    adapter = runner._adapter_for_source(live.source)
    try:
        source, _ = await check_native_route(runner, row['payload'], authority.physical_target(ref),
                                             live.source, adapter)
    except AuthorityRefusal as exc:
        logger.info('Lost chat admission %s still paused (%s)', row['admission_id'], exc.reason)
        return False
    if (not automatic_notices_allowed(source) or authority._drain_stopping(ref, live)
            or authority.route_epoch(live.route) != route_epoch):
        return False
    admission = row['admission_id']
    captured = authority.pending_results.get(admission) if row['owner_epoch'] == authority.epoch else None
    try:
        resolved = await authority.resolve_unknown_as_owner(ref, admission, row['generation'],
                                                            notice=NOTICE, require_unknown=True)
    except AuthorityRefusal as exc:
        if exc.reason in ('stale_generation', 'not_found'):
            current = await asyncio.to_thread(admissions.get, admission_id=admission)
            return current is None or current.status != 'unknown'
        logger.warning('Lost chat admission %s still paused (%s)', admission, exc.reason)
        return False
    if not resolved:  # no durable write, e.g. an incognito session
        return False
    # A retained reply was handed off by the resolver itself. Silence the original delivery
    # waiter rather than sending the same answer through its adapter lifecycle a second time.
    authority.native_waiters.discard(admission)
    await authority._resolve_settled_waiter(admission, None)
    logger.info('Lost chat admission %s on session %s resolved automatically (%s, not replayed)',
                admission, ref.session_id, 'captured result' if captured is not None else 'interrupted')
    if (captured is None and not authority._drain_stopping(ref, live)
            and authority.route_epoch(live.route) == route_epoch):
        await _announce(runner, source, ref.session_id)
    return True


async def _announce(runner, source, session_id):
    # The transcript notice already committed with settlement. Make one bounded chat delivery
    # attempt as well; an unavailable transport must not wedge the FIFO a second time.
    from gateway.run import _interim_metadata
    try:
        deliver = getattr(runner, '_delivery_adapter_for', None)
        adapter = deliver(source) if deliver is not None else None
        if adapter is not None:
            async with asyncio.timeout(_NOTICE_TIMEOUT_S):
                result = await adapter.send(str(source.chat_id), NOTICE,
                                            metadata=_interim_metadata(runner._thread_metadata_for_source(source)))
                if getattr(result, 'success', True) is False:
                    logger.warning('Lost turn notice for session %s was refused by the adapter', session_id)
    except Exception:
        logger.warning('Lost turn notice for session %s could not be sent', session_id, exc_info=True)
