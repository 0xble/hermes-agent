# Runtime Epoch Owner Fence

Load when changing `begin_runtime_epoch`, `initialize_session_authority`, profile ownership reservations, the `tests` package import, or the runtime status fields readiness reads.

Patch identity: `runtime-epoch-owner-fence`.

## Required Behavior

- Both runtime startup and maintenance reserve `gateway.lock` and the legacy `gateway.b.lock` as a unit. A competing reservation fails and releases any earlier claims. An unreadable or held lock cannot grant access.
- A competing process cannot begin an epoch. Writing an epoch requires an exact-home gateway reservation or the calling thread’s own maintenance reservation. An owner’s status response cannot override the locks.
- Importing the `tests` package exports `HERMES_TEST_ISOLATION` (setdefault). A direct `python -` probe that reuses a test helper therefore arms the live-DB guard and fails at its first production `SessionDB()`. Under pytest the conftest replaces the value with its sandbox home.
- `initialize_session_authority` names the store-open failure (the runner's handle-cache error) instead of failing on `None.db_path`.
- The gateway compares each live authority's epoch with the store's. It logs CRITICAL once per unexpected change while this process owns the profile and publishes `runtime_epoch: lost`. Readiness reports it as unavailable. A second claim could disrupt another writer, so only a fresh start claims the epoch and reruns recovery.
- The `tests` marker deliberately reaches the probe's children through the environment. The #82770 escape was a child that lost its parent's isolation, and the conftest marker inherits the same way.

## Incident

On 2026-10-30 at 6:25 PM PT a delegated review agent ran a `python -` probe from a fork worktree. It imported `_busy_owner` from `tests/gateway/test_busy_burst_serial_reader.py`, whose `initialize_session_authority(instance_id='owner')` began epoch 36 on the live `~/.hermes/state.db` while the gateway held 35. The probe inherited the gateway shell's `HERMES_HOME`, ran no conftest and had no pytest ancestor, so the live-DB guard stayed disarmed. Its startup recovery also turned the gateway's started admissions `unknown`. Every later settlement failed `stale_epoch` until a manual restart. AGENTS.md already forbade such probes, so this patch enforces the rule in code.

## Verification and Retirement

The direct-probe test runs a child in a temporary home. The foreign-owner suite checks both lock filenames, an inaccessible lock and local reservations. The epoch watch covers reporting a lost epoch once, showing it in readiness and ignoring a released home.

Retire when upstream fences epoch begins on profile ownership and reports a lost epoch, and these regressions pass without the local implementation. Reverting changes no schema or stored data.

Contract tests: `tests/gateway/test_busy_burst_serial_reader.py`, `tests/persistence_sqlite/core/test_direct_probe_isolation.py`, `tests/persistence_sqlite/core/test_runtime_epoch_foreign_owner.py`, `tests/gateway/test_runtime_epoch_watch.py`, `tests/gateway/test_runtime_ownership.py`.
