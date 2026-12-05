# Quota routing

Fork patch identity: `quota-routing`. This fork-only patch picks a background session's model family once at the start of its logical execution, admits Grok only through `decide_grok_admission` in the final 48 hours of its weekly window, and fences every automatic recovery path to the admitted family, concrete model and included billing lane. No upstream equivalent exists: upstream has no quota-aware family pick, durable admission record or billing-lane fence.

The design and its edge cases are recorded in the parent plan for card t_a0e4d846 (revision 6). The rules that must survive an upstream sync:

1. Grok is never a default. Any unknown refuses it and installs the surface's non-Grok default before a fallback runs. Unknowns include a stale reading, a missing session id, an absent fence and a down store.
2. The family/lane table in `quota_routing.routes` is the only source for admission and recovery. Never compare model strings.
3. The admission is keyed by the logical execution, not by the claim or session id. A foreign owner is refused, and a compression continuation reuses its owner's row.
4. An explicit pin always wins, and `/model` clears the fence.
5. The execution id rides only on opted-in proxy routes, next to `X-Hermes-Request-Class`. `prompt_cache_key` and the body are never touched.
6. The `quota_admissions` rows live in the profile's `state.db` and go through the storage interface handle the surface already holds: `state_meta.transaction` for the create-if-absent and end writes, `state_meta.read` for the foreign-owner probe, and `lineage.lineage` for compression continuations. A Kanban claim reads the owner's `authority.persistence`, cron reads the run's owner store and a delegated child reads its parent's `_session_db`.

Conflict-review on sync: `agent/quota_routing.py`, `agent/quota_admission.py`, `agent/agent_init_fallback.py`, `agent/route_binding.py`, `agent/agent_runtime_helpers.py::switch_model`, `agent/proxy_request_class.py`, `gateway/session_kanban.py` (`kanban_launch_policy` route override, `_admit_kanban`), `tools/delegate_tool_quota.py` and `cron/scheduler.py` (`_admit_cron_route`, `_resolve_job_runtime`).

Retire when the legacy burn job and its static chain pins are gone and upstream offers an equivalent family-preserving fallback policy. To disable without reverting, set `quota_routing.enabled: false`, which is the default.

## Verification

Contract tests: `tests/agent/test_quota_routing_e2e.py`, `tests/agent/test_quota_admission.py`, `tests/agent/test_proxy_request_class.py`.

Run `scripts/run_tests.sh tests/agent/test_quota_routing_e2e.py tests/agent/test_quota_admission.py tests/agent/test_proxy_request_class.py tests/ci/test_docs_drift.py`. Qualify the exact PR head with the repository gate.
