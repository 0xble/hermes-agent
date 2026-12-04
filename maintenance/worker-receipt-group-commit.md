# Worker receipt group commit

Fork patch identity: `worker-receipt-group-commit`.

## Required behavior

Managed-worker receipts (`apply_worker_receipt`, every `worker.persist` family) that are waiting
for the state.db writer at the same moment share one transaction and one commit
(`hermes_state_receipt_batch.submit`). The first receipt with nothing in flight leads: it takes the
writer through the ordinary `SessionDB._execute_write` path and, inside the transaction, drains
up to `MAX_BATCH` (32) queued receipts, each in its own savepoint. Each caller is answered only
after that commit. The oldest receipt still queued then leads the next batch.

Patience is per receipt, as before. A receipt still queued when its own patience runs out leaves
the queue and gets the previous path's `WriterMutexTimeout`, however long the backlog. A receipt a
leader has drained is committing and always waits for that transaction's answer, so a timeout is
never reported for a receipt that may already be durable. Its wait past its own patience is
bounded by the leader's patience plus one transaction.

- `synchronous=FULL` and the WAL settings are unchanged. A crash loses only receipts that were
  never acknowledged, which the worker journal resends.
- Each receipt keeps its own sequence, epoch and `(execution, sequence, digest)` fence SQL. Its
  callback runs in the caller's own `contextvars` context, so the in-transaction privacy check sees
  the caller's incognito scope, not the leader's. The leader holds privacy admission through COMMIT.
- A receipt whose callback raises rolls back to its savepoint and retries alone on the previous
  path in its own thread, so it reports the error it would have reported alone. The others commit.
- A failure of the shared transaction itself (I/O, commit, patience, a privacy refusal of the
  batch) sends every member back to the previous path. A member that did commit replays its stored
  answer from the digest fence.
- A batch of 1 is the previous transaction, with errors raised unchanged.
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

Contract tests: `tests/hermes_state/test_worker_receipt_group_commit.py`.

The tests cover a burst committing once, a failing member failing alone with its solo error, the
sequence and digest fences inside one batch, per-worker order across batches, a member that turned
private while queued, caller-context privacy, a failed shared commit falling back per member, heavy
operations staying solo, a backlog draining in batches of `MAX_BATCH`, queued receipts timing out
at their own patience under a stalled writer, a committing receipt never reporting a timeout, and
the burst benchmark.

## Retirement and rollback

Retire when upstream batches worker receipt commits equivalently. Revert the commit carrying
`Fork-Patch: worker-receipt-group-commit`.
