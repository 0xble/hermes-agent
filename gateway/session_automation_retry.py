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

from hermes_state_runtime import RuntimeStoreError, _admission, _epoch

_PREFIX = 'automation_refusal:'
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
            if await asyncio.to_thread(_clock_cleanup_due, authority.db, row['admission_id']):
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
        except (OSError, sqlite3.OperationalError) as exc:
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


def refusal_held(conn, admission_id):
    """True inside a write when this queued admission carries a proven refusal's backoff."""
    return conn.execute('SELECT 1 FROM state_meta WHERE key=?', (_PREFIX + admission_id,)).fetchone() is not None


def retry_state(db, admission_id):
    with db._read_ctx() as conn:
        row = conn.execute('SELECT value FROM state_meta WHERE key=?', (_PREFIX + admission_id,)).fetchone()
    return json.loads(row[0]) if row else {}


class AutomationRuntimeDeferred(Exception):
    """The FIFO retained a pre-execution refusal (or, storage failing as the drain stopped, left its
    claim for recovery to fence), not an executed or unknown turn."""


def _record_refusal(authority, ref, row, *, retried=False):
    """Requeue the refused claim with its next backoff: True. False, writing only the cleared
    retry clock, when a Stop was accepted for the claim; it is checked inside the write, so a Stop
    that lands while the write waits for the writer lock is honored too. ``retried``: an earlier
    attempt reported failure; finding the claim already requeued means that attempt committed."""
    def write(conn):
        _epoch(conn, authority.epoch)
        current = _admission(conn, row['admission_id'])
        if (retried and current['status'] == 'queued' and current['owner_epoch'] is None
                and current['generation'] is None and refusal_held(conn, row['admission_id'])):
            return True
        if (current['status'] != 'started' or current['owner_epoch'] != authority.epoch
                or current['generation'] != row['generation']):
            raise RuntimeStoreError('stale_generation')
        if _stop_accepted(authority, ref, row):
            conn.execute('DELETE FROM state_meta WHERE key=?', (_PREFIX + row['admission_id'],))
            return False
        conn.execute("UPDATE session_admissions SET status='queued',owner_epoch=NULL,generation=NULL "
                     "WHERE admission_id=?", (row['admission_id'],))
        old = conn.execute('SELECT value FROM state_meta WHERE key=?', (_PREFIX + row['admission_id'],)).fetchone()
        attempt = min(4, int(json.loads(old[0]).get('attempt', 0)) + 1) if old else 1
        state = {'attempt': attempt, 'due_at': time.time() + min(60.0, 10.0 * 2 ** (attempt - 1))}
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?) '
                     'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (_PREFIX + row['admission_id'], json.dumps(state)))
        return True
    return authority.db._execute_write(write)


# Clocks no claim can read again: their admission settled (or is gone). A row back in the FIFO
# (``queued``), under a live claim (``started``) or handed to one as a steer, which can return to
# its FIFO place, keeps its clock.
_ORPHANED = (f"key>'{_PREFIX}' AND key<'{_PREFIX[:-1]};' AND substr(key,{len(_PREFIX) + 1}) NOT IN "
             "(SELECT admission_id FROM session_admissions "
             "WHERE status IN ('queued','started') OR outcome='steering')")


def _clock_cleanup_due(db, admission_id):
    with db._read_ctx() as conn:
        return conn.execute(f'SELECT 1 FROM state_meta WHERE key=? OR ({_ORPHANED}) LIMIT 1',
                            (_PREFIX + admission_id,)).fetchone() is not None


def _clear_refusal(authority, row):
    """Delete this executed admission's clock, and any a failed cleanup left on a settled one."""
    def write(conn):
        _epoch(conn, authority.epoch)
        conn.execute(f'DELETE FROM state_meta WHERE key=? OR ({_ORPHANED})', (_PREFIX + row['admission_id'],))
    authority.db._execute_write(write)


async def claimable_head(authority, queued):
    """``(row, passing)``: the queued row the next claim validates and the ids it may pass.

    Normally the FIFO head. A queued unattended turn (goal continuation, Kanban wake, relay,
    cron or process notice) yields to the first person's input queued behind it: a synthetic
    turn can run for many minutes, and neither its runtime nor a persistent automatic refusal
    should hold a person behind it. Automation rows keep their relative order.

    Two kinds keep their FIFO place because the person's turn depends on them running first:
    a local completion written as a note (no model call, and the person's turn should see it),
    and a plugin-injected turn, which a person's queued input already cuts short by ending its
    background wait.
    """
    if not queued:
        return None, ()
    head = queued[0]
    if await retry_ready(authority, head) and not _yields_to_person(head):
        return head, ()
    for index, row in enumerate(queued[1:], 1):
        if not _yields_to_person(row):
            if _person_input(row):
                return row, tuple(item['admission_id'] for item in queued[:index])
            break
    return head, ()


def _person_input(row):
    from gateway.session_unattended_unknown import is_unattended
    return not is_unattended(row)


def _yields_to_person(row):
    """An unattended row a person's later input may pass (see ``claimable_head``)."""
    from gateway.run_plugin_injection import _plugin_admission
    from gateway.session_completion_notes import noted_completion
    from gateway.session_unattended_unknown import is_unattended
    return is_unattended(row) and not noted_completion(row) and not _plugin_admission(row)


async def retry_ready(authority, row):
    """Honor a proven refusal's deadline without probing the executor's model or credentials.

    Initial admissions, notes and managed-worker handoffs must reach their own executor.
    The executor's explicit refusal marker is the only evidence safe enough to requeue.
    Never exhaust and drop a result during a long outage. The normal owner/route checks
    still run before every eventual claim.
    """
    if not is_automation(row):
        return True
    state = await asyncio.to_thread(retry_state, authority.db, row['admission_id'])
    return state.get('due_at', 0) <= time.time()
