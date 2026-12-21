"""An ``unknown`` turn that settles itself as interrupted (#134889 GW-10, #139532, #164405).

A turn lost across an owner restart is fenced ``unknown``: it is never replayed, because its side
effects are unknown. An automation delivery has nobody to ask: a cron run (``CRON_PRINCIPAL_ID``),
a process completion or heartbeat (``automation:<route>``, ``local_automation_v1``, a native
envelope's ``automation`` block) or a webhook delivery (``webhook_delivery``) or a Kanban card
attempt (``kanban_card_v1``, set by the dispatcher). Pausing on it stalls every message queued
behind it until an operator notices (a Bot Chat sat ten hours behind one).

A person's own chat message (a native messaging envelope: Telegram, Discord, Slack, WeChat, ...)
settles the same way, and that chat is told in place that the turn was stopped and not re-run. A
paused FIFO there only looked dead: the one way out (``/discard``) was a command most chat users
never learn, while every later message was saved and never answered (#164405, #166028). The person
keeps the decision the fence protected: nothing re-runs, and they can send the request again.
Desktop, TUI and API turns keep the pause, where Retry / Discard live beside the lost turn.

Such a row settles through the same fenced resolution a person's Discard uses
(``admissions.resolve_unknown``): terminal ``interrupted``, never requeued or replayed, with a
Hermes transcript notice committed in the same transaction. No second recovery store.
"""
from __future__ import annotations

import logging
from functools import partial

from persistence.authority.vocabulary import CRON_PRINCIPAL_ID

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


def is_chat_message(row) -> bool:
    """True for a person's message a messaging adapter admitted (a native envelope, not a hosted
    room's dispatch): its chat can be told the turn was lost, so it never needs to pause."""
    payload = row.get('payload') or {}
    return 'native_text_v1' in payload and not str(row.get('request_id') or '').startswith('hosted:')


def _settles_itself(row) -> bool:
    return is_unattended(row) or is_chat_message(row)


def _notice(group):
    from agent.turn_failure_copy import LOST_CHAT_TURN_NOTICE
    return interrupted_notice(group[0]) if all(map(is_unattended, group)) else LOST_CHAT_TURN_NOTICE


def _self_settling_unknown(records):
    """``(head row, notice)`` per lost execution that settles itself."""
    from gateway.session_authority import admission_row
    # Resolution settles the whole execution. Even a single Desktop/TUI/API message in a batch
    # requires an explicit decision, regardless of which item came first.
    groups = {}
    for record in records:
        if record.status == 'unknown':
            key = record.target_session_id, record.owner_epoch, record.generation
            groups.setdefault(key, []).append(admission_row(record))
    return [(group[0], _notice(group)) for group in groups.values() if all(map(_settles_itself, group))]


def settle_recovered_unattended(store, epoch) -> int:
    """Boot recovery, right after ``admissions.recover`` fenced lost turns ``unknown`` and before
    any FIFO is scheduled: settle every unattended one and warn about each person's lost turn that
    stays a barrier. A chat message settles later, in its drain, once its adapter is connected to
    tell the chat (``settle_unattended_unknown``). Synchronous; runs off the owner loop. *store* is
    the profile's storage interface handle."""
    from gateway.session_ingress_media import release_admission_media
    from persistence.core.errors import AuthorityRefusal
    records = store.admissions.list_unknown()
    # A detached worker this owner could not verify keeps its execution out of every settlement: the
    # owner's re-check names that session and its remedy, and /discard is refused for it.
    held = {hold['admission_id'] for hold in store.worker_executions.detached_holds(epoch=epoch)}
    held_executions = {(r.target_session_id, r.owner_epoch, r.generation) for r in records if r.admission_id in held}
    records = [r for r in records if (r.target_session_id, r.owner_epoch, r.generation) not in held_executions]
    found = _self_settling_unknown(records)
    from agent.turn_failure_copy import LOST_CHAT_TURN_NOTICE
    unattended = [row for row, notice in found if notice != LOST_CHAT_TURN_NOTICE]
    executions = {(row['target_session_id'], row['owner_epoch'], row['generation']) for row, _notice in found}
    for record in records:
        if (record.target_session_id, record.owner_epoch, record.generation) not in executions:
            logger.warning('Session %s admission %s (profile=%s) remains unknown_execution; queued input is '
                           'blocked, not replayed. Use /discard (Slack: /hermes discard) to acknowledge the '
                           'lost turn, or /reset', record.target_session_id, record.admission_id,
                           store.scope.hermes_home_key)
    settled = 0
    for row in unattended:
        from cron.detached_authority import recover_detached, defer_detached
        if recover_detached(store, epoch, row):
            settled += 1
            continue
        if defer_detached(store, row):
            continue
        if 'kanban_card_v1' in (row.get('payload') or {}):
            # Before the settle: the card's submitter exits on it, and the dispatcher then books the run.
            from gateway.session_kanban import record_card_restart
            record_card_restart(store, row['target_session_id'])
        try:
            store.admissions.resolve_unknown(epoch=epoch, admission_id=row['admission_id'],
                                             generation=row['generation'], notice=interrupted_notice(row))
        except AuthorityRefusal as exc:
            logger.warning('Lost automation admission %s left unknown: %s', row['admission_id'], exc.reason)
            continue
        release_admission_media(store, row['admission_id'])
        settled += 1
        logger.info('Lost automation admission %s on session %s settled interrupted (not replayed)',
                    row['admission_id'], row['target_session_id'])
    return settled


# A notice send is bounded and runs beside recovery, never inside it: a slow or stalled adapter must
# not hold up the next chat's queue (boot recovery walks every session in one pass).
_NOTICE_SEND_TIMEOUT_S = 60.0


async def _tell_chat(authority, ref, row, notice):
    """Send *notice* to the chat the lost message came from. Best effort: the settlement already
    committed (and its transcript says the same), so a failed send only costs the reminder."""
    from gateway.platforms.event import MessageEvent
    from gateway.session_envelope import restore_native_source
    from gateway.session_ingress import _execution_scope, deliver_response
    live = authority.sessions.get(ref.session_id)
    try:
        source = restore_native_source(row['payload'], authority.runner)
        adapter = authority.runner._adapter_for_source(source)
        if adapter is None or live is None:
            logger.warning('Lost chat turn %s settled, but no connected adapter could tell its chat',
                           row['admission_id'])
            return
        with await _execution_scope(authority, None):
            await deliver_response(adapter, MessageEvent(text='', source=source), live.route, f'⚠️ {notice}')
    except Exception:
        logger.warning('Lost chat turn %s settled, but telling its chat failed', row['admission_id'], exc_info=True)


def _dispatch_notice(authority, ref, row, notice):
    """Tell the chat on a tracked task of its own, bounded by ``_NOTICE_SEND_TIMEOUT_S``."""
    import asyncio
    tasks = getattr(authority, 'lost_turn_notices', None)
    if tasks is None:
        tasks = authority.lost_turn_notices = set()
    task = asyncio.get_running_loop().create_task(
        asyncio.wait_for(_tell_chat(authority, ref, row, notice), _NOTICE_SEND_TIMEOUT_S),
        name=f"lost-turn-notice:{row['admission_id']}")
    tasks.add(task)

    def finished(done):
        tasks.discard(done)
        # Consumes every outcome: an overdue send cancelled at shutdown is never joined (drain_lost_turn_notices).
        if not done.cancelled() and isinstance(done.exception(), TimeoutError):
            logger.warning('Lost chat turn %s settled, but its chat notice timed out after %.0fs',
                           row['admission_id'], _NOTICE_SEND_TIMEOUT_S)
    task.add_done_callback(finished)


#: How long a retiring owner waits for its pending lost-turn notices before its adapters go away.
NOTICE_SHUTDOWN_GRACE_S = 5.0


async def drain_lost_turn_notices(authority, grace: float = NOTICE_SHUTDOWN_GRACE_S) -> int:
    """Give the pending notice sends one absolute deadline (shutdown / unserve, before adapter
    teardown); at it, cancel the overdue ones and log each one, WITHOUT joining them: a send whose
    cancellation blocks (a rate-limit sleep, a cleanup waiting for disconnect) must not hold up the
    teardown. Their tracked done-callbacks consume the results. Returns how many were cancelled."""
    import asyncio
    pending = [task for task in getattr(authority, 'lost_turn_notices', ()) if not task.done()]
    if not pending:
        return 0
    _, late = await asyncio.wait(pending, timeout=grace)
    for task in late:
        task.cancel()
        logger.warning('Lost chat turn notice %s cancelled at shutdown after %.0fs: the chat was not told',
                       task.get_name().removeprefix('lost-turn-notice:'), grace)
    return len(late)


def _notify_committed(authority, ref, row, notice, record) -> None:
    """The winning resolution's commit callback (shielded with its write): tell the chat once."""
    if getattr(record, 'outcome', None) != 'interrupted':
        logger.info('Lost chat turn %s on session %s settled %s without a notice',
                    row['admission_id'], ref.session_id, getattr(record, 'outcome', None))
        return
    logger.info('Lost chat turn %s on session %s settled interrupted (not replayed); telling the chat',
                row['admission_id'], ref.session_id)
    _dispatch_notice(authority, ref, row, notice)


async def unknown_refusal_cleared(authority, ref, rechecked) -> tuple[bool, bool]:
    """A drain refused ``unknown_execution``: ``(retry the claim, rechecked)``. True when a lost turn
    settled here, or when the refusal is already stale (boot or a redelivery settled the turn between
    the claim and this read: no admission is ``unknown`` any more), retried once. A real current hold
    (an unknown row, or an unknown worker, which refuses the retry again) keeps the pause."""
    if await settle_unattended_unknown(authority, ref):
        return True, rechecked
    if not rechecked and not await unknown_admission_current(authority, ref):
        return True, True
    return False, rechecked


async def unknown_admission_current(authority, ref) -> bool:
    """Whether an admission on *ref* is still ``unknown`` right now (re-read before a drain pauses on
    an ``unknown_execution`` refusal that a concurrent settlement may already have made stale)."""
    import asyncio

    from gateway.session_persistence import authority_persistence
    store = authority_persistence(authority)
    rows = await asyncio.to_thread(store.admissions.list, session_id=ref.session_id)
    return any(record.status == 'unknown' for record in rows)


async def settle_unattended_unknown(authority, ref) -> bool:
    """An ``unknown`` head (a turn lost across a restart, or fenced in this owner, e.g. a lost managed
    worker): settle the self-settling ones through the owner's resolution. True when any settled (here
    or by a concurrent caller), so the drain re-reads its FIFO instead of pausing; a Desktop/TUI/API
    turn's ``unknown`` row still pauses it.

    A chat message settles with ``owner_settle``: exactly one caller wins the transition (a concurrent
    recovery, drain or redelivered message gets ``stale_generation``), and only the winner tells the
    chat: the turn was stopped, may have partly run and is not run again; the chat is not paused
    (#164405, #166028)."""
    import asyncio

    from gateway.session_persistence import authority_persistence
    from persistence.core.errors import AuthorityRefusal
    store = authority_persistence(authority)
    rows = await asyncio.to_thread(store.admissions.list, session_id=ref.session_id)
    settled = False
    for row, notice in _self_settling_unknown(rows):
        from cron.detached_authority import recover_detached, defer_detached
        if await asyncio.to_thread(recover_detached, store, authority.epoch, row):
            settled = True
            continue
        if await asyncio.to_thread(defer_detached, store, row):
            continue
        from agent.turn_failure_copy import LOST_CHAT_TURN_NOTICE
        chat = notice == LOST_CHAT_TURN_NOTICE
        try:
            # The single notice is scheduled from the shielded commit callback, with the committed
            # record, so cancelling this caller can never leave a settled turn with no notice.
            await authority.resolve_unknown_as_owner(
                ref, row['admission_id'], row['generation'], notice=notice, owner_settle=chat,
                on_commit=partial(_notify_committed, authority, ref, row, notice) if chat else None)
            if chat:
                # The resolution already delivers a captured result. A live native
                # waiter must finish silently instead of delivering that answer twice.
                authority.native_waiters.discard(row['admission_id'])
                await authority._resolve_settled_waiter(row['admission_id'], None)
        except AuthorityRefusal as exc:
            if chat and exc.reason == 'stale_generation':
                settled = True  # another caller won this exact transition and owns its notice
                continue
            logger.warning('Lost admission %s left unknown: %s', row['admission_id'], exc.reason)
            continue
        settled = True
    return settled
