"""Group commit for managed-worker receipts.

Every ``worker.persist`` receipt used to be its own ``BEGIN IMMEDIATE`` ... ``COMMIT``, so a
burst of N workers paid N ``synchronous=FULL`` WAL syncs back to back while every other writer
queued behind the mutex. Receipts that arrive while one is waiting for (or holding) the writer
now ride the same transaction, each in its own savepoint, and each caller is answered only after
that transaction commits.

Leader and followers: the first caller with nothing in flight leads. It takes the writer through
the ordinary ``SessionDB._execute_write`` path (privacy admission, retry and commit handling, with
its own remaining patience) and, inside the transaction, drains up to ``MAX_BATCH`` queued receipts.
After the commit the oldest receipt still queued leads the next batch.

Patience is per receipt, as before. A receipt still queued when its own patience runs out leaves
the queue and gets the solo path's ``WriterMutexTimeout``, however long the backlog. A receipt a
leader has drained is committing and always waits for that transaction's answer, so a timeout is
never reported for a receipt that may already be durable. Its wait past its own patience is
bounded by the leader's patience plus one transaction.

Per-receipt behavior is unchanged:

- each receipt's callback runs in the caller's own ``contextvars`` context, so its privacy check
  sees the caller's incognito scope exactly as the solo path does. The leader holds privacy
  admission through COMMIT for the whole batch, and a member whose owners turned private refuses
  inside its savepoint and then gets the solo path's refusal;
- sequence, epoch and digest fencing are the receipt's own SQL, unchanged;
- a receipt whose callback raises is rolled back to its savepoint and retried alone on the solo
  path in its own thread, so it reports exactly the error it would have alone and never fails the
  others;
- an error that aborts the whole shared transaction (I/O, commit failure) sends every receipt in
  it back to the solo path. A receipt whose commit did land replays its stored result from the
  (execution, sequence, digest) fence, so no receipt is applied twice or answered wrongly;
- a batch of one is the solo transaction, with its errors raised unchanged.

``synchronous=FULL`` is untouched: a crash can lose only uncommitted receipts, which were never
acknowledged.
"""
from __future__ import annotations

import contextvars
import sqlite3
import threading
import time
from typing import Any, Callable

# Bounds one transaction's hold. A batch never grows past this many receipts.
MAX_BATCH = 32

# Receipts whose callback alone can hold the writer for seconds (display fold, archive copy,
# terminal compaction). Batching them would hold every batched receipt behind that work.
SOLO_OPERATIONS = frozenset({'compression.archive', 'compression.publish', 'execution.finish'})

# A member that rolled back to its savepoint retries alone with at least this much patience.
RETRY_FLOOR_S = 1.0

# A promoted leader with less patience left than this times out instead of starting a write.
_MIN_LEAD_PATIENCE_S = 0.05

_SAVEPOINT = 'worker_receipt_member'
_queues_lock = threading.Lock()


class _Member:
    __slots__ = ('guarded', 'owners', 'context', 'started', 'deadline', 'done', 'lead', 'result', 'error',
                 'retry')

    def __init__(self, guarded: Callable, owners: tuple, patience_s: float) -> None:
        self.guarded = guarded
        self.owners = owners
        self.context = contextvars.copy_context()
        self.started = time.monotonic()
        self.deadline = self.started + patience_s
        self.done = threading.Event()
        self.lead = False
        self.result: Any = None
        self.error: BaseException | None = None
        self.retry = False

    def waited(self) -> float:
        return time.monotonic() - self.started


class _Queue:
    __slots__ = ('lock', 'pending', 'leading')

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


def _member_error_is_local(exc: BaseException) -> bool:
    """Errors a savepoint can contain. Engine-level failures abort the whole transaction."""
    if not isinstance(exc, Exception):
        return False
    return not isinstance(exc, sqlite3.DatabaseError) or isinstance(exc, sqlite3.IntegrityError)


def submit(db, guarded: Callable, owners: tuple, operation: str, *, patience_s: float,
           solo: Callable[[float], Any]) -> Any:
    """Commit one prepared receipt, sharing the transaction with concurrent receipts.

    ``guarded(conn)`` is the receipt's ownership-checked write. ``solo(patience_s)`` runs it alone
    on the existing path and is used for heavy operations and for any member that rolled back.
    A retry gets the receipt's remaining patience (at least ``RETRY_FLOOR_S``), so a batch never
    makes a receipt wait longer than it would have alone by more than that floor.
    """
    if operation in SOLO_OPERATIONS:
        return solo(patience_s)
    member = _Member(guarded, owners, patience_s)
    queue = _queue(db)
    with queue.lock:
        queue.pending.append(member)
        if not queue.leading:
            queue.leading = member.lead = True
    if not member.lead:
        _follow(queue, member)
    if member.lead:
        _lead(db, queue, member)
    if member.retry:
        return solo(max(RETRY_FLOOR_S, member.deadline - time.monotonic()))
    if member.error is not None:
        raise member.error
    return member.result


def _follow(queue: _Queue, member: _Member) -> None:
    """Wait for this receipt's batch, bounded by its own patience while it is still queued.

    A receipt still in the queue at its deadline leaves it and times out exactly as a solo write
    would on the writer mutex, however many batches are ahead of it. Once a leader drained it into
    a transaction it is committing and waits for that answer: a timeout then would report failure
    for a receipt that may already be durable.
    """
    if member.done.wait(max(0.0, member.deadline - time.monotonic())):
        return
    with queue.lock:
        queued = member in queue.pending and not member.lead
        if queued:
            queue.pending.remove(member)
    if not queued:
        member.done.wait()
        return
    _time_out(member)


def _time_out(member: _Member) -> None:
    """The solo path's answer for a writer that stayed busy past this receipt's patience."""
    from hermes_state_write import WriterMutexTimeout, note_writer_pressure
    note_writer_pressure(member.waited())
    member.error = WriterMutexTimeout(
        "database is locked (in-process state.db writer mutex exceeded write patience)")


def _run(member: _Member, conn) -> Any:
    # The caller's own context: its incognito scope decides its privacy check, as on the solo path.
    return member.context.run(member.guarded, conn)


def _lead(db, queue: _Queue, leader: _Member) -> None:
    batch: list[_Member] = []
    # ``state_lock`` waits on the mutex without a bound once the deadline has passed at its own
    # check, so a sliver of patience could turn into an unbounded wait. Below the floor, time out.
    remaining = leader.deadline - time.monotonic()
    if remaining <= _MIN_LEAD_PATIENCE_S:
        # Promoted after its own patience ran out: answer as the solo path would and pass the
        # lead on, rather than starting a write this receipt would not have waited for.
        _time_out(leader)
        _handoff(queue, batch, leader)
        return

    def write(conn):
        with queue.lock:
            room = MAX_BATCH - len(batch)
            batch.extend(queue.pending[:room])
            del queue.pending[:room]
        outcomes = []
        if len(batch) == 1:
            # Alone: exactly the solo transaction, errors propagate to the writer's own handling.
            return [(True, _run(batch[0], conn))]
        from hermes_state_write_metrics import add_write_rows
        add_write_rows('receipt_batch', len(batch))
        for member in batch:
            conn.execute(f'SAVEPOINT {_SAVEPOINT}')
            try:
                result = _run(member, conn)
            except BaseException as exc:
                if not _member_error_is_local(exc):
                    raise
                conn.execute(f'ROLLBACK TO {_SAVEPOINT}')
                conn.execute(f'RELEASE {_SAVEPOINT}')
                outcomes.append((False, None))
                continue
            conn.execute(f'RELEASE {_SAVEPOINT}')
            outcomes.append((True, result))
        return outcomes

    setattr(write, '_state_operation', 'worker.receipt_batch')
    skipped = object()
    try:
        try:
            outcomes = db._execute_write(write, session_ids=leader.owners, skip_result=skipped,
                                         patience_s=remaining)
        except BaseException as exc:
            if not isinstance(exc, Exception):
                # Interrupt or exit in the leader's thread: the followers retry on their own.
                for member in batch:
                    member.retry = member is not leader
                raise
            if len(batch) > 1:
                # The shared transaction failed (I/O, commit, patience after a retry). Nothing
                # was acknowledged; each receipt retries alone and gets its own answer. A receipt
                # that did commit before an ambiguous failure replays from its digest fence.
                for member in batch:
                    member.retry = True
            else:
                if not batch:
                    batch.append(_take(queue, leader))
                batch[0].error = exc
        else:
            if outcomes is skipped:
                # Privacy admission refused the transaction, possibly on a retry after members
                # were drained. Nothing committed: each member's solo path decides its own answer.
                if leader not in batch:
                    batch.append(_take(queue, leader))
                for member in batch:
                    member.retry = True
            else:
                for member, (ok, result) in zip(batch, outcomes):
                    member.result = result
                    member.retry = not ok
    finally:
        _handoff(queue, batch, leader)


def _take(queue: _Queue, member: _Member) -> _Member:
    with queue.lock:
        if member in queue.pending:
            queue.pending.remove(member)
    return member


def _handoff(queue: _Queue, batch: list[_Member], leader: _Member) -> None:
    """Answer the batch, then pass leadership to the oldest receipt still queued."""
    if leader not in batch:  # the writer raised before draining (e.g. mutex patience)
        batch.append(_take(queue, leader))
    with queue.lock:
        if queue.pending:
            successor = queue.pending[0]
            successor.lead = True
        else:
            successor = None
            queue.leading = False
    for member in batch:
        if member is not leader:
            member.done.set()
    if successor is not None:
        successor.done.set()
