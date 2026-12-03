# Automation Wake Envelope Lookup

Load this unit when changing `committed_route_envelope`, `wake_route_envelope`, `snapshot_automation`, or the automation `prepare` step in `gateway/session_automation.py`.

## Required behavior

- `committed_route_envelope` reads the route's newest matching admission with `hermes_state_runtime.latest_session_admission`, newest first and stopping at the first match. It never loads the session's whole admission history.
- Its selection is unchanged: a row matches when its payload has a `native_text_v1` envelope, is not an automation envelope under `human_only`, and names `user_id` when one is given. The newest matching envelope decides: without `provenance` the result is `None`, with no fallback to an older row.
- `admit_automation`'s `prepare` reads the wake envelope (`wake_route_envelope`, including reset predecessors) in a worker thread and passes it to `snapshot_automation`, which reads it itself only for a direct caller.

## Provenance

- Patch identity: `automation-envelope-latest-admission`.
- Incident: on 2026-12-02, after reliability train K went live, a 30 s py-spy record of the gateway showed `list_session_admissions` as the top loop item, about 26% of loop time, almost all from `committed_route_envelope` under `snapshot_automation` on every automation wake.
- Regression: `scripts/run_tests.sh tests/gateway/test_automation_envelope_latest_admission.py`.

## Retirement

Retire when released upstream looks up a route's wake envelope without the full admission history and off the event loop.

## Rollback

Revert the commit carrying `Fork-Patch: automation-envelope-latest-admission`.

Contract tests: `tests/gateway/test_automation_envelope_latest_admission.py`.
