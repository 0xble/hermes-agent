"""Coalesce queued worker receipts without changing their durability fence."""
from __future__ import annotations

import contextvars
import sqlite3
import threading
import time
from typing import Any, Callable

from hermes_state_runtime_privacy import require_public
from hermes_state_write import WriterMutexTimeout, note_writer_pressure
from hermes_state_write_metrics import add_write_rows, current_write_metrics

MAX_BATCH = 32
# Stop adding members once a batch has held the writer mutex this long. Members are I/O-bound
# on a large store, so an unbounded batch starves every other writer for seconds.
HOLD_BUDGET_S = 1.0
# Members faster than this stay out of the slow-write line, which names the rest.
SLOW_MEMBER_S = 1.0
# These operations can hold the mutex for seconds even without peers.
SOLO_OPERATIONS = frozenset({'compression.archive', 'compression.publish', 'execution.finish'})
_SAVEPOINT = 'worker_receipt_member'
_queues_lock = threading.Lock()


class _Member:
    def __init__(self, guarded: Callable, owners: tuple, patience_s: float, execution_id: str, solo: Callable,
                 operation: str = 'worker.receipt_batch') -> None:
        self.guarded = guarded
        self.owners = owners
        self.execution_id = execution_id
        self.solo = solo
        self.operation = operation
        self.context = contextvars.copy_context()
        self.started = time.monotonic()
        self.deadline = self.started + patience_s
        self.done = threading.Event()
        self.lead = False
        self.result: Any = None
        self.error: BaseException | None = None


class _Queue:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.pending: list[_Member] = []
        self.leading = False


def _queue(db) -> _Queue:
    queue = getattr(db, '_worker_receipt_queue', None)
    if queue is None:
        with _queues_lock:
            queue = getattr(db, '_worker_receipt_queue', None)
            if queue is None:
                queue = _Queue()
                db._worker_receipt_queue = queue
    return queue


def submit(db, guarded: Callable, owners: tuple, operation: str, execution_id: str, *,
           patience_s: float, solo: Callable) -> Any:
    """Answer only after commit, a definitive refusal, or a non-ACK that preserves the journal."""
    if operation in SOLO_OPERATIONS:
        return solo(patience_s=patience_s)
    member = _Member(guarded, owners, patience_s, execution_id, solo, operation)
    queue = _queue(db)
    with queue.lock:
        queue.pending.append(member)
        if not queue.leading:
            queue.leading = member.lead = True
    if not member.lead:
        _follow(queue, member)
    if member.lead:
        _lead(db, queue, member)
    if member.error is not None:
        raise member.error
    return member.result


def _follow(queue: _Queue, member: _Member) -> None:
    # A drained member, or one promoted to lead, is no longer ours to cancel.
    if member.done.wait(max(0.0, member.deadline - time.monotonic())):
        return
    with queue.lock:
        queued = member in queue.pending and not member.lead
        if queued:
            queue.pending.remove(member)
    if queued:
        member.error = _time_out(member)
    else:
        member.done.wait()


def _time_out(member: _Member) -> WriterMutexTimeout:
    note_writer_pressure(time.monotonic() - member.started)
    return WriterMutexTimeout(
        'database is locked (in-process state.db writer mutex exceeded write patience)')


def _drain(queue: _Queue, leader: _Member, cohort: set[_Member], batch: list[_Member]) -> None:
    # The worker journal sends one entry per execution at a time. Keep any duplicate or
    # successor in the queue until its predecessor answers, including during solo recovery.
    with queue.lock:
        queue.pending.remove(leader)
        batch.append(leader)
        executions = {leader.execution_id}
        remaining = []
        for member in queue.pending:
            if member not in cohort or len(batch) == MAX_BATCH or member.execution_id in executions:
                remaining.append(member)
            elif time.monotonic() >= member.deadline:
                member.error = _time_out(member)
                member.done.set()
            else:
                batch.append(member)
                executions.add(member.execution_id)
        queue.pending = remaining


def _prepare_admission(queue: _Queue, leader: _Member, batch: list[_Member],
                       hold: list[float]) -> Callable[[], None]:
    # Runs right after the writer mutex is taken, so this is where the hold clock starts.
    # Each attempt restarts it: a retried BEGIN holds the mutex again.
    hold[:] = [time.monotonic()]
    # Freeze membership before shared admission, not inside it. A receipt that arrives
    # after this point must enter a fresh gate, behind any pending private boundary.
    with queue.lock:
        cohort = set(queue.pending) if not batch else set()

    def admit_members():
        from hermes_state_runtime import RuntimeStoreError
        if time.monotonic() >= leader.deadline:
            raise _time_out(leader)
        if not batch:
            _drain(queue, leader, cohort, batch)
        # Only a BEGIN that never ran the callback may retry this admission. Recheck
        # captured owners, preserving final refusals and the original cohort on retry.
        for member in batch:
            if member.error is not None:
                continue
            if time.monotonic() >= member.deadline:
                member.error = _time_out(member)
                continue
            try:
                member.context.run(require_public, member.owners)
            except RuntimeStoreError as exc:
                member.error = exc

    return admit_members


def _run(member: _Member, conn) -> Any:
    # The shared admission freezes the privacy registry through COMMIT. Check captured
    # owners *as well as* the current owners resolved by guarded(), in the member's context.
    metrics = current_write_metrics.get()

    def guarded():
        token = current_write_metrics.set(metrics)
        try:
            require_public(member.owners)
            return member.guarded(conn)
        finally:
            current_write_metrics.reset(token)

    return member.context.run(guarded)


def _definitive_refusal(exc: BaseException | None) -> bool:
    from hermes_state_runtime import RuntimeStoreError
    return isinstance(exc, (RuntimeStoreError, WriterMutexTimeout))


def _execute_members(conn, batch: list[_Member], started: float, queue: _Queue) -> list[_Member]:
    """Run members until the hold budget is spent. Returns the members left for a later batch.

    ``started`` is when the writer mutex was taken. Each member is I/O-bound on a large store,
    so one batch of many can hold the mutex for seconds while every other writer waits. Past the
    budget the unrun members are cut from ``batch`` and requeued at the queue front, behind this
    commit. A member already refused at admission stays in ``batch`` so its refusal is settled
    now and cannot be overwritten by a later queue timeout.

    The deadline check and the requeue share one ``queue.lock`` critical section. A follower
    reaching its deadline decides under the same lock whether it is still queued, so it either
    times out of the queue or sees a member that is already running, never one in between."""
    for index, member in enumerate(batch):
        later = [m for m in batch[index:] if m.error is None]
        if index and later and time.monotonic() - started >= HOLD_BUDGET_S:
            with queue.lock:
                # A member past its own patience stays: a drained receipt must never report a timeout.
                if all(time.monotonic() < m.deadline for m in later):
                    batch[index:] = [m for m in batch[index:] if m.error is not None]
                    queue.pending[:0] = [m for m in later if m not in queue.pending]
                    add_write_rows('receipt_batch', len(batch))
                    return later
        if member.error is not None:
            continue  # Refused at admission, before SQLite saw this member.
        conn.execute(f'SAVEPOINT {_SAVEPOINT}')
        member_started = time.monotonic()
        member_cpu = time.thread_time()
        try:
            member.result = _run(member, conn)
        except Exception as exc:
            member.error = exc
            if isinstance(exc, sqlite3.Error) and not isinstance(exc, sqlite3.IntegrityError):
                raise  # The engine may have aborted the outer transaction.
            conn.execute(f'ROLLBACK TO {_SAVEPOINT}')
        finally:
            _note_slow_member(member, time.monotonic() - member_started, time.thread_time() - member_cpu)
        conn.execute(f'RELEASE {_SAVEPOINT}')
    add_write_rows('receipt_batch', len(batch))
    return []


def _note_slow_member(member: _Member, wall_s: float, cpu_s: float) -> None:
    """Name the batch member that held the leader, so a long hold is attributable."""
    metrics = current_write_metrics.get()
    if metrics is not None and wall_s >= SLOW_MEMBER_S:
        metrics.add_time(f'member[{member.operation[:60]}]', wall_s)
        metrics.add_time(f'member[{member.operation[:60]}]_cpu', cpu_s)


def _retry_member(member: _Member) -> None:
    if _definitive_refusal(member.error):
        return  # A definitive refusal cannot become an ACK on a later privacy or state change.
    remaining = member.deadline - time.monotonic()
    if remaining <= 0:
        if member.error is None:
            member.error = _time_out(member)
        return
    try:
        member.result = member.context.run(member.solo, patience_s=remaining,
                                           write_deadline=member.deadline, retry_callback=False)
        member.error = None
    # health: allow BLE001 -- Transfer the original error to this receipt's caller without logging its payload.
    except Exception as exc:
        member.error = exc


def _lead(db, queue: _Queue, leader: _Member) -> None:
    from hermes_state_runtime import RuntimeStoreError
    batch: list[_Member] = []
    callback_finished = False
    hold: list[float] = []
    skipped = object()

    def write(conn):
        nonlocal callback_finished
        # Deferred members are requeued inside the cut, not at handoff: a stalled COMMIT must
        # not strand a receipt that never ran outside the queue where its follower can time it out.
        _execute_members(conn, batch, hold[0], queue)
        callback_finished = True

    # Keep the batch identity for retry/injection hooks, while preserving the
    # caller's logical operation in diagnostics. A batch can contain different
    # receipt operations, so the leader's operation names the observed commit.
    write.__dict__['_state_operation'] = 'worker.receipt_batch'
    write.__dict__['_state_operation_detail'] = leader.operation
    try:
        try:
            result = db._execute_write(write, session_ids=leader.owners, skip_result=skipped,
                                       patience_s=leader.deadline - leader.started,
                                       write_deadline=leader.deadline, retry_callback=False,
                                       prepare_admission=lambda: _prepare_admission(queue, leader, batch, hold))
        # health: allow BLE001 -- Settle all waiting callers, never log an exception containing receipt data.
        except Exception as exc:
            if not batch:
                leader.error = exc
            elif callback_finished:
                # COMMIT or post-commit maintenance raised. A later timeout or privacy refusal
                # cannot prove non-commit. Keep the worker's exact entry pending for reconciliation.
                for member in batch:
                    if not _definitive_refusal(member.error):
                        member.error = RuntimeStoreError('storage_unavailable')
            else:
                for member in batch:
                    _retry_member(member)
        else:
            if result is skipped:
                leader.error = RuntimeStoreError('privacy_denied')
            for member in batch:
                if result is skipped or member.error is not None:
                    _retry_member(member)
    except BaseException:
        # An interrupted leader cannot vouch for any follower it has not answered.
        for member in batch:
            if member is not leader and not _definitive_refusal(member.error):
                member.error = RuntimeStoreError('storage_unavailable')
        raise
    finally:
        _handoff(queue, batch, leader)


def _handoff(queue: _Queue, batch: list[_Member], leader: _Member) -> None:
    with queue.lock:
        if leader in queue.pending:
            queue.pending.remove(leader)
        successor = queue.pending[0] if queue.pending else None
        if successor is None:
            queue.leading = False
        else:
            successor.lead = True
    for member in batch:
        if member is not leader:
            member.done.set()
    if successor is not None:
        successor.done.set()
