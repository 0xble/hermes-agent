"""Retry proven pre-execution refusals in the existing durable automation FIFO.

A producer ACK commits input, not inference. Only the actual executor can prove a runtime
refusal: admission must not resolve a model for notes or a separately configured worker.
The FIFO is the outbox. Only its bounded backoff clock lives in state_meta, never a second copy
of the input. A restart resumes the same queued identity and its persisted deadline.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time

from gateway.session_persistence import authority_persistence
from persistence.core.errors import STORE_FAILURES

_WRITE_RETRY_MIN_S, _WRITE_RETRY_MAX_S = 0.25, 5.0


def held_runtime_refusal(event, result):
    from gateway.session_results import execution_result
    captured = execution_result.get()
    if not (event.internal and isinstance(result, dict)
            and result.get('pre_execution_runtime_refusal') and captured is not None):
        return False
    captured['terminal_result'] = result
    return True


async def defer_claimed_refusal(authority, ref, row, result):
    if not is_automation(row):
        return
    from gateway.session_runtime_workers import tracked_write
    if not (isinstance(result, dict) and result.get('pre_execution_runtime_refusal')):
        # A claim does not prove execution. Keep the attempt count until the executor
        # succeeds, so repeated refusals grow the same admission's backoff.
        try:
            store = authority_persistence(authority)
            if await asyncio.to_thread(store.admissions.retry_clock_cleanup_due, admission_id=row['admission_id']):
                await tracked_write(authority, lambda: _clear_refusal(authority, row))
        except Exception:
            # The turn already ran: its result settles whatever happens to this metadata. A clock
            # left behind belongs to a settled admission, which nothing claims again, and the next
            # automation settle sweeps it (``_clear_refusal``).
            logging.getLogger(__name__).warning(
                'Retry clock of admission %s not cleared; the next settle sweeps it',
                row['admission_id'], exc_info=True)
        return
    if result.get('api_calls') or result.get('tools') or result.get('messages'):
        raise AssertionError('only a proven pre-execution refusal may requeue an admission')
    if not await _commit_refusal(authority, ref, row):
        # A Stop this claim accepted ends the work: it settles interrupted, never retried later
        # when the model or credentials recover.
        result.pop('failed', None)
        result.update(interrupted=True, completed=False)
        return
    raise AutomationRuntimeDeferred()


async def _commit_refusal(authority, ref, row):
    """``_record_refusal`` through transient storage failure. The input never executed, so a held
    writer or full disk must not settle it ``failed``: retry in place like the drain's claim. A
    write can commit before reporting failure, so a retry first recognizes its own requeue instead
    of counting the attempt twice. Once the drain stops, the claim is left started for the next
    owner's recovery to fence, never settled here."""
    from gateway.session_runtime_workers import tracked_write
    backoff, retried = 0.0, False
    while True:
        try:
            return await tracked_write(authority, lambda retried=retried: _record_refusal(
                authority, ref, row, retried=retried))
        except (OSError, sqlite3.OperationalError, *STORE_FAILURES) as exc:
            if authority._drain_stopping(ref, authority.sessions.get(ref.session_id)):
                raise AutomationRuntimeDeferred() from exc
            backoff = min(max(backoff * 2, _WRITE_RETRY_MIN_S), _WRITE_RETRY_MAX_S)
            logging.getLogger(__name__).warning(
                'Refusal of admission %s not recorded (%r); retrying in %.1fs', row['admission_id'], exc, backoff)
            await asyncio.sleep(backoff)
            retried = True


def _stop_accepted(authority, ref, row):
    """``interrupt`` accepted a Stop for this exact claim: latched before an agent existed, or
    delivered to the route's agent. Both are loop-side dicts; a read here is atomic."""
    generation = row['generation']
    return generation in (authority.pending_stops.get(ref.session_id),
                          authority.delivered_stops.get(ref.session_id))


def is_automation(row):
    payload = row.get('payload') or {}
    return ('local_automation_v1' in payload
            or 'automation' in (payload.get('native_text_v1') or {}))


def retry_state(store, admission_id):
    """The admission's retry clock (``attempt``, ``due_at``), ``{}`` without one."""
    return dict(store.admissions.retry_clock(admission_id=admission_id))


class AutomationRuntimeDeferred(Exception):
    """The FIFO retained a pre-execution refusal (or, storage failing as the drain stopped, left its
    claim for recovery to fence), not an executed or unknown turn."""


def _record_refusal(authority, ref, row, *, retried=False):
    """Requeue the refused claim with its next backoff: True. False, writing only the cleared
    retry clock, when a Stop was accepted for the claim; it is checked inside the write, so a Stop
    that lands while the write waits for the writer lock is honored too. ``retried``: an earlier
    attempt reported failure; finding the claim already requeued means that attempt committed."""
    return authority_persistence(authority).admissions.defer_refused(
        epoch=authority.epoch, admission_id=row['admission_id'], generation=row['generation'], retried=retried,
        stop_accepted=lambda: _stop_accepted(authority, ref, row))


def _clear_refusal(authority, row):
    """Delete this executed admission's clock, and any a failed cleanup left on a settled one."""
    authority_persistence(authority).admissions.clear_retry_clock(epoch=authority.epoch,
                                                                  admission_id=row['admission_id'])


async def claimable_head(authority, queued):
    """``(row, passing)``: the queued row the next claim validates and the ids it may pass.

    Normally the FIFO head. Queued goal continuations yield to the first person's input
    queued behind them: a burst of self-started continuations must not hold a typed message
    for one turn each. An automation head waiting out a proven refusal's backoff yields the
    same way: a refusal that persists (a broken model or credential route) must not hold
    human turns behind it forever, and the human turn reports that failure itself. Later
    automation rows keep their place behind the refused one.
    """
    if not queued:
        return None, ()
    head = queued[0]
    if await retry_ready(authority, head) and not _is_goal_continuation(head):
        return head, ()
    from gateway.session_unattended_unknown import is_unattended
    for index, row in enumerate(queued[1:], 1):
        if not is_unattended(row):
            return row, tuple(item['admission_id'] for item in queued[:index])
    return head, ()


def _is_goal_continuation(row):
    """An unattended self-started goal continuation (never one a person's input merged into)."""
    from gateway.session_unattended_unknown import is_unattended
    payload = row['payload']
    envelope = payload.get('native_text_v1') or payload.get('local_automation_v1') or {}
    synthetic = envelope.get('synthetic')
    metadata = synthetic.get('metadata') if isinstance(synthetic, dict) else None
    return (isinstance(metadata, dict) and metadata.get('goal_continuation') is True
            and is_unattended(row))


async def retry_ready(authority, row):
    """Honor a proven refusal's deadline without probing the executor's model or credentials.

    Initial admissions, notes and managed-worker handoffs must reach their own executor.
    The executor's explicit refusal marker is the only evidence safe enough to requeue.
    Never exhaust and drop a result during a long outage. The normal owner/route checks
    still run before every eventual claim.
    """
    if not is_automation(row):
        return True
    state = await asyncio.to_thread(retry_state, authority_persistence(authority), row['admission_id'])
    return state.get('due_at', 0) <= time.time()
