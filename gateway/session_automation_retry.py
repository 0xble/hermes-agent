"""Retry proven pre-execution failures in the existing durable automation FIFO.

A producer ACK commits input, not inference. Only the actual executor can prove a runtime
refusal: admission must not resolve a model for notes or a separately configured worker.
The FIFO is the outbox. Only its bounded backoff clock lives in state_meta, never a second copy
of the input. A restart resumes the same queued identity and its persisted deadline.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time

from gateway.session_persistence import authority_persistence
from persistence.core.errors import STORE_FAILURES

_WRITE_RETRY_MIN_S, _WRITE_RETRY_MAX_S = 0.25, 5.0


def capture_claim(row, event) -> dict:
    from gateway.platforms.event import is_goal_continuation_event
    automation = is_automation(row)
    if automation and is_goal_continuation_event(event):
        event.metadata['goal_claimed'] = True
    return {'post_delivery_owned': True, 'automation_claim': automation}


def held_runtime_refusal(event, result):
    from gateway.platforms.event import is_goal_continuation_event
    from gateway.session_results import execution_result
    captured = execution_result.get()
    if isinstance(result, dict) and 'queued_terminal_goal_identity' in result:
        # The opener ran. Never replay it for a refused or interrupted tail. Only the
        # executor capture is serializable: display routing holds live source/receipt objects.
        if captured is not None and isinstance(captured.get('result'), dict) and (
                result.get('pre_execution_runtime_refusal') or result.get('interrupted')):
            terminal = dict(captured['result'], queued_followup=True)
            terminal.pop('pre_execution_runtime_refusal', None)
            captured['terminal_result'] = terminal
        return False
    # Native goal wakes retain non-internal display semantics. Trust the FIFO, not inbound text.
    if not (captured is not None and isinstance(result, dict) and result.get('pre_execution_runtime_refusal')
            and (event.internal or (captured.get('automation_claim') and is_goal_continuation_event(event)))):
        return False
    captured['terminal_result'] = result
    return True


async def defer_claimed_refusal(authority, ref, row, result):
    if not is_automation(row):
        return
    from gateway.session_runtime_workers import tracked_write
    runtime_refusal = isinstance(result, dict) and result.get('pre_execution_runtime_refusal')
    unseen = _unseen_delegation_result(row, result)
    if not (runtime_refusal or unseen):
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
    if runtime_refusal and (result.get('api_calls') or result.get('tools') or result.get('messages')):
        raise AssertionError('only a proven pre-execution refusal may requeue an admission')
    if not await _commit_refusal(authority, ref, row):
        # A Stop this claim accepted ends the work: it settles interrupted, never retried later
        # when the model or credentials recover.
        result.pop('failed', None)
        result.update(interrupted=True, completed=False)
        return
    if unseen:
        logging.getLogger(__name__).info('Requeued unseen delegation completion admission=%s', row['admission_id'])
    raise AutomationRuntimeDeferred()


def _unseen_delegation_result(row, result):
    """Retry the admitted input, not the producer event, which deduplicates to this row."""

    # Only private automation envelopes reach this check. The request identity survives
    # serialization even when the producer's optional routing metadata does not.
    try:
        identity = json.loads(row['request_id'])
    except (KeyError, TypeError, ValueError):
        return False
    return (isinstance(identity, list) and len(identity) == 3
            and identity[0] == 'async_delegation' and bool(identity[1]) and identity[2] == ''
            and unseen_completion(result))


def unseen_completion(result: object) -> bool:
    """Prove no model call happened. Never replay a turn that may have run tools.

    A tool runs only after a model call, so ``api_calls == 0`` is the proof. The result's
    ``tools`` key is the agent's tool catalog, not the tools this turn ran: never read it here.
    """
    if not isinstance(result, dict) or result.get('api_calls') != 0 or not _turn_unexecuted(result):
        return False
    if result.get('interrupted'):
        # User-turn preemption can produce a runtime placeholder, not a model answer.
        # An explicit Stop, reset, or other interrupt is not a replay signal.
        return result.get('interrupt_source') == 'gateway_user_turn_preemption'
    return not str(result.get('final_response') or '').strip()


def _turn_unexecuted(result: dict) -> bool:
    """This turn's own messages hold no model output.

    A live result's ``messages`` start with the prior transcript (``history_offset`` rows). A
    lease wait aborted by preemption then appends this turn's input, flagged as never admitted
    (``carry_unadmitted_user_message``). Anything else in the suffix is execution evidence. A
    stored receipt is already cut to the suffix, so an empty list also passes.
    """
    from agent.session_persistence import _PERSIST_AFTER_ADMISSION_INTERRUPT
    messages = result.get('messages') or []
    offset = result.get('history_offset') or 0
    if not isinstance(messages, list) or type(offset) is not int or not 0 <= offset <= len(messages):
        return False
    return all(isinstance(m, dict) and m.get('role') == 'user' and m.get(_PERSIST_AFTER_ADMISSION_INTERRUPT)
               for m in messages[offset:])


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


# Per live owner, count all committed passes, including during backoff. A relay that has
# already waited through a burst gets the next turn once ready, never before its retry deadline.
_RELAY_PASS_LIMIT = 4


async def claimable_head(authority, queued, *, passed_head=('', 0)):
    """``(row, passing, expires)``: selected input, skipped ids and pending head retry deadline.

    Normally the FIFO head. A queued unattended turn (goal continuation, Kanban wake, relay,
    cron or process notice) yields to the first person's input queued behind it: a synthetic
    turn can run for many minutes, and neither its runtime nor a persistent automatic refusal
    should hold a person behind it. Automation rows keep their relative order.

    Two kinds keep their FIFO place because the person's turn depends on them running first:
    a local completion written as a note (no model call, and the person's turn should see it),
    and a plugin-injected turn, which a person's queued input already cuts short by ending its
    background wait.

    A relayed inter-session note is the exception among plugin turns. Ending its background wait
    does not end the relay's own model work, which can run for minutes, and nothing in the
    person's turn depends on a note from another session landing first.
    """
    if not queued:
        return None, (), None
    head = queued[0]
    deadline = await retry_deadline(authority, head)
    return select_head(queued, passed_head, deadline)


def select_head(queued, passed_head, deadline):
    """Apply the same priority rule to the claim and the final refusal snapshot."""
    head = queued[0]
    ready = deadline <= time.time()
    if ready and not _can_yield(head, passed_head):
        return head, (), None
    selected, passing = _select(head, queued[1:], ready=ready)
    return selected, passing, None if ready else deadline


def _can_yield(head, passed_head):
    from gateway.run_plugin_injection import relay_admission
    return _yields_to_person(head) and not (
        passed_head[0] == head['admission_id'] and passed_head[1] >= _RELAY_PASS_LIMIT and relay_admission(head))


def _select(head, tail, *, ready):
    from gateway.run_plugin_injection import relay_admission
    passing = [head['admission_id']]
    # Backoff already allowed local submissions past the deferred head. Require
    # native receipt proof only to displace a runnable relay or a later relay.
    requires_receipt = ready and relay_admission(head)
    for row in tail:
        if not _yields_to_person(row):
            if _person_input(row) and (not requires_receipt or _native_person(row)):
                return row, tuple(passing)
            break
        requires_receipt = requires_receipt or relay_admission(row)
        passing.append(row['admission_id'])
    return head, ()


def claim_guard(first, passed_head, expires):
    """Recheck priority under the writer lock, without consulting mutable owner state."""
    if expires is not None:
        # A blocked head may have exhausted its passes or require stronger proof once ready.
        return lambda records: time.time() < expires
    if first is None or not _can_yield(first, passed_head):
        return None

    def accept_tail(records):
        from gateway.session_authority import admission_row
        selected, _ = _select(first, map(admission_row, records), ready=True)
        return selected is first

    return accept_tail


def _native_person(row):
    # Relay turns borrow the person's source. Only native ingress stamps a human receipt.
    native = (row.get('payload') or {}).get('native_text_v1') or {}
    return (str(row.get('principal_id')).startswith('messaging:')
            and (native.get('attended_activity') or {}).get('received_at') is not None
            and not (native.get('source') or {}).get('is_bot')
            and 'automation' not in native and 'webhook_delivery' not in native)


def _person_input(row):
    from gateway.session_unattended_unknown import is_unattended
    return not is_unattended(row)


def _yields_to_person(row):
    """An unattended row a person's later input may pass (see ``claimable_head``)."""
    from gateway.run_plugin_injection import _plugin_admission, relay_admission
    from gateway.session_completion_notes import noted_completion
    from gateway.session_unattended_unknown import is_unattended
    return (is_unattended(row) and not noted_completion(row)
            and (relay_admission(row) or not _plugin_admission(row)))


async def retry_ready(authority, row):
    return await retry_deadline(authority, row) <= time.time()


async def retry_deadline(authority, row):
    """Honor a proven refusal's deadline without probing the executor's model or credentials.

    Initial admissions, notes and managed-worker handoffs must reach their own executor.
    The executor's explicit refusal marker is the only evidence safe enough to requeue.
    Never exhaust and drop a result during a long outage. The normal owner/route checks
    still run before every eventual claim.
    """
    if not is_automation(row):
        return 0
    state = await asyncio.to_thread(retry_state, authority_persistence(authority), row['admission_id'])
    return state.get('due_at', 0)
