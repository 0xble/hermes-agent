# Worker receipt group commit

Fork patch identity: `worker-receipt-group-commit`.

## Required behavior

Managed-worker receipts (`apply_worker_receipt`, every `worker.persist` family) that are waiting
for the state.db writer at the same moment share one transaction and one commit
(`persistence/sqlite/workers/_receipt_batch.submit`). The first receipt with nothing in flight leads. It takes the
writer mutex through `SessionDB._execute_write` and freezes up to `MAX_BATCH` (32) queued receipts
before entering shared privacy admission. Later receipts must wait for the next admission. Each
admitted member runs in its own savepoint. A batch has at most 1 receipt per execution. The oldest
receipt still queued leads only after the earlier batch has settled.

Patience is per receipt, as before. A receipt still queued when its own patience runs out leaves
the queue and gets the previous path's `WriterMutexTimeout`, however long the backlog. A receipt a
leader has drained waits for that transaction to settle, even past its own patience. An expired
receipt is never admitted to a batch or to a solo recovery write.

- `synchronous=FULL` and the WAL settings are unchanged. A crash loses only receipts that were
  never acknowledged, which the worker journal resends.
- Each receipt keeps its own sequence, epoch and `(execution, sequence, digest)` fence SQL. Its
  callback runs in the caller's own `contextvars` context, so the in-transaction privacy check sees
  the caller's incognito scope, not the leader's. Under shared privacy admission, each member
  checks its captured and current owners. A privacy refusal is final even if the registry changes.
- A failed callback rolls back to its savepoint. It can retry alone within its original deadline
  unless it already has a definitive refusal. Peers can still commit.
- If a callback aborts the shared transaction before COMMIT, admitted members can retry alone
  before the next batch. If COMMIT or post-commit processing raises, callers receive an unsettled
  result (`storage_unavailable`). The journal keeps each unacknowledged entry, so a later resend
  can resolve it through the original digest fence without starting a different write.
- `compression.archive`, `compression.publish` and `execution.finish` never batch: their callbacks
  alone can hold the writer for seconds.

## Evidence

On 2026-12-03 a 90 s py-spy record of the gateway showed the writer mutex held 88 s of 90, 75 s of
it by worker receipts, with about 21 threads waiting. Each receipt was its own `BEGIN IMMEDIATE`
and `COMMIT`, paying a full WAL sync on a saturated disk. Slow-write lines averaged a 4.72 s acquire
(p50 4.34 s, p90 6.61 s) over 7:00 to 7:45 PM PT.

On a scratch store, 16 workers sending 10 rounds of concurrent receipts took 160 commits, 3.9 s wall
and a 214 ms p50 receipt latency on the previous path, and 14 commits, 0.5 s and 35 ms batched.

## Verification

Contract tests: `tests/persistence_sqlite/core/test_worker_receipt_group_commit.py`.

The tests cover a burst committing once, a failing member failing alone with its solo error, the
sequence and digest fences for overlapping receipts, caller context and write metrics, a queued
owner turning private, confirmed rollback with ordered recovery, a lost answer after COMMIT,
operations staying solo, deadline expiry under backlog, and a burst benchmark.

## Retirement and rollback

Retire when upstream batches worker receipt commits equivalently. Revert the commit carrying
`Fork-Patch: worker-receipt-group-commit`.
