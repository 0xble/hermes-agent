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
# A turn that ended on provider exhaustion before any tool ran is re-offered ONCE, after a cooldown
# floored at the provider's own reset (capped). A second exhaustion settles it with a recovery note.
_EXHAUSTION_REASONS = frozenset({'rate_limit', 'upstream_rate_limit', 'billing', 'overloaded'})
_EXHAUSTION_COOLDOWN_S, _EXHAUSTION_RESET_CAP_S = 60.0, 1800.0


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
    if _chained(result) or (captured is not None and captured.get('chained')):
        # The opener ran. Never replay it for any tail, however silent. Only the executor
        # capture is serializable: display routing holds live source/receipt objects.
        # An owner-recorded terminal result (a timed-out tail) is authoritative: keep it, only
        # marking it chained. The executor's ``result`` may still be the opener's success.
        source = None
        if captured is not None:
            source = captured.get('terminal_result')
            if not isinstance(source, dict):
                source = captured.get('result')
        if captured is not None and isinstance(source, dict):
            terminal = dict(source, queued_followup=True)
            terminal.pop('pre_execution_runtime_refusal', None)
            captured['terminal_result'] = terminal
        return False
    # Native goal wakes retain non-internal display semantics. Trust the FIFO, not inbound text.
    if not (captured is not None and isinstance(result, dict) and result.get('pre_execution_runtime_refusal')
            and (event.internal or (captured.get('automation_claim') and is_goal_continuation_event(event)))):
        return False
    captured['terminal_result'] = result
    return True


async def defer_claimed_refusal(authority, ref, row, result, *, event=None):
    if not is_automation(row):
        return
    from gateway.run_interrupt_cause import unstarted_shutdown
    from gateway.session_results import execution_result
    captured = execution_result.get()
    # A follow-up ran after the opener (queued input, silence recovery): never requeue the opener,
    # here or through shutdown recovery, which reads this same result.
    chained = _chained(result) or (captured is not None and bool(captured.get('chained')))
    if chained and isinstance(result, dict):
        result['queued_followup'] = True
    if isinstance(result, dict) and unstarted_shutdown(result) and not chained:
        return  # shutdown recovery can requeue this same admission with its spent budget
    runtime_refusal = not chained and isinstance(result, dict) and result.get('pre_execution_runtime_refusal')
    unseen = not chained and _unseen_delegation_result(row, result)
    exhausted = not chained and exhausted_re_offer(event, result) is True
    if (runtime_refusal or unseen or exhausted) and not _close_for_deferral(authority, ref, row, intervened=(
            exhausted and (bool(result.get('user_intervened')) or _agent_intervened(authority, ref, row)))):
        return  # normal settlement owns any transfers already registered
    if not (runtime_refusal or unseen or exhausted):
        # A claim does not prove execution. Keep the attempt count until the executor
        # succeeds, so repeated refusals grow the same admission's backoff.
        await _cleanup_clock(authority, row)
        return
    if runtime_refusal and (result.get('api_calls') or result.get('tools') or result.get('messages')):
        raise AssertionError('only a proven pre-execution refusal may requeue an admission')
    since = getattr(event, '_retry_claimed_at', None)
    if not await _commit_refusal(authority, ref, row, result if exhausted else None, since=since):
        # A Stop this claim accepted ends the work: it settles interrupted, never retried later
        # when the model or credentials recover.
        result.pop('failed', None)
        result.update(interrupted=True, completed=False)
        if exhausted:
            result['automation_retry_stopped'] = True  # its recovery note says the Stop ended it
        return
    if unseen:
        logging.getLogger(__name__).info('Requeued unseen delegation completion admission=%s', row['admission_id'])
    if exhausted:
        logging.getLogger(__name__).info(
            'Requeued provider-exhausted automation turn admission=%s reason=%s',
            row['admission_id'], result.get('failure_reason'))
    raise AutomationRuntimeDeferred()


async def _cleanup_clock(authority, row):
    from gateway.session_runtime_workers import tracked_write
    try:
        if await asyncio.to_thread(_clock_cleanup_due, authority.db, row['admission_id']):
            await tracked_write(authority, lambda: _clear_refusal(authority, row))
    except Exception:
        # The turn already ran (or a Stop ended it): its result settles whatever happens to this
        # metadata. A clock left behind belongs to a settled admission, which nothing claims again,
        # and the next automation settle sweeps it (``_clear_refusal``).
        logging.getLogger(__name__).warning(
            'Retry clock of admission %s not cleared; the next settle sweeps it',
            row['admission_id'], exc_info=True)


def _close_for_deferral(authority, ref, row, *, intervened=False):
    # A deferred claim skips settlement. Close the receiving generation under the same
    # lock as steer registration, or a transfer could be left in 'steering' forever.
    live = authority.sessions[ref.session_id]
    with live.event_stream.lock:
        if intervened or _steer_reached_claim(authority, ref, row):
            return False
        live.deferring_generation, live.deferring_request = row['generation'], _request_key(row)
        if authority.executing.get(ref.session_id) == row['generation']:
            authority.executing.pop(ref.session_id)
        return True


# Producers whose retries already have a durable owner (the goal watcher, loop settlement) or that
# are themselves the legacy one-copy retry: the FIFO never adds a second re-offer for them.
_SCHEDULER_OWNED_PRODUCERS = frozenset({'goal-continuation', 'goal-wait', 'loop-tick'})
_OWNED_RETRY_PRODUCERS = _SCHEDULER_OWNED_PRODUCERS | {'internal-failure-retry'}


def _producer(row):
    try:
        identity = json.loads(row.get('request_id') or '')
    except (TypeError, ValueError):
        return None
    return identity[0] if isinstance(identity, list) and identity and isinstance(identity[0], str) else None


def re_offer_eligible(row) -> bool:
    """An unattended FIFO admission whose one exhaustion re-offer this module owns. The row's own
    provenance verdict must agree: a restored envelope that records a person's activity is attended."""
    from gateway.session_unattended_unknown import is_unattended
    return is_automation(row) and _producer(row) not in _OWNED_RETRY_PRODUCERS and is_unattended(row)


def _steer_reached_claim(authority, ref, row) -> bool:
    generation = row['generation']
    transfers = getattr(authority, 'steer_transfers', {}).get(ref.session_id)
    latched = getattr(authority, 'pending_steers', {}).get(ref.session_id)
    return bool(authority.sessions[ref.session_id].steered_generation == generation
                or (transfers and transfers[0] == generation and transfers[1])
                or (latched and latched[0] == generation))


def _agent_intervened(authority, ref, row) -> bool:
    """A messaging /steer or busy steer reaches the claim's adopted agent directly. Only the
    exhaustion re-offer reads it: a gateway preemption also sets ``_turn_user_intervened``, and the
    unseen-delegation retry exists to re-offer exactly that preempted, unexecuted completion."""
    adopted_generation, agent = getattr(authority, 'adopted', {}).get(ref.session_id, (None, None))
    return (adopted_generation == row['generation'] and agent is not None
            and (getattr(agent, '_turn_user_intervened', False) is True
                 or bool(getattr(agent, '_pending_steer', None))))


def _chained(result) -> bool:
    """A chain's merged result: a follow-up executed after the opener. ``queued_followup`` is set
    on every chain's merged result (``mark_chain_result``); the display/goal keys are older
    evidence. ``queued_terminal_inbound_id`` alone also carries folded reply ownership on an
    unchained turn, so it is not evidence."""
    return isinstance(result, dict) and (bool(result.get('queued_followup'))
                                         or 'queued_terminal_goal_identity' in result
                                         or 'queued_terminal_display_kind' in result)


def mark_chain_followup():
    """Called before a follow-up runs on the same claim: the executor capture then holds the tail's
    result, and the opener behind it has already executed."""
    from gateway.session_results import execution_result
    captured = execution_result.get()
    if captured is not None:
        captured['chained'] = True


def mark_chain_result(merged):
    """The merged result a chain returns to its post-turn hooks: the opener ran, so neither the
    FIFO nor the legacy copy may replay it, whatever optional metadata the tail carries."""
    return {**merged, 'queued_followup': True} if isinstance(merged, dict) else merged


def _captured_chain() -> bool:
    from gateway.session_results import execution_result
    captured = execution_result.get()
    return captured is not None and bool(captured.get('chained'))


# The Stop fence. A pending retry never runs again once a Stop postdates the claim that requeued it.
# Two stamps record a Stop: the route's (an explicit /stop ends its pending exhaustion re-offers whose
# failed claim began at or before it, ``since``) and the request's (a Stop accepted while one claim's
# requeue was committing ends that retry, of any kind). Both are keyed by identities a route move
# keeps (the route, the producer's request), set on the loop before anything awaits, never removed
# for the life of the process, and written to state.db for the next one. Only the claim reads them
# (``read_claim_retry``): a claim that read before a Stop was already running, and the Stop
# interrupts it like any running turn.
_STOP_PREFIX = 'automation_stop:'
_STOP_TTL_S = 7 * 86400  # far past any re-offer's life; bounds the stamps a busy route leaves behind


def _request_key(row) -> str:
    return 'request:' + json.dumps([row.get('principal_id'), row.get('request_id')])


def _route_key(route) -> str:
    return f'route:{route}'


def _stops(authority) -> dict:
    stops = getattr(authority, '_automation_retry_stops', None)
    if stops is None:
        stops = authority._automation_retry_stops = {}
    return stops


def _note_stop(authority, key) -> float:
    stops = _stops(authority)
    stops[key] = max(stops.get(key, 0.0), time.time())
    return stops[key]


def _durable_write(authority, write):
    return authority.db._execute_write(write)


async def _persist_stop(authority, key, stamp):
    """The stamp's durable copy: 1 tracked, shielded task, retried through transient storage failure
    (during shutdown too: retirement joins it). Idempotent. The loop-side stamp already fences this
    process, so a slow write never leaves a window."""
    from gateway.session_runtime_workers import track_mutation

    def write(conn):
        conn.execute("INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value="
                     "CASE WHEN CAST(value AS REAL) < CAST(excluded.value AS REAL) THEN excluded.value ELSE value END",
                     (_STOP_PREFIX + key, repr(stamp)))
        conn.execute(f"DELETE FROM state_meta WHERE key>'{_STOP_PREFIX}' AND key<'{_STOP_PREFIX[:-1]};' "
                     "AND CAST(value AS REAL) < ?", (stamp - _STOP_TTL_S,))

    async def run():
        backoff = 0.0
        while True:
            try:
                return await asyncio.to_thread(_durable_write, authority, write)
            except (OSError, sqlite3.OperationalError) as exc:
                backoff = min(max(backoff * 2, _WRITE_RETRY_MIN_S), _WRITE_RETRY_MAX_S)
                logging.getLogger(__name__).warning(
                    'Stop of an automation retry not recorded (%r); retrying in %.1fs', exc, backoff)
                await asyncio.sleep(backoff)

    await asyncio.shield(track_mutation(authority, run()))


def note_route_stop(authority, ref) -> float:
    """An explicit Stop on *ref*'s route, stamped before the caller snapshots the running claim."""
    stamp = _note_stop(authority, _route_key(authority.sessions[ref.session_id].route))
    authority._schedule(ref)  # a stopped re-offer is due now and settles interrupted at its claim
    return stamp


async def persist_route_stop(authority, ref, stamp):
    await _persist_stop(authority, _route_key(authority.sessions[ref.session_id].route), stamp)


def note_claim_stop(authority, request) -> float:
    """A Stop accepted while a claim's requeue commits (``SessionAuthority.interrupt``)."""
    return _note_stop(authority, request)


async def persist_claim_stop(authority, request, stamp):
    await _persist_stop(authority, request, stamp)


def _retry_stopped(authority, route, row, state, durable=None) -> bool:
    """A waiting retry a Stop ended: one stamped for its request, or, for an exhaustion re-offer,
    for its route at or after its failed claim began. *durable*: the stamps state.db holds."""
    if not state:
        return False
    stops, durable = _stops(authority), durable or {}
    request = _request_key(row)
    if request in stops or durable.get(request) is not None:
        return True
    since = state.get('since')
    if not state.get('exhausted') or not isinstance(since, (int, float)) or route is None:
        return False
    key = _route_key(route)
    return max(stops.get(key, 0.0), durable.get(key) or 0.0) >= since


def _claim_view(db, admission_id, keys):
    """The retry clock and the durable Stop stamps for *keys*, in 1 read."""
    with db._read_ctx() as conn:
        clock = conn.execute('SELECT value FROM state_meta WHERE key=?', (_PREFIX + admission_id,)).fetchone()
        stamps = {key: conn.execute('SELECT CAST(value AS REAL) FROM state_meta WHERE key=?',
                                    (_STOP_PREFIX + key,)).fetchone() for key in keys}
    return (json.loads(clock[0]) if clock else {}), {key: (row[0] if row else None) for key, row in stamps.items()}


async def read_claim_retry(authority, ref, row):
    """The claim's retry view, read once before anything routes the claim (a completion note
    included): None for a non-automation claim, else ``{'state', 'claimed_at', 'stopped'}``. The
    read retries through transient storage failure: an unreadable clock is not an executed failure.
    A drain stopping meanwhile leaves the claim started for the next owner's recovery, as
    ``_commit_refusal`` does."""
    if not is_automation(row):
        return None
    claimed_at = time.time()
    route = getattr(authority.sessions.get(ref.session_id), 'route', None)
    keys = (_request_key(row),) + ((_route_key(route),) if route is not None else ())
    backoff = 0.0
    while True:
        try:
            state, durable = await asyncio.to_thread(_claim_view, authority.db, row['admission_id'], keys)
            break
        except (OSError, sqlite3.OperationalError) as exc:
            if authority._drain_stopping(ref, authority.sessions.get(ref.session_id)):
                raise AutomationRuntimeDeferred() from exc
            backoff = min(max(backoff * 2, _WRITE_RETRY_MIN_S), _WRITE_RETRY_MAX_S)
            logging.getLogger(__name__).warning(
                'Retry clock of admission %s unreadable (%r); retrying in %.1fs', row['admission_id'], exc, backoff)
            await asyncio.sleep(backoff)
    # The loop-side stamps are read after the clock and never removed: a Stop stamped before this
    # line is seen whatever the read returned; one after it finds this claim running.
    stopped = _retry_stopped(authority, route, row, state, durable)
    if stopped:
        logging.getLogger(__name__).info('Stopped automation retry admission=%s at its claim', row['admission_id'])
    return {'state': state, 'claimed_at': claimed_at, 'stopped': stopped}


async def settle_stopped_retry(authority, row):
    """Settle a claimed retry a Stop ended, unrun: interrupted, with a recovery note
    (``stopped_retry_notice``), since its input was archived at the requeue."""
    await _cleanup_clock(authority, row)
    authority.pending_results[row['admission_id']] = {'result': {
        'final_response': '', 'messages': [], 'interrupted': True, 'completed': False, 'api_calls': 0,
        'automation_retry_stopped': True}, 'usage': {}}
    return ''


def exhausted_re_offer(event, result) -> bool | None:
    """The post-turn hook's answer for a provider-exhausted automation turn: True while the durable
    FIFO still holds the claim's one re-offer, False when it will not re-offer (the re-offer is
    spent, or the turn ran tools and is never replayed), so the hook neither copies the event nor
    waits on nothing. None when this is not an automation FIFO claim or not an exhaustion.

    Reads the claim-time snapshot (``claim_exhaustion_state``), not the live clock: the hook can run
    before or after ``defer_claimed_refusal`` has rewritten or cleared it."""
    spent = getattr(event, '_exhausted_reoffer_spent', None)
    if spent is None or not (isinstance(result, dict) and result.get('failed')
                             and result.get('failure_reason') in _EXHAUSTION_REASONS):
        return None
    return not spent and provider_exhausted_unexecuted(result)


def legacy_retry_verdict(event, result) -> bool | None:
    """The post-turn hook's answer before its legacy one-copy retry: the FIFO's own re-offer verdict
    for a provider-exhausted automation claim, False for any turn that may have run tools (its
    effects may have landed, so it is never copied), else None to let the legacy retry decide."""
    from gateway.platforms.event import turn_origin_for_event
    if _chained(result) or _captured_chain():
        return False  # a follow-up ran after the opener: the opener is never copied
    offer = exhausted_re_offer(event, result)
    if offer is not None:
        return offer  # the FIFO re-offers its own admission, never the absorbed inputs
    if getattr(event, '_exhausted_reoffer_spent', None):
        return False  # the FIFO already spent this admission's one re-offer
    if turn_origin_for_event(event) == 'user' or _absorbed_unproven(event):
        return False  # the input absorbed a person's message: a copy would replay it
    if not isinstance(result, dict) or not _proven_unexecuted(result):
        return False  # tools may have run, or the evidence cannot say: never copied
    if result.get('failure_reason') in _EXHAUSTION_REASONS and not provider_exhausted_unexecuted(result):
        return False  # the same exactly-one-failed-call proof the FIFO re-offer requires
    return None


def _absorbed_unproven(event) -> bool:
    """A merge trail restored from the native envelope (``_native_absorbed_synthetic``) that is not
    all trusted synthetic producers: a person's input (``None``), an unknown legacy history, or an
    attended receipt. Live ``_hermes_absorbed_events`` are classified by ``turn_origin_for_event``."""
    from gateway.session_unattended_unknown import _trusted_synthetic_descriptor
    pending, seen = [event], set()
    while pending:
        candidate = pending.pop()
        if id(candidate) in seen:
            continue
        seen.add(id(candidate))
        if getattr(candidate, '_attended_activity_received_at', None) is not None:
            return True
        if hasattr(candidate, '_native_absorbed_synthetic'):
            trail = candidate._native_absorbed_synthetic
            if not isinstance(trail, list) or not all(_trusted_synthetic_descriptor(item) for item in trail):
                return True
        pending.extend(getattr(candidate, '_hermes_absorbed_events', ()) or ())
    return False


def _turn_suffix(result: dict):
    """This turn's own messages, or None when the boundary is not proven. The agent's
    ``current_turn_user_idx`` is authoritative when present; a ``history_offset`` that disagrees
    with it (history repair shrank the list) is ambiguous."""
    messages = result.get('messages')
    if not isinstance(messages, list):
        return None
    if result.get('_messages_are_turn_suffix'):
        return messages
    offset, user_idx = result.get('history_offset'), result.get('current_turn_user_idx')
    if user_idx is not None:
        if type(user_idx) is not int or (offset is not None and offset != user_idx):
            return None
        offset = user_idx
    if offset is None:
        offset = 0  # no prefix reported: the whole list is read, which only adds evidence
    if type(offset) is not int or not 0 <= offset <= len(messages):
        return None
    return messages[offset:]


_TOOL_BLOCKS = frozenset({'tool_use', 'tool_result', 'function_call', 'function_call_output'})


def _proven_unexecuted(result: dict) -> bool:
    """Positive evidence that the failed turn ran no tool: an unbroken result whose own messages
    are at most its one input and one failed-turn boundary, and at most 1 (failed) API call when a
    boundary closed it, else none. Anything else, including an empty or missing suffix after a
    model call, is ambiguous and fails closed."""
    from agent.turn_failure_copy import FAILED_TURN_DISPLAY_KIND
    if (not result.get('failed') or result.get('interrupted') or result.get('partial')
            or result.get('_compressed') or result.get('compacted_in_place') or _chained(result)
            or result.get('user_intervened')):
        return False
    messages = _turn_suffix(result)
    api_calls = result.get('api_calls')
    if not messages or type(api_calls) is not int or api_calls < 0:
        return False
    users = boundaries = 0
    for message in messages:
        if not isinstance(message, dict) or message.get('tool_calls'):
            return False
        content = message.get('content')
        if isinstance(content, list) and any(isinstance(b, dict) and b.get('type') in _TOOL_BLOCKS for b in content):
            return False
        role = message.get('role')
        if role == 'user' and not boundaries:
            users += 1
        elif role == 'assistant' and message.get('display_kind') == FAILED_TURN_DISPLAY_KIND:
            boundaries += 1
        else:
            return False
    if users > 1 or boundaries > 1:
        return False
    return api_calls == 0 or (boundaries == 1 and api_calls == 1)


def claim_exhaustion_state(event, row, view):
    """Stamp an automation claim's event from its retry view (``read_claim_retry``): whether its one
    exhaustion re-offer is already spent, and when the claim began (a later requeue's ``since``)."""
    if view is None:
        return
    event._retry_claimed_at = view['claimed_at']
    if _producer(row) == 'internal-failure-retry' or (
            (getattr(event, 'metadata', None) or {}).get('gateway_internal_retry_count', 0) >= 1):
        event._exhausted_reoffer_spent = True  # this row IS the legacy path's one copy
    elif re_offer_eligible(row):
        event._exhausted_reoffer_spent = bool(view['state'].get('exhausted'))


def provider_exhausted_unexecuted(result: object) -> bool:
    """A failed turn that hit rate-limit/credit exhaustion and ran no tool: safe to run again.

    A failed provider call still counts as an API call, so ``api_calls`` proves nothing here. The
    proof is the turn's own messages: only its input and the failed-turn boundary, never an assistant
    reply, a tool call or a tool row. A turn that ran tools is never replayed (its effects may have
    landed); settlement leaves a recovery note for it instead (``exhausted_automation_notice``).
    """
    if not isinstance(result, dict) or result.get('failure_reason') not in _EXHAUSTION_REASONS:
        return False
    if result.get('api_calls') != 1 or not _proven_unexecuted(result):
        return False  # exactly the one failed call; a zero count may be missing evidence
    # The exhaustion closed the turn: its boundary must be there (an empty suffix proves nothing).
    from agent.turn_failure_copy import FAILED_TURN_DISPLAY_KIND
    return any(m.get('display_kind') == FAILED_TURN_DISPLAY_KIND for m in _turn_suffix(result))


def exhausted_automation_notice(result: object, row) -> str | None:
    """The transcript notice for an unattended turn settled ``failed`` on provider exhaustion that
    will not be re-offered (it ran tools, or its one re-offer also hit the limit), else None."""
    if not (isinstance(result, dict) and result.get('failed')
            and result.get('failure_reason') in _EXHAUSTION_REASONS and is_automation(row)
            and _producer(row) not in _SCHEDULER_OWNED_PRODUCERS):
        return None  # a goal or loop wake is re-armed by its own owner: no 'not run again' note
    if _chained(result):
        return None  # the failure is a queued tail's: its own failed-turn boundary stays
    from agent.turn_failure_copy import automation_provider_exhausted_notice
    from gateway.session_unattended_unknown import automation_name
    return automation_provider_exhausted_notice(automation_name(row))


def stopped_retry_notice(result: object, row) -> str | None:
    """The transcript notice for an automation retry a Stop ended before it ran again
    (``settle_stopped_retry``, or a Stop that won the requeue), else None: a re-offer's input was
    archived at the requeue, so without it the transcript would not say why the work never ran."""
    if not (isinstance(result, dict) and result.get('automation_retry_stopped')):
        return None
    from agent.turn_failure_copy import automation_retry_stopped_notice
    from gateway.session_unattended_unknown import automation_name
    return automation_retry_stopped_notice(automation_name(row))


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
    if (not isinstance(result, dict) or _chained(result)
            or result.get('api_calls') != 0 or not _turn_unexecuted(result)):
        return False
    if result.get('failure_reason') in _EXHAUSTION_REASONS:
        # A missing call count normalizes to 0: only the exhaustion proof may re-offer this, once.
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


async def _commit_refusal(authority, ref, row, exhausted=None, *, since=None):
    """``_record_refusal`` through transient storage failure. The input never executed, so a held
    writer or full disk must not settle it ``failed``: retry in place like the drain's claim. A
    write can commit before reporting failure, so a retry first recognizes its own requeue instead
    of counting the attempt twice. Once the drain stops, the claim is left started for the next
    owner's recovery to fence, never settled here."""
    from gateway.session_runtime_workers import track_mutation

    async def commit():
        # The write and its storage retries are one tracked, shielded task: a drain cancelled
        # mid-write still finishes or abandons it as a unit. A Stop accepted after the in-write
        # check stamps this request (``note_claim_stop``); the next claim reads it.
        backoff, retried = 0.0, False
        while True:
            try:
                return await asyncio.to_thread(
                    _record_refusal, authority, ref, row, retried=retried, exhausted=exhausted, since=since)
            except (OSError, sqlite3.OperationalError) as exc:
                if authority._drain_stopping(ref, authority.sessions.get(ref.session_id)):
                    raise AutomationRuntimeDeferred() from exc
                backoff = min(max(backoff * 2, _WRITE_RETRY_MIN_S), _WRITE_RETRY_MAX_S)
                logging.getLogger(__name__).warning(
                    'Refusal of admission %s not recorded (%r); retrying in %.1fs', row['admission_id'], exc, backoff)
                await asyncio.sleep(backoff)
                retried = True

    return await asyncio.shield(track_mutation(authority, commit()))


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


def move_retry_state(conn, old_id, new_id):
    """Move the deadline and spent budget in the transaction that replaces a route wake."""
    conn.execute('UPDATE state_meta SET key=? WHERE key=?', (_PREFIX + new_id, _PREFIX + old_id))


def retry_state(db, admission_id):
    with db._read_ctx() as conn:
        row = conn.execute('SELECT value FROM state_meta WHERE key=?', (_PREFIX + admission_id,)).fetchone()
    return json.loads(row[0]) if row else {}


class AutomationRuntimeDeferred(Exception):
    """The FIFO retained a pre-execution refusal (or, storage failing as the drain stopped, left its
    claim for recovery to fence), not an executed or unknown turn."""


def _record_refusal(authority, ref, row, *, retried=False, exhausted=None, since=None):
    """Requeue the refused claim with its next backoff: True. False, writing only the cleared
    retry clock, when a Stop was accepted for the claim; it is checked inside the write, so a Stop
    that lands while the write waits for the writer lock is honored too. ``retried``: an earlier
    attempt reported failure; finding the claim already requeued means that attempt committed.
    *since*: when the failed claim began; an exhaustion re-offer keeps its first one."""
    def write(conn):
        _epoch(conn, authority.epoch)
        current = _admission(conn, row['admission_id'])
        old = conn.execute('SELECT value FROM state_meta WHERE key=?', (_PREFIX + row['admission_id'],)).fetchone()
        prior = json.loads(old[0]) if old else {}
        stopped = _stop_accepted(authority, ref, row)
        if (retried and current['status'] == 'queued' and current['owner_epoch'] is None
                and current['generation'] is None and old is not None):
            return True  # the earlier attempt committed; a Stop since then stamped this request
        if (current['status'] != 'started' or current['owner_epoch'] != authority.epoch
                or current['generation'] != row['generation']):
            raise RuntimeStoreError('stale_generation')
        if stopped:
            conn.execute('DELETE FROM state_meta WHERE key=?', (_PREFIX + row['admission_id'],))
            return False
        conn.execute("UPDATE session_admissions SET status='queued',owner_epoch=NULL,generation=NULL "
                     "WHERE admission_id=?", (row['admission_id'],))
        now = time.time()
        if exhausted is None:
            attempt = min(4, int(prior.get('attempt', 0)) + 1) if old else 1
            state = {'attempt': attempt, 'due_at': now + min(60.0, 10.0 * 2 ** (attempt - 1))}
            if prior.get('exhausted'):
                state.update(exhausted=True, since=prior.get('since', since if since is not None else now))
        else:
            from hermes_state_runtime import _archive_unstarted_turn
            state = {'attempt': int(prior.get('attempt', 0)) + 1, 'exhausted': True,
                     'since': prior.get('since', since if since is not None else now),
                     'due_at': now + _exhaustion_cooldown(exhausted.get('failure_resets_at'), now)}
            if type(row.get('transcript_mark')) is int:
                _archive_unstarted_turn(authority.db, conn, row['target_session_id'], row['transcript_mark'])
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?) '
                     'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (_PREFIX + row['admission_id'], json.dumps(state)))
        return True
    return authority.db._execute_write(write)


def _exhaustion_cooldown(resets_at, now):
    """The fixed cooldown, floored at the provider's reported reset (capped)."""
    delay = _EXHAUSTION_COOLDOWN_S
    if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool):
        delay = max(delay, min(resets_at - now, _EXHAUSTION_RESET_CAP_S))
    return delay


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
    if state.get('due_at', 0) <= time.time():
        return True
    # A Stop makes a waiting retry due now; its claim settles it (``read_claim_retry``).
    live = authority.sessions.get(row.get('target_session_id'))
    return _retry_stopped(authority, getattr(live, 'route', None), row, state)
