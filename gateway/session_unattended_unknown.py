"""An ``unknown`` turn nobody is waiting on settles as interrupted (#134889 GW-10, #139532).

A turn lost across an owner restart is fenced ``unknown`` and pauses its session's FIFO, because
only the person who sent it knows whether to resend it. An automation delivery has no such person:
a cron run (``CRON_PRINCIPAL_ID``), a process completion or heartbeat (``automation:<route>``,
``local_automation_v1``, a native envelope's ``automation`` block) or a webhook delivery
(``webhook_delivery``), a Kanban card attempt (``kanban_card_v1``, set by the dispatcher),
or a trusted native synthetic producer descriptor without attended human activity.
Pausing on it stalls every message queued behind it until an operator notices
(a Bot Chat sat ten hours behind one).

Except for a positively identified read-only retirement preflight at boot, such a row settles through the same fenced resolution a person's Discard uses
(``resolve_unknown_session_input``): terminal ``interrupted``, never requeued or replayed, with a
Hermes transcript notice committed in the same transaction. No second recovery store.
"""
from __future__ import annotations

import json
import logging
import re

from hermes_state_keys import CRON_PRINCIPAL_ID

logger = logging.getLogger(__name__)


def _trusted_synthetic_descriptor(synthetic) -> bool:
    if not isinstance(synthetic, dict):
        return False
    if type(synthetic.get('internal')) is not bool:
        return False
    metadata = synthetic.get('metadata')
    if not isinstance(metadata, dict):
        return False
    origin = metadata.get('notification_origin')
    return (
        metadata.get('goal_continuation') is True
        or metadata.get('loop_wakeup') is True
        or metadata.get('hermes_loop_wakeup') is True
        or (isinstance(origin, str) and origin in {
            'process_registry_synthetic', 'delegation_result',
            'relay_delivery', 'cron_delivery',
        })
    )


def _synthetic_merge_veto(native) -> bool:
    if 'synthetic' not in native and 'absorbed_synthetic' not in native:
        return False
    # Receipts are incomplete: prefixes, edits, reactions and recovery may omit them.
    # Native ingress requires proof for the head AND every absorbed input before marker shortcuts.
    trail = native.get('absorbed_synthetic')
    return ('attended_activity' in native
            or not _trusted_synthetic_descriptor(native.get('synthetic'))
            or not isinstance(trail, list)
            or not all(_trusted_synthetic_descriptor(item) for item in trail))


def is_unattended(row) -> bool:
    """True for an admission no person submitted (so nobody can be asked to resend it)."""
    principal = row.get('principal_id') or ''
    payload = row.get('payload') or {}
    native = payload.get('native_text_v1') or {}
    if principal == CRON_PRINCIPAL_ID or principal.startswith('automation:'):
        # These producers never absorb native ingress merges. Legacy snapshots omitted
        # the empty trail, but an explicit human receipt or non-synthetic member still vetoes.
        trail = native.get('absorbed_synthetic', [])
        return ('attended_activity' not in native and isinstance(trail, list)
                and all(_trusted_synthetic_descriptor(item) for item in trail))
    if _synthetic_merge_veto(native):
        return False
    # A webhook delivery: the provider already got its 202 and nobody can be asked to resend it.
    # A Kanban card attempt (#134889 KB-8): the dispatcher's marker, committed only by
    # ``SessionAuthority.submit(_kanban_card=...)``; a card row main minted without it still pauses.
    return ('local_automation_v1' in payload or 'kanban_card_v1' in payload
            or 'automation' in native or 'webhook_delivery' in native
            or _trusted_synthetic_descriptor(native.get('synthetic')))


_NAME_CHARS = 80


def _quoted(text) -> str | None:
    """The first line of *text*, bounded, in quotes; None when empty."""
    line = (text or '').strip().splitlines()[0].strip() if (text or '').strip() else ''
    if not line:
        return None
    return f'"{line[:_NAME_CHARS - 1]}…"' if len(line) > _NAME_CHARS else f'"{line}"'


def _after(text: str, prefix: str) -> str | None:
    """The text after the first line starting with *prefix*, or None."""
    for line in (text or '').splitlines():
        if line.strip().startswith(prefix):
            return line.strip()[len(prefix):]
    return None


def _cron_job_name(job_id: str) -> str:
    try:
        from cron.jobs import get_job
        job = get_job(job_id) or {}
    except Exception:  # health: allow BLE001 -- best-effort label: the notice still names the job id
        job = {}
    return f'cron job {_quoted(job.get("name")) or job_id}'


def automation_name(row) -> str | None:
    """The interrupted automation in words the user recognizes (cron job, goal, /loop, process,
    delegation, relay note, webhook, Kanban card), or None when the admission does not say. Read
    from the producer's own request identity and prompt, never guessed."""
    import json

    request_id = str(row.get('request_id') or '')
    payload = row.get('payload') or {}
    text = payload.get('text') if isinstance(payload.get('text'), str) else ''
    if row.get('principal_id') == CRON_PRINCIPAL_ID and request_id.startswith('cron:'):
        return _cron_job_name(request_id.split(':')[1])
    try:
        identity = json.loads(request_id)
    except ValueError:
        identity = None
    kind = identity[0] if isinstance(identity, list) and identity and isinstance(identity[0], str) else ''
    subject = identity[1] if kind and len(identity) > 1 and isinstance(identity[1], str) else ''
    if kind in {'goal-wait', 'goal-continuation'}:
        goal = _quoted(_after(text, 'Goal:') or _after(text, '[Continuing toward your standing goal] Goal:'))
        return f'the goal continuation for {goal}' if goal else 'a goal continuation'
    if kind == 'loop-tick':
        task = _quoted(_after(text, 'Recurring task:'))
        return f'the /loop wakeup for {task}' if task else 'a /loop wakeup'
    if kind == 'completion' and subject:
        command = _quoted(_after(text, 'Command:'))
        return f'the completion notice for background process {subject}' + (f' ({command})' if command else '')
    if kind in {'async_delegation', 'delegation_retry'} and subject:
        return f'the {"retry notice" if kind == "delegation_retry" else "result"} of delegation {subject}'
    if kind == 'plugin' and subject == 'session-relay':
        return 'a relayed inter-session note'
    native = payload.get('native_text_v1') or {}
    if 'webhook_delivery' in native:
        return 'a webhook delivery'
    if 'kanban_card_v1' in payload:
        return 'a Kanban card attempt'
    return None


def interrupted_notice(row) -> str:
    """The transcript notice for an unattended *row* settled interrupted, naming the automation."""
    from agent.turn_failure_copy import automation_interrupted_notice
    return automation_interrupted_notice(automation_name(row))


def _unattended_unknown(rows):
    return [row for row in rows if row['status'] == 'unknown' and is_unattended(row)]


def _retirement_preflight(row):
    payload = row['payload']
    native = payload.get('native_text_v1') or {}
    if not isinstance(native, dict) or not isinstance(native.get('automation'), dict):
        return False
    route = native.get('route')
    source = native.get('source') or {}
    try:
        identity = json.loads(row['request_id'])
    except (TypeError, ValueError):
        return False
    # A keyed follow-up on a relay-opened topic still uses the private lane.
    prefixes = [['plugin', 'session-relay', route]]
    if native['automation'].get('relay_topic') is True:
        prefixes.append(['relay-topic', route])
    return (isinstance(identity, list) and identity[:-1] in prefixes
            and isinstance(identity[-1], str) and identity[-1]
            and isinstance(route, str) and isinstance(source, dict)
            and source.get('platform') == 'telegram' and source.get('thread_id')
            and route.endswith(f":telegram:dm:{source.get('chat_id')}:{source['thread_id']}")
            and row['principal_id'] == 'automation:' + route
            and native['automation'].get('identity') == row['request_id']
            and native['automation'].get('owner') == row['target_session_id']
            and not native.get('absorbed_synthetic')
            and isinstance(payload.get('text'), str)
            and re.match(r'\[inter-session note id=[^\n]+\]\n(?:📌 )?Retire: approved delete\n', payload['text'])
            and 'telegram_topic action=retire' in payload['text'])


def _read_only_tail(rows):
    pending = {}
    completed = set()
    for role, calls, name, call_id, observed, summary, disposition, active, compacted, slot, stamp in rows:
        if observed or summary or disposition is not None:
            return False
        if role == 'tool':
            key = (slot, stamp, name, call_id)
            # In-place pruning archives the prior body in the same display slot.
            # Only skip an exact twin of a result already proven in this attempt.
            if not active and compacted and slot is not None and key in completed:
                continue
            if not call_id or not name or pending.pop(call_id, None) != name:
                return False
            completed.add(key)
            continue
        if role != 'assistant' or not calls or pending:
            return False
        try:
            batch = json.loads(calls)
            if not isinstance(batch, list) or not batch:
                return False
            for call in batch:
                tool = call['function']['name']
                # skill_view is excluded: activating a skill can run its inline shell and installs.
                if tool not in {'read_file', 'search_files', 'tool_describe', 'kanban_show'}:
                    return False
                if not call['id'] or call['id'] in pending:
                    return False
                pending[call['id']] = tool
        except (KeyError, TypeError, ValueError):
            return False
    # Projected runtimes can execute a whole turn before flushing any tools.
    # A user row alone therefore proves nothing about external effects.
    return bool(completed) and not pending


def _preflight_mark(conn, sid, request_id, text):
    inputs = conn.execute("SELECT id,content,active FROM messages WHERE session_id=? "
                          "AND role='user' AND platform_message_id=? AND observed=0 "
                          "AND NOT COALESCE(_compressed_summary,0) ORDER BY id", (sid, request_id)).fetchall()
    if not inputs or not inputs[-1][2] or any(row[2] for row in inputs[:-1]):
        return None
    # A recovered attempt keeps its inactive history. Every attempt must
    # independently prove the same complete read-only preflight.
    for i, (mark, content, active) in enumerate(inputs):
        if not isinstance(content, str) or not content.endswith(text):
            return None
        end = None if active else inputs[i + 1][0]
        tail = conn.execute('SELECT role,tool_calls,tool_name,tool_call_id,observed,_compressed_summary,'
                            'effect_disposition,active,compacted,display_order,timestamp '
                            'FROM messages WHERE session_id=? AND id>? AND (? IS NULL OR id<?) ORDER BY id',
                            (sid, mark, end, end))
        if not _read_only_tail(tail):
            return None
    return inputs[-1][0]


def _resume_retirement(db, epoch, lost):
    """Reclaim the original FIFO slot only for a complete, effect-free preflight."""
    from hermes_state_messages import _SET_COUNTERS_SQL
    from hermes_state_runtime import _admission, _canonical_chain, _epoch

    def write(conn):
        _epoch(conn, epoch)
        row = _admission(conn, lost['admission_id'])
        if not row or row['status'] != 'unknown' or row['generation'] != lost['generation']:
            return False
        owner = row['target_session_id']
        chain = _canonical_chain(conn, owner)
        sid = chain[-1]
        # A copy across compaction is not proof of where execution started.
        if any(conn.execute('SELECT 1 FROM messages WHERE session_id=? AND platform_message_id=?',
                            (ancestor, row['request_id'])).fetchone() for ancestor in chain[:-1]):
            return False
        mark = _preflight_mark(conn, sid, row['request_id'], lost['payload']['text'])
        if mark is None:
            return False
        conn.execute('UPDATE messages SET active=0 WHERE session_id=? AND id>=?', (sid, mark))
        conn.execute(f'{_SET_COUNTERS_SQL} WHERE id=?', (*db._active_transcript_counts(conn, sid), sid))
        conn.execute("UPDATE session_admissions SET status='queued',outcome=NULL,generation=NULL "
                     "WHERE admission_id=?", (row['admission_id'],))
        conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (owner,))
        return True

    return db._execute_write(write, session_ids=(lost['target_session_id'],), skip_result=False)


def settle_recovered_unattended(db, epoch) -> int:
    """Boot recovery, right after ``recover_session_inputs`` fenced lost turns ``unknown`` and before
    any FIFO is scheduled: settle every unattended one. Synchronous; runs off the owner loop."""
    from gateway.session_ingress_media import release_admission_media
    from gateway.session_results import close_discarded_turn
    from hermes_state_runtime import RuntimeStoreError, _row, resolve_unknown_session_input
    with db._read_ctx() as conn:
        rows = [_row(r) for r in conn.execute(
            "SELECT * FROM session_admissions WHERE status='unknown' ORDER BY seq").fetchall()]
    settled = 0
    for row in _unattended_unknown(rows):
        from cron.detached_authority import recover_detached, defer_detached
        if recover_detached(db, epoch, row):
            settled += 1
            continue
        if defer_detached(db, row):
            continue
        if 'kanban_card_v1' in (row.get('payload') or {}):
            # Before the settle: the card's submitter exits on it, and the dispatcher then books the run.
            from gateway.session_kanban import record_card_restart
            record_card_restart(db, row['target_session_id'])
        try:
            if _retirement_preflight(row) and _resume_retirement(db, epoch, row):
                settled += 1
                continue
            notice = interrupted_notice(row)
            resolve_unknown_session_input(
                db, epoch=epoch, admission_id=row['admission_id'], generation=row['generation'],
                _terminal_write=lambda conn, lost, notice=notice: close_discarded_turn(db, conn, lost, notice))
        except RuntimeStoreError as exc:
            logger.warning('Lost automation admission %s left unknown: %s', row['admission_id'], exc.reason)
            continue
        release_admission_media(db, row['admission_id'])
        settled += 1
        logger.info('Lost automation admission %s on session %s settled interrupted (not replayed)',
                    row['admission_id'], row['target_session_id'])
    return settled


async def settle_unattended_unknown(authority, ref) -> bool:
    """The drain found an ``unknown`` head (fenced in this owner, e.g. a lost managed worker):
    settle the unattended ones through the owner's resolution. True when any settled, so the
    drain re-reads its FIFO instead of pausing; a person's ``unknown`` row still pauses it."""
    import asyncio

    from hermes_state_runtime import RuntimeStoreError, list_session_admissions
    rows = await asyncio.to_thread(list_session_admissions, authority.db, session_id=ref.session_id)
    settled = False
    for row in _unattended_unknown(rows):
        from cron.detached_authority import recover_detached, defer_detached
        if await asyncio.to_thread(recover_detached, authority.db, authority.epoch, row):
            settled = True
            continue
        if await asyncio.to_thread(defer_detached, authority.db, row):
            continue
        try:
            await authority.resolve_unknown_as_owner(ref, row['admission_id'], row['generation'],
                                                     notice=interrupted_notice(row))
        except RuntimeStoreError as exc:
            logger.warning('Lost automation admission %s left unknown: %s', row['admission_id'], exc.reason)
            continue
        settled = True
    return settled
