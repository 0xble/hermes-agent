# Release retention: finished cron executions do not pin releases

Fork patch identity: `release-retention-terminal-pins`.

## Required behavior

`hermes_cli.immutable_releases.retain()` keeps the current and previous releases,
recent rollback candidates, releases that a live process imports, receipt pins, and
releases named by the cron execution ledger (`~/.hermes/cron/executions.db`).

`claimed`, `running`, NULL and unrecognized statuses pin their release. An
`unknown` row means the owner disappeared. It pins for 3 days after the claim
(`UNKNOWN_EXECUTION_PIN_DAYS`), or indefinitely if the claim time is missing or
unreadable. Finished rows (`completed`, `failed`, `cancelled`, `missed`) do not
pin. Otherwise every release that ever ran a cron job would stay on disk.

A zombie has exited and cannot use a release. Skip it rather than treating its
missing process metadata as a reason to keep every release. Keep the current and
previous releases plus 1 additional rollback candidate (`RELEASE_ROLLBACK_COUNT`).
Leave staging directories to the builder. Directory age does not prove that a
build has stopped. Install GC still waits for checkout removal because existing
checkouts may have preferences and readers without leases.

The check stays fail closed. A ledger without a `status` column pins every row, and
an unreadable ledger raises instead of allowing deletion.

Contract tests: `tests/cron/test_immutable_worker_real.py`,
  `tests/hermes_cli/test_immutable_releases.py`.

## Upstream

Fork-only. Upstream has no immutable release retention.
