"""Transport-only cron execution; output/delivery remain with the firing scheduler."""
import asyncio
import hashlib
import json
import time
import uuid
from typing import Any

# A submit normally answers in 30s; even two contended SQLite writes take 20s each.
# Leave room for ordered-admission queueing, and require repeated successful owner reads.
MISSING_SUBMIT_GRACE_SECONDS = 600
MISSING_SUBMIT_READS = 2
# Job flag (like ``_session_store_unavailable``): no body can have started, either
# before submit or behind the detached attach gate. The firer may restore the occurrence.
NOT_STARTED_FLAG = '_gateway_not_started'
# Pauses between resubmits the owner refused because state.db's writer stayed busy past its
# write patience. Submit is an exact retry of one request id, so a resubmit never doubles a fire.
STORAGE_RETRY_DELAYS = (2, 5, 10, 20)


def _storage_refusal(exc):
    """The owner refused a submit only because its store was transiently busy or unavailable."""
    from hermes_cli.gateway_client import GatewayRPCError
    if isinstance(exc, GatewayRPCError):
        return str(exc) == 'storage_unavailable'
    from persistence.core.errors import AuthorityRefusal, StoreUnavailable, TransientStoreError
    # An in-process owner raises the translated store error itself (a writer-mutex timeout is
    # StoreContention, a deferred maintenance write is AuthorityRefusal('storage_unavailable'));
    # over RPC the same failures answer 5001.
    if isinstance(exc, AuthorityRefusal):
        return exc.reason == 'storage_unavailable'
    return isinstance(exc, (TransientStoreError, StoreUnavailable))


class CronExecutionUnknown(RuntimeError):
    """The owner may have accepted this fire; retain it until settlement or the missing fence."""


def job_executes_in_gateway(job: dict) -> bool:
    """Whether *job*'s work runs inside the gateway process via ``run_canonical_job``.

    Only script-only jobs (``no_agent=True``) execute inside an external worker process; every
    other job submits its turn back to the gateway over RPC, so a gateway restart ends the fire
    even when the observing worker owns its own transient systemd scope.
    """
    return not bool(job.get("no_agent"))


def external_worker_is_restart_safe(job: dict, dispatch_mode: str) -> bool:
    """True only when the worker owns its own scope AND executes *job* outside the gateway."""
    return dispatch_mode == "scoped" and not job_executes_in_gateway(job)


def external_worker_work_label(job: dict) -> str:
    """Log description of where an external worker's job actually executes."""
    return "gateway (a restart ends this fire)" if job_executes_in_gateway(job) else "worker"


def journal_path(job_id, request_id):
    from hermes_constants import get_hermes_home
    key = hashlib.sha256(json.dumps([job_id, request_id]).encode()).hexdigest()
    return get_hermes_home() / 'cron' / 'admissions' / (key + '.json')


def _pause_unless_paused(job_id, reason):
    """Own only a pause created here; an existing hold belongs to its original owner."""
    from cron.jobs import _jobs_lock, get_job, pause_job

    with _jobs_lock():
        job = get_job(job_id)
        if job is None or job.get('state') == 'paused':
            return None
        paused = pause_job(job_id, reason=reason)
        return {'paused_at': paused.get('paused_at'), 'reason': paused.get('paused_reason')} if paused else None


def replayable_completions(job_id, completions):
    """The recorded completion ids whose admission journal still exists: only journal recovery
    can replay a completion into ``mark_job_run``, so an id without one is a dead tombstone."""
    return [eid for eid in completions or () if journal_path(job_id, eid).exists()]


def pause_for_unknown(job_id, execution_id, reason):
    """The firer pauses the job for this fire's unverified admission and records that exact pause
    on the fire's journal, so the receipt that later proves the run terminal can lift it."""
    from utils import atomic_json_write
    from cron.jobs import _jobs_lock
    journal = journal_path(job_id, execution_id)
    with _jobs_lock():
        pause = _pause_unless_paused(job_id, reason)
        if pause and journal.exists():
            record = json.loads(journal.read_text(encoding='utf-8-sig'))
            record.setdefault('submit_started_at', journal.stat().st_mtime)
            record['pause_recorded'] = pause
            atomic_json_write(journal, record, mode=0o600, fsync_dir=True)


def _lift_pause(job_id, pause):
    """A verified terminal receipt resolved the uncertainty that paused the schedule: resume it iff
    the job is still held by exactly that pause (an operator's own pause/resume is never touched)."""
    from cron.jobs import _jobs_lock, get_job, resume_job
    with _jobs_lock():
        job = get_job(job_id) if isinstance(pause, dict) else None
        if (job is not None and job.get('state') == 'paused'
                and (job.get('paused_at'), job.get('paused_reason')) == (pause['paused_at'], pause['reason'])):
            try:
                resume_job(job_id)
            except ValueError:  # a one-shot whose instant has passed stays paused for the operator
                pass


def run_canonical_job(job, *, extra_prompt=None, cancel_event=None, execution_id=None):
    from gateway.session_cron import owner_for_home, operation
    from cron.scheduler_transport import recovering_cron_client
    from hermes_constants import get_hermes_home
    from storage_user_copy import error_type_name
    from utils import atomic_json_write
    from cron.jobs import _jobs_lock

    request_id = execution_id or job.get('execution_id')
    if not request_id:
        request_id = job['execution_id'] = uuid.uuid4().hex
    params = {'job_id': job['id'], 'request_id': request_id,
              'extra_prompt': extra_prompt}
    root = get_hermes_home() / 'cron' / 'admissions'
    journal = journal_path(params['job_id'], params['request_id'])
    record: dict[str, Any] = {'params': params, 'receipt': None, 'job': dict(job), 'submit_started_at': time.time()}
    if journal.exists():
        record = json.loads(journal.read_text(encoding='utf-8-sig'))
        if record['params'] != params:
            raise CronExecutionUnknown('cron admission identity conflict')
    attempted = prior_journal = journal.exists()
    owner = owner_for_home(get_hermes_home())

    def write_journal():
        # Share the jobs transaction lock with recovery's pause write and terminal retirement.
        # Atomic replace alone prevents torn JSON, not a lost read/merge/write update.
        with _jobs_lock():
            root.mkdir(parents=True, exist_ok=True)
            saved = json.loads(journal.read_text(encoding='utf-8-sig')) if journal.exists() else {}
            for key in ('pause_recorded', 'canonical_settled'):
                if key in saved:
                    record[key] = saved[key]
            atomic_json_write(journal, dict(saved, **record), mode=0o600, fsync_dir=True)

    def drop_unsent_journal():
        # Same lock as write_journal and recovery's pause/settlement writes, so a merge that
        # landed meanwhile is seen here and kept rather than unlinked.
        with _jobs_lock():
            saved = json.loads(journal.read_text(encoding='utf-8-sig')) if journal.exists() else {}
            if any(saved.get(key) is not None
                   for key in ('pause_recorded', 'canonical_settled', 'refusal', 'receipt')):
                return False
            journal.unlink(missing_ok=True)
            return True

    async def save():
        # ``observe`` runs on the owner loop when this process owns the profile: the fsynced journal
        # write (file and directory) waits in a worker, and still completes before the next step.
        await asyncio.to_thread(write_journal)

    def cancelled():
        return cancel_event is not None and cancel_event.is_set()

    class _CancelledBeforeSubmit(Exception):
        pass

    async def submit(call):
        if cancelled():
            # Checked after the journal save, right before the first send: no admission may follow
            # a cancel, and nothing has been sent by this attempt yet.
            raise _CancelledBeforeSubmit()
        for delay in (*STORAGE_RETRY_DELAYS, None):
            try:
                return await call('submit', params)
            except Exception as exc:
                # A cancel that lands during the backoff ends the resubmits: no admission may
                # follow it. The last refusal then settles like any other (recover decides).
                if delay is None or not _storage_refusal(exc) or cancelled():
                    raise
                await asyncio.sleep(delay)
                if cancelled():
                    raise

    async def observe(call):
        nonlocal attempted
        if cancelled() and not attempted:
            # Stopped before anything was sent: no admission may follow the cancel, and with no
            # journal there is nothing to recover. The caller books the cancel or the lost claim.
            return False, '', '', 'cancelled before submit'
        attempted = True
        await save()
        try:
            receipt = await submit(call)
        except _CancelledBeforeSubmit:
            if prior_journal:
                raise  # an earlier process may have sent this request: recovery decides
            # Nothing of this request was ever sent, so its journal proves nothing; removing it
            # leaves recovery nothing to book. The caller books the cancel or the lost claim.
            if not await asyncio.to_thread(drop_unsent_journal):
                raise  # another writer merged state into it meanwhile: recovery decides
            return False, '', '', 'cancelled before submit'
        except Exception as exc:
            from hermes_cli.gateway_client import GatewayRPCError
            # A returned owner exception is definite; a transport disconnect is not. Even an
            # owner error after commit must retain the admitted identity, so verify its absence.
            if owner is not None or isinstance(exc, GatewayRPCError):
                state = await call('recover', params)
                if state['status'] == 'missing':
                    error = f'{error_type_name(exc)}: {exc}'
                    result = [False, f'# Cron Job: {job["id"]} (FAILED)\n\n{error}\n', '', error]
                    record['refusal'] = result
                    record['job'] = dict(job)
                    # Refused for a busy store and never admitted: no body ran, so the scheduler
                    # restores this occurrence instead of booking a failed run. Recorded in the
                    # same write as the refusal, so receipt recovery defers it too when this
                    # firer dies before its own tail.
                    record['not_started'] = _storage_refusal(exc)
                    await save()
                    if record['not_started']:
                        job[NOT_STARTED_FLAG] = True
                    return tuple(result)
                if state['status'] not in {'queued', 'started', 'terminal'}:
                    raise
                # Admitted before the answer was lost: observe it through the recovered receipt.
                receipt = {'session_id': state['session_id'], 'admission_id': state['admission_id']}
            else:
                raise
        record['receipt'] = receipt
        await save()
        delay, progress = .1, None
        while True:
            if cancel_event is not None and cancel_event.is_set():
                await call('cancel', receipt)
            state = await call('status', receipt)
            from cron.detached_authority import owns_detached_execution, run_detached
            if state['status'] == 'started' and owns_detached_execution(job['id'], request_id):
                # The admitted policy, not the firer's mutable snapshot, owns
                # execution inputs just as it does for gateway-hosted cron.
                state = await call('recover', params)
                if state['status'] != 'started':
                    continue
                try:
                    value = await asyncio.to_thread(
                        run_detached,
                        dict(state['job']),
                        receipt,
                        state,
                        record,
                        write_journal,  # run_detached already runs in a worker thread
                        execution_id=request_id,
                        extra_prompt=params['extra_prompt'],
                        cancel_event=cancel_event,
                    )
                except Exception as exc:
                    from cron.detached_authority import DetachedHandshakeTimeout

                    if not isinstance(exc, DetachedHandshakeTimeout):
                        raise
                    job[NOT_STARTED_FLAG] = True
                    value = False, '', '', str(exc)
                if record.get('worker_result') is not None:
                    job.update(record['worker_result']['job_flags'])
                return value
            if state.get('progress_at') not in (None, progress):
                # The owner's agent is still working: refresh OUR ledger row (the owner's stamp is
                # fenced to the row's owner), once per owner stamp, so the stale-claim sweep measures
                # the run's silence. A wedged owner stops stamping and the sweep still fires.
                from cron.executions import touch_execution_progress
                progress = state['progress_at']
                await asyncio.to_thread(touch_execution_progress, request_id)
            if state['status'] == 'terminal':
                job.update(state.get('job_flags') or {})
                # The run's own session holds its answer; delivery names it (see _deliver_result).
                job['_run_session_id'] = receipt.get('session_id')
                return tuple(state['result'])
            if state['status'] == 'unknown':
                raise CronExecutionUnknown('unknown_execution: cron admission was not replayed')
            await asyncio.sleep(delay)
            delay = min(delay * 2, 2.0)

    async def remote():
        async with recovering_cron_client(params) as call:
            return await observe(call)

    try:
        if owner is not None:
            authority, loop = owner
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is loop:
                raise RuntimeError('cron synchronous execution must run off the owner event loop')
            return asyncio.run_coroutine_threadsafe(
                observe(lambda op, data: operation(authority, op, data)), loop).result()
        return asyncio.run(remote())
    except Exception as exc:
        if record.get('worker_result') is not None:
            return tuple(record['worker_result']['result'])
        if attempted:
            identity = f"job_id={job['id']} request_id={request_id} receipt={record.get('receipt')}"
            raise CronExecutionUnknown(
                f'Cron execution unverified; {identity}; reconcile {journal} '
                f'{type(exc).__name__}: {exc}') from exc
        from cron.dependency_timeout import name_gateway_handshake_timeout
        exc = name_gateway_handshake_timeout(exc)
        error = f'{error_type_name(exc)}: {exc}'
        if _handshake_failure(exc):
            # Nothing reached the owner: the firing scheduler may defer this fire, not fail it.
            job[NOT_STARTED_FLAG] = True
        return False, f'# Cron Job: {job["id"]} (FAILED)\n\n{error}\n', '', error


def _handshake_failure(exc):
    """A connect/ticket/WebSocket-open failure before any submit: a stalled or absent owner's
    transport, never an owner refusal (``GatewayRPCError``) or a protocol/version mismatch."""
    from hermes_cli.gateway_client import GatewayClientError, GatewayRPCError, GatewayUnavailableError
    if isinstance(exc, GatewayUnavailableError):
        # Nothing was submitted. An update drain or a slow start is transient; a gateway that could not
        # start at all stays a visible failure.
        return getattr(exc, 'state', None) in ('draining', 'starting')
    if isinstance(exc, GatewayRPCError):
        return False
    if isinstance(exc, OSError):  # TimeoutError and socket.timeout included
        return True
    if isinstance(exc, GatewayClientError):
        # connect_gateway wraps the WebSocket open; the control socket reports its own deadline.
        return isinstance(exc.__cause__, OSError) or str(exc) == 'Gateway bootstrap timed out'
    return False

def _settled_now(journal):
    """Recovery stamps canonical_settled after import; re-read rather than trust the pre-recover copy."""
    try:
        return bool(json.loads(journal.read_text(encoding='utf-8-sig')).get('canonical_settled'))
    except (OSError, ValueError):
        return False


def _capture_unsettled(journal, record, pending, received):
    """True when the journal holds a capture that neither recovery nor the booked receipt imported."""
    if not pending or _settled_now(journal):
        return False
    captured = (record.get('worker_result') or {}).get('result')
    return json.dumps(captured) != json.dumps(received)


def _set_aside_unsettled(journal):
    """Move an unimported capture out of the replay glob, keeping its bytes."""
    import logging
    target = journal.with_name(journal.name + '.unsettled')
    journal.replace(target)
    logging.getLogger(__name__).warning(
        'cron journal %s kept as %s: terminal admission did not import its captured result',
        journal.name, target.name)


def retire_completed_journal(job_id, execution_id):
    """Lift only this run's uncertainty pause, in the same transaction that retires its link."""
    from cron.jobs import _jobs_lock

    journal = journal_path(job_id, execution_id)
    with _jobs_lock():
        record = json.loads(journal.read_text(encoding='utf-8-sig')) if journal.exists() else {}
        # A detached result still needs its SAME canonical admission to settle first.
        if 'worker_result' not in record or record.get('canonical_settled'):
            _lift_pause(job_id, record.get('pause_recorded'))
            journal.unlink(missing_ok=True)
            journal.with_suffix('.cancel').unlink(missing_ok=True)


def _observe_unverified(journal, state, current):
    """Bound a never-committed submit; a receipt/worker capture is never aged into failure."""
    from cron.jobs import _jobs_lock
    from utils import atomic_json_write

    with _jobs_lock():
        record = json.loads(journal.read_text(encoding='utf-8-sig'))
        # Legacy journals have no start stamp. Preserve their original mtime before pause writes.
        started = record.setdefault('submit_started_at', journal.stat().st_mtime)
        record['missing_reads'] = record.get('missing_reads', 0) + 1 if state['status'] == 'missing' else 0
        if state.get('admission_id') and state.get('session_id'):
            record['receipt'] = {key: state[key] for key in ('session_id', 'admission_id')}
        if state['status'] in ('missing', 'unknown') and not record.get('pause_recorded'):
            reason = 'Canonical cron unverified; no automatic re-execution'
            pause = _pause_unless_paused(record['params']['job_id'], reason)
            if pause:
                record['pause_recorded'] = pause
        if (state['status'] == 'missing' and not record.get('receipt') and 'worker_result' not in record
                and time.time() - started >= MISSING_SUBMIT_GRACE_SECONDS
                and record['missing_reads'] >= MISSING_SUBMIT_READS and (record.get('job') or current)):
            error = (f'Submit never committed; verified by {MISSING_SUBMIT_GRACE_SECONDS}s grace '
                     f'and {record["missing_reads"]} consecutive missing owner reads')
            record['refusal'] = [False, '', '', error]
            record.setdefault('job', current)
            state = {'status': 'terminal', 'result': record['refusal'], 'job': record['job']}
        atomic_json_write(journal, record, mode=0o600, fsync_dir=True)
        return record, state


def _reset_missing_reads(journal):
    """A refused/failed read breaks the streak; it is not another absence observation."""
    from cron.jobs import _jobs_lock
    from utils import atomic_json_write

    with _jobs_lock():
        if journal.exists():
            record = json.loads(journal.read_text(encoding='utf-8-sig'))
            if record.get('missing_reads'):
                record['missing_reads'] = 0
                atomic_json_write(journal, record, mode=0o600, fsync_dir=True)


def _retire_deleted_job(state, params, journal):
    """Retire the admission of a job deleted before its receipt was recovered, publishing nothing.

    The live tail refuses a deleted job's output and delivery through its fire-claim fence, and
    lets them through only for a run that removed its own record (``self_removal_delivery_allowed``,
    a marker local to that run). Recovery fences on no claim and is never that run, so a missing
    record means the operator deleted the job: saving would re-create the output directory
    ``remove_job`` deleted and delivering would announce a job that no longer exists."""
    from cron.executions import recover_receipted_execution
    from cron.jobs import get_job
    if state['status'] not in {'missing', 'terminal'} or get_job(params['job_id']) is not None:
        return False
    if state['status'] == 'terminal':
        recover_receipted_execution(params['request_id'], params['job_id'], success=False,
                                    error='Cron job removed before its result was recovered')
    journal.unlink(missing_ok=True)
    return True


def _recovery_state(journal, record, params, allow_connect):
    """The admission state a recovery pass observes: the recorded refusal, else the owning
    gateway's ``recover`` answer. None leaves the journal for the next live owner."""
    from gateway.session_cron import owner_for_home, operation
    from hermes_constants import get_hermes_home
    from hermes_cli.gateway_client import connect_gateway

    if 'refusal' in record:
        return {'status': 'terminal', 'result': record['refusal'], 'job': record['job']}
    owner = owner_for_home(get_hermes_home())
    if owner is None and not allow_connect:
        return None

    async def observe():
        if owner is not None:
            return await operation(owner[0], 'recover', params)
        async with connect_gateway() as client:
            return await client.rpc('cron.recover', **params)
    try:
        if owner is not None:
            return asyncio.run_coroutine_threadsafe(observe(), owner[1]).result(timeout=20)
        return asyncio.run(observe())
    except Exception:
        _reset_missing_reads(journal)
        raise


def _defer_refused_fire(record, row):
    """Restore the occurrence of a fire the owner refused before admission (busy store) whose
    firer died before its own deferral. False leaves it on the base refusal path: a manual fire,
    an operator cancel, a lost claim or busy fire fence, or a row past the body gate fails visibly."""
    from cron.executions import recover_receipted_execution
    from cron.scheduler_control import defer_unstarted_fire_once

    params, job = record['params'], record.get('job') or {}
    if (row is None or row.get('job_id') != params['job_id'] or row.get('body_phase') is not None
            or row.get('status') not in {'claimed', 'running', 'unknown'}):
        return False
    error = record['refusal'][3]
    # An earlier restore by this attempt (its firer or a prior pass) counts as deferred: settle
    # the row and journal only, never book the refusal too.
    outcome = defer_unstarted_fire_once(job, error, pause=record.get('pause_recorded'),
                                        execution_id=params['request_id'])
    if outcome is None:
        return False
    detail = ('Not started; occurrence superseded by an operator edit: ' if outcome == 'superseded'
              else 'Not started; occurrence deferred: ') + error
    recover_receipted_execution(params['request_id'], params['job_id'], success=False, error=detail,
                                delivery_outcome='deferred')
    retire_completed_journal(params['job_id'], params['request_id'])
    return True


def reconcile_pending(*, allow_connect=True):
    """Observe prepared fires; never submit missing or interrupted work.

    With allow_connect=False, a headless tick leaves durable receipts for the next
    live owner instead of ensuring or spawning a gateway.
    """
    from hermes_constants import get_hermes_home
    from cron.executions import FIRER_FINISHED_STATES, execution_owner_live, get_execution
    from cron.jobs import get_job
    from cron.scheduler import (_RunDelivery, _FireOwnership, _apply_agent_failure_marker,
                                _fire_secret_scope, _save_compose_deliver)
    from cron.scheduler_bookkeeping import fail_empty_response, finish_completed_run
    import logging

    root = get_hermes_home() / 'cron' / 'admissions'
    for journal in sorted(root.glob('*.json')):
        try:
            record = json.loads(journal.read_text(encoding='utf-8-sig'))
            params = record['params']
            if journal != journal_path(params['job_id'], params['request_id']):
                raise ValueError('cron journal identity conflict')
            if execution_owner_live(params['request_id'], params['job_id']):
                # Its firer (this process included) still owns the row and its tail: re-saving the
                # output or re-marking the job on every tick would duplicate its side effects.
                continue
            row = get_execution(params['request_id'])
            if (row is not None and row.get('body_phase') == 'attach_lost'
                    and 'worker_result' not in record and record.get('job')):
                from cron.scheduler_worker_failure import defer_proven_unstarted_worker
                if row.get('delivery_outcome') == 'deferred':
                    retire_completed_journal(params['job_id'], params['request_id'])
                    continue
                if defer_proven_unstarted_worker(record['job'], row, pause=record.get('pause_recorded')):
                    # Local body gate + proved dead owner replaces guesswork from a lost
                    # RPC answer. Do not re-submit, replay a result, or pause this fire.
                    continue
                # A refused deferral falls through to the base recovery path by design.
            terminal_execution = (row is not None and row['job_id'] == params['job_id']
                                  and row['status'] in FIRER_FINISHED_STATES)
            current = get_job(params['job_id'])
            booked_completion = row is None and params['request_id'] in (current or {}).get('canonical_completions', [])
            pending_canonical = 'worker_result' in record and not record.get('canonical_settled')
            if (terminal_execution or booked_completion) and not pending_canonical:
                retire_completed_journal(params['job_id'], params['request_id'])
                continue
            if record.get('not_started') and 'refusal' in record and _defer_refused_fire(record, row):
                continue
            state = _recovery_state(journal, record, params, allow_connect)
            if state is None:
                continue
            if terminal_execution or booked_completion:
                # The worker already booked output/delivery, but the replacement
                # owner must import its captured result before deleting the only link.
                # A terminal admission is final even if its immutable result differs
                # from the capture and recover could not stamp canonical_settled.
                if state['status'] == 'terminal':
                    if _capture_unsettled(journal, record, pending_canonical, state.get('result')):
                        # The capture was never imported, so this journal holds its only
                        # copy. Retire it from replay without destroying that evidence.
                        _set_aside_unsettled(journal)
                    else:
                        journal.unlink(missing_ok=True)
                    journal.with_suffix('.cancel').unlink(missing_ok=True)
                continue
            if _retire_deleted_job(state, params, journal):
                continue
            if state['status'] != 'terminal':
                record, state = _observe_unverified(journal, state, current)
                if state['status'] != 'terminal':
                    continue
            received = state['result']
            success, output, answer, error = received
            job = dict(state['job'], **(state.get('job_flags') or {}))
            job['execution_id'] = params['request_id']
            job['_run_session_id'] = state.get('session_id')
            # The same result verdicts as the ordinary tail: an agent-declared [CRON_FAILURE] and a
            # blank answer are failures, whichever process books them.
            success, error, declared = _apply_agent_failure_marker(job, success, error, answer)
            delivery = _RunDelivery(job, success, error, agent_declared=declared)
            # The canonical receipt supplies the result; a dead scheduler's fire claim does not
            # authorize replay and must not prevent finishing its durable bookkeeping.
            fence = _FireOwnership(dict(job, fire_claim=None))
            # The fire body resolves delivery inside the firing profile's secret scope
            # (_install_fire_secret_scope); recovery runs on the tick path, which installs none, so
            # the recovery tail must bind the same scope itself: the delivery lookup reads
            # <PLATFORM>_HOME_CHANNEL through get_secret and fails closed under multiplexing (#151918).
            with _fire_secret_scope():
                _save_compose_deliver(delivery, fence, answer, output if output.strip() else None, adapters=None,
                                     loop=None, verbose=False, execution_token=None)
                fail_empty_response(delivery, answer)
            if finish_completed_run(delivery, None, params['request_id'], recovered=True):
                # No execution row may remain to fence the next tick (legacy or
                # pruned runs). Successful recovery is itself terminal bookkeeping.
                if _capture_unsettled(journal, record, pending_canonical, received):
                    # Booked from a receipt that is not the capture: keep the capture's only copy.
                    _set_aside_unsettled(journal)
                else:
                    journal.unlink(missing_ok=True)
                journal.with_suffix('.cancel').unlink(missing_ok=True)
                _lift_pause(params['job_id'], record.get('pause_recorded'))
        except Exception:
            logging.getLogger(__name__).warning('Cron receipt recovery deferred: %s', journal, exc_info=True)
