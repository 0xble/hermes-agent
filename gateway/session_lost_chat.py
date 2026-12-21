"""Route checks for the native lost-turn settlement and retained-answer paths."""
import logging

from gateway.bot_peer_notices import automatic_notices_allowed
from gateway.config import Platform
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)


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


async def verified_chat(authority, ref, rows, live, route_epoch):
    """Only recover a whole execution still owned by the same sender and destination."""
    if not rows or not all(eligible(authority, live, row) for row in rows):
        return False
    if authority._drain_stopping(ref, live) or authority.route_epoch(live.route) != route_epoch:
        return False
    row = rows[0]
    if len(rows) > 1:
        # The claim grouped these as one prompt. Recheck its exact transport
        # identity, sender, provenance and reply destination before using the head.
        from gateway.session_queue_batch import _native_key
        key = _native_key(live, row)
        if key is None or any(_native_key(live, item) != key for item in rows[1:]):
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
    return (automatic_notices_allowed(source) and not authority._drain_stopping(ref, live)
            and authority.route_epoch(live.route) == route_epoch)
