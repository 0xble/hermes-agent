# Worker outbox reconciliation

Patch identity: `worker-outbox-reconciliation`.

## Problem

A worker removes a `pending.json` entry only after the canonical owner acknowledges it. Nothing
removes the entry once its worker has exited. A read-only scan of the live profile on 2026-12-07
found 15,034 per-session outbox directories and 1,095 non-empty journals of terminal executions.
499 of those entries had a `worker_receipts` row and 596 did not, so terminal status alone proves
nothing about delivery.

## Behavior

`hermes sessions reconcile-outboxes` (`hermes_cli/sessions_reconcile_outboxes.py`) classifies each
non-empty journal from a read-only `state.db` connection:

- `delivered`: every pending entry has a receipt with the same execution, sequence and payload
  digest (`admission_fingerprint`, the digest `apply_worker_receipt` stores). The journal is
  rewritten with an empty `pending` list and the same `next_sequence`.
- `quarantine`: the execution is terminal or unknown and a receipt is missing or differs. A terminal
  execution refuses every new receipt (`stale_generation`), so replay through the normal persist
  path cannot succeed. The journal is moved byte for byte to `worker-outbox-quarantine/<run>/` with
  a `report.json`.
- `live_execution`: the execution is `registered`, `running` or `unknown`. The
  worker or its adopting successor replays it through `RuntimeSessionStore`, so it is left alone.
- `in_use`: a process holds the journal's `owner.lock`. Left alone.

Dry run by default, scoped to the selected profile (`-p` / `HERMES_HOME`); `--all-profiles` widens it and the apply prompt names each profile. A journal, execution directory or outbox root that is a symlink is never read or written through, and a quarantine never overwrites an earlier copy. `--apply` acts, `--delivered-only` limits it to receipt-proven journals. No
journal is deleted and `state.db` is never written. Apply takes each journal's `owner.lock` (the
same lock `RuntimeSessionStore` holds while a worker owns the journal), then re-reads the journal and
re-proves every entry against `state.db` under that lock. The scan verdict is only a plan, so an entry a
successor appended after the scan is quarantined, never cleared. A symlinked lock is never followed. A
dry run never creates or writes a lock file.

## Verification and lifecycle

Contract tests: `tests/hermes_cli/test_sessions_reconcile_outboxes.py`.

Regression: `scripts/run_tests.sh tests/hermes_cli/test_sessions_reconcile_outboxes.py`. RED on the
unchanged baseline: all 5 cases failed with `ImportError` for the missing module.

Retire when workers or the owner retire a terminal execution's journal themselves. Roll back by
reverting the commit with this patch identity. Quarantined journals stay on disk until Brian
removes them.
