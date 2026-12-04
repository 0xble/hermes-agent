"""Hold foreign automation at the FIFO head while a person is attending the topic.

A relay from another owner, a cron delivery or a Kanban wake can occupy a topic for minutes.
Yielding its FIFO place (``claimable_head``) only helps a message already queued: one arriving
a second after the machine turn was claimed still waits for it. So while the topic is attended
(a genuine message inside the attended idle window, or a pin) such a head waits, unclaimed, until
the topic goes idle or ``HOLD_CAP_S`` passes. The person's next message is claimed ahead of it.

The topic's own delegation and process completions are not held: they answer work the person
started (live-meeting research bubbles up this way). Goal and loop wakes already yield to typed
input and are not held either. A relay titled with the urgent marker goes through at once.
"""
from __future__ import annotations

import json
import logging
import time

from hermes_state_keys import CRON_PRINCIPAL_ID

logger = logging.getLogger(__name__)

HOLD_CAP_S = 600.0  # under session-relay's 15 min readback, so a held note still confirms
_URGENT_MARK = '\U0001F6A8'  # relay's urgent-alert title emoji
_HELD_PRODUCERS = frozenset({'kanban-wake', 'plugin'})


def _producer(row) -> str | None:
    native = (row.get('payload') or {}).get('native_text_v1') or {}
    identity = (native.get('automation') or {}).get('identity')
    try:
        parts = json.loads(identity) if isinstance(identity, str) else None
    except ValueError:
        return None
    if not isinstance(parts, list) or not parts:
        return None
    if parts[0] == 'plugin':
        return 'plugin' if len(parts) > 1 and parts[1] == 'session-relay' else None
    return parts[0] if isinstance(parts[0], str) else None


def _urgent(row) -> bool:
    text = (row.get('payload') or {}).get('text')
    if not isinstance(text, str):
        return False
    return any(line.lstrip().startswith(_URGENT_MARK) for line in text[:600].splitlines()[:3])


def holdable(row) -> bool:
    """A foreign, non-urgent automation row: a relay, cron delivery or Kanban wake."""
    if row.get('principal_id') == CRON_PRINCIPAL_ID:
        return not _urgent(row)
    return _producer(row) in _HELD_PRODUCERS and not _urgent(row)


def _topic_attended(authority, live) -> bool:
    from gateway.run import _load_gateway_config
    from gateway.run_turn_runner_attended import topic_attended
    try:
        return topic_attended(authority.runner, live.route, _load_gateway_config())
    except Exception:
        logger.debug('attended hold check failed for %s', live.route, exc_info=True)
        return False


def hold_head(authority, live, row, *, now: float | None = None) -> bool:
    """True while ``row`` must wait for the attended topic. Releases (and forgets the clock)
    once the topic is idle or the row has waited ``HOLD_CAP_S``."""
    held = authority.attended_holds
    admission_id = row['admission_id']
    if not holdable(row) or not _topic_attended(authority, live):
        held.pop(admission_id, None)
        return False
    clock = time.monotonic() if now is None else now
    since = held.setdefault(admission_id, clock)
    if clock - since >= HOLD_CAP_S:
        held.pop(admission_id, None)
        logger.info('attended hold released %s on %s after %.0fs cap', admission_id, live.route, clock - since)
        return False
    if since == clock:
        logger.info('attended hold: %s waits while %s is attended', admission_id, live.route)
    return True


async def head_waits(authority, live, row) -> bool:
    """True while the validated head must stay queued: a proven refusal's backoff, or the hold."""
    from gateway.session_automation_retry import retry_ready
    return not await retry_ready(authority, row) or hold_head(authority, live, row)
