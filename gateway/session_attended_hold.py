"""Hold foreign automation while a person is attending the topic (#6585)."""
from __future__ import annotations

import asyncio
import json
import logging
import time

from hermes_state_keys import CRON_PRINCIPAL_ID
from hermes_state_runtime import _epoch

logger = logging.getLogger(__name__)

HOLD_CAP_S = 600.0  # under session-relay's 15 min readback, so a held note still confirms
_URGENT_MARK = '\U0001F6A8'  # relay's urgent-alert title emoji
_PREFIX = 'gateway.attended_hold.v1.'


def _producer(row) -> str | None:
    from gateway.session_automation import _descriptor
    identity = _descriptor(row.get('payload') or {}).get('identity')
    try:
        parts = json.loads(identity) if isinstance(identity, str) else None
    except ValueError:
        return None
    if not isinstance(parts, list) or not parts:
        return None
    if parts[0] == 'plugin':
        return 'session-relay' if len(parts) > 1 and parts[1] == 'session-relay' else None
    return parts[0] if isinstance(parts[0], str) else None


def _urgent(row, *, relay=False) -> bool:
    text = (row.get('payload') or {}).get('text')
    if not isinstance(text, str):
        return False
    title, separator, rest = text.partition('\n')
    if relay and separator and title.startswith('[inter-session note id=') and title.endswith(']'):
        # The producer prepends an identity line that is not part of the note title.
        title = rest.partition('\n')[0]
    return title.lstrip().startswith(_URGENT_MARK)


def holdable(row) -> bool:
    """A foreign, non-urgent automation row: a relay, cron delivery or Kanban wake."""
    if row.get('principal_id') == CRON_PRINCIPAL_ID:
        return not _urgent(row)
    producer = _producer(row)
    return producer == 'kanban-wake' or (producer == 'session-relay' and not _urgent(row, relay=True))


def _topic_attended(authority, ref, live) -> bool:
    from gateway.run_turn_runner_attended import topic_attended
    from gateway.session_authorities import owner_scope
    with owner_scope(authority, hydrate_secrets=False):
        return topic_attended(authority.runner, live.route, session_id=authority.physical_target(ref))


def _deadlines(conn, ids):
    result = {}
    for admission_id in ids:
        row = conn.execute('SELECT value FROM state_meta WHERE key=?', (_PREFIX + admission_id,)).fetchone()
        if row is not None:
            result[admission_id] = float(row[0])
    return result


def _held_admissions(authority, ref, live, ids):
    if not _topic_attended(authority, ref, live):
        return frozenset()
    with authority.db._read_ctx() as conn:
        deadlines = _deadlines(conn, ids)
    missing = ids - deadlines.keys()
    if missing:
        def write(conn):
            _epoch(conn, authority.epoch)
            deadline = time.time() + HOLD_CAP_S
            conn.executemany(
                "INSERT OR IGNORE INTO state_meta(key,value) SELECT ?,? FROM session_admissions "
                "WHERE admission_id=? AND status='queued'",
                [(_PREFIX + aid, str(deadline), aid) for aid in missing],
            )
            # Expired rows that are still queued keep their deadlines even after backoff/restart.
            conn.execute(
                "DELETE FROM state_meta WHERE key>? AND key<? AND NOT EXISTS ("
                "SELECT 1 FROM session_admissions WHERE admission_id=substr(key,?) "
                "AND status IN ('queued','started','unknown'))",
                (_PREFIX, _PREFIX[:-1] + ';', len(_PREFIX) + 1),
            )
            return _deadlines(conn, missing)
        deadlines.update(authority.db._execute_write(write))
        logger.info('attended hold: %s defers %d admission(s)', live.route, len(missing))
    now = time.time()
    return frozenset(aid for aid, deadline in deadlines.items() if now < deadline)


async def held_admissions(authority, ref, live, queued):
    """Check the routed store off-loop; start the cap for every held row, not just FIFO head."""
    ids = {row['admission_id'] for row in queued if holdable(row)}
    return await asyncio.to_thread(_held_admissions, authority, ref, live, ids) if ids else frozenset()
