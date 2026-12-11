# Retired adaptive background admission

Fork patch identity: `adaptive-background-admission`.

Retired on 2026-12-10 by Brian's decision to have no per-model admission limit. Background
provider attempts no longer take a host-wide permit, congestion no longer cuts a quota domain,
and `state/background_admission.json` is no longer read or written (the file is inert and can be
deleted). Every turn calls its model at once and handles overload with the
[shared retry budget](shared-retry-budget.md), retry and failover, as upstream does. The Kanban
requeue at a real rate limit or quota wall is not admission and stays. Gateway turn starts are
still gated by [Background turn admission](background-turn-admission.md).

Contract tests: none. Retired; the record is kept for published trailers. `tests/agent/test_no_background_admission.py` pins that no turn waits.
