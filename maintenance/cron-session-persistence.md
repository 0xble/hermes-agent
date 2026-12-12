# Cron Session Persistence

Patch identity: `cron-session-persistence`.

## Required Behavior

Agent cron jobs acquire their own profile's session-store handle before running wake-gate scripts or monitors. Acquisition makes at most 3 attempts, each using the existing session-db timeout, with 50 ms between attempts. The existing nonpositive debugging override retains its unbounded single acquisition. Exhaustion records `session store unavailable; run not started` through the ordinary failure output, incident and delivery path. An abandoned acquisition still releases any late result.

The finite one-shot dispatch is already claimed before `run_job`. Its failed pre-start attempt refunds that claim during the owner-fenced outcome write and sets its retry instant 60 seconds ahead, so an outage beyond the original grace window cannot retire it. Recurring jobs retain their natural next tick without spending repeat budget. Wake-gate scripts and monitors do not run during the outage. All early returns release an acquired handle. Script-only `no_agent` jobs retain their existing execution and repeat behavior.

A canonical fire runs inside the session `gateway.session_cron` creates before its wake gate decides. When it ends before any agent turn, `run_job` ends that owned session with `cron_no_agent` (`cron/scheduler_unused_session.py`) before releasing the store. Cases: a false wake gate, a failed or blocked script, or a blocked setup. Otherwise the empty row stayed open until the idle or startup orphan reaper closed it, and each boot restored it until then. On 2026-11-28 that was about 86% of cron sessions. Legacy fires own no row yet and only release.

Each fire's local routing entry (origin user `cron-owner`) is never reopened by a person, so the stale-route prune at load drops it once its row has ended (`gateway/session_persistence.py::_is_cron_run_route`). Other local routes keep the receipt protection from #140642. Kept, those routes grew the routing index to 84,493 entries by 2026-12-03, and every full save serialized all of them and a 152 MB `sessions.json` under the store lock. Metadata-only route edits (`set_session_metadata`, the turn's terminal cwd) persist through the single-entry upsert after the lock is released, not a full rewrite. The gateway's hourly housekeeping also drops ended cron routes (`gateway/run_watchers.py::_session_housekeeping` -> `SessionStore.prune_ended_cron_routes`), so a gateway that stays up between restarts does not regrow the index. It is a sweep, not a run-end hook, because a run whose worker outlived `run_job` ends its row later from the worker's callback. Proof: `tests/gateway/test_session_store_stale_prune.py::TestCronRunRoutes`, `TestMetadataOnlySaves` and `tests/gateway/test_cron_route_prune.py`.

Post-run finalization is best-effort and cannot change a run's outcome. A SessionDB call that outlives the cleanup timeout disables the bounded proxy, and every later finalization step, including the title fallbacks, absorbs that failure. `run_job` still returns the run's own success or failure, and agent teardown still runs.

## Source and Adoption

Fork base: `9371a3ebcdffd3c4bcf44be49dbc7e3989feee44`. Upstream main inspected on 2026-10-13: `e06df9c2eae6901f4c88f464e0ae6e753c0428b8`. Its `cron/scheduler.py::_open_cron_session_db` still returns `None` and permits sessionless agents. No upstream contribution is part of this delivery. The scheduler owns this boundary because plugins cannot prevent pre-run acknowledgement or atomically preserve job counters.

Source surfaces: `cron/scheduler.py`, `cron/scheduler_session_store.py`, `cron/jobs.py`, `cron/job_run_retry.py`. Proof: `tests/cron/test_session_store_required.py`, `tests/cron/test_sessiondb_init_hang.py` and `tests/cron/test_finalize_title_timeout.py`, plus the cron suite. Preserve profile context propagation, late-result cleanup, failure routing, repeat refunds and script-only behavior together when adopting upstream changes.

Retire this divergence when an upstream release satisfies those contracts. Reverting it restores sessionless execution, including its persistence and caller-identity failure. This unit does not introduce shared gateway identity fallback or model-supplied session identity, and publication does not imply runtime adoption.

Contract tests: `tests/gateway/test_session_store_stale_prune.py`, `tests/gateway/test_cron_route_prune.py`, `tests/cron/test_session_store_required.py`, `tests/cron/test_sessiondb_init_hang.py`, `tests/cron/test_finalize_title_timeout.py`.
