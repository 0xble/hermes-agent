# GIL switch interval

Fork patch identity: `gil-switch-interval`.

## Required behavior

- Gateway start lowers `sys.setswitchinterval` to `runtime.gil_switch_interval_us` (default 500 µs,
  CPython default 5000 µs) through `hermes_cli.resource_limits.apply_gil_switch_interval`. It never
  raises the interval, and `0`/`false`/`null` disables it.
- Why: state.db writers hold the in-process writer mutex while waiting for the GIL behind
  CPU-bound threads. On 2026-12-02 7:11-7:30 PM PT (host load 18-22) callbacks held the mutex 0.16 s
  wall for 0.008 s CPU, and about 25 queued writers averaged a 4.35 s acquire, all of it mutex wait
  (admission, prebegin and BEGIN IMMEDIATE were 0.000 s). A standalone reproduction (8 writers, 3
  CPU-bound threads) cut average hold from 339 ms to 37 ms at 0.5 ms.

## Retire / rollback

Retire when the writer mutex is no longer held across GIL-contended work, or upstream ships an
equivalent. Roll back by reverting the commit carrying `Fork-Patch: gil-switch-interval`, or set
`runtime.gil_switch_interval_us: 0`.

Contract tests: `tests/hermes_cli/test_resource_limits.py`.
