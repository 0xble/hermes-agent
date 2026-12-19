# Zero-cut gateway handover

Patch identity: `zero-cut-handover`.

Published commit `c016f92bbbca7b37162d17ac3384df47d181ae29` (PR #630) omitted its `Fork-Patch` trailer during squash merge. This exact stable patch ID classifies only that published content, so `main` is not rewritten.

Fork-Patch-Backfill: adf8f9ace4f2f1c05c2230edef450a41edf71d06; zero-cut-handover

Published commit `719277e593ab56e545a7ab3d3911017fdfc598fc` (PR #1364, stale native transport rebind) also omitted its trailer during squash merge; its source commit `a5b02e4fa102` carried `Fork-Patch: zero-cut-handover`.

Fork-Patch-Backfill: 0f3af0ef0c43ad57eeedc58dd375566f83698699; zero-cut-handover

## Retirement

Hermes runs 1 gateway per home. Planned restarts use the existing drain and restart path.
Telegram resumes through the ordinary adapter, inbound recovery and durable outbox. An
immutable release or rollback reloads the recorded plist and verifies the resulting service.

The old `gateway.zero_cut_handover.enabled` setting has no effect. Retire any secondary
launchd service before activating this build. If it still owns the gateway, first let its
accepted work finish and verify that the home has a single ordinary service. A stale
`HERMES_GATEWAY_SLOT=b` launch fails before claiming state, and fleet updates skip its
definition. The old `gateway.b.lock` remains part of profile ownership to exclude older
binaries during a restart or rollback. Do not remove a held lock.

No database rewrite is needed. Existing active-turn records retain their token and start
time. Token-matched cleanup still accepts older records with owner metadata. Keep the
separate refusal for residual forward-only deployments described in
[Seamless restart](seamless-restart.md).

Contract tests: `tests/gateway/test_runtime_ownership.py`, `tests/gateway/test_planned_route_wiring.py`, `tests/gateway/test_bounded_adapter_teardown.py`, `tests/gateway/test_durable_outbox.py`, `tests/hermes_cli/test_immutable_release_transactions.py`.
