# Quota routing

Fork patch identity: `quota-routing`. This fork-only patch paces background sessions: it picks the provider a session starts on once, at the start of its logical execution, from the first `pace_band` entries of its mapping's chain, using `pace_pick` in `agent/quota_pacing.py`. It stores the pick in a durable admission record and fences every automatic recovery path to included billing lanes. No upstream equivalent exists: upstream has no quota-aware provider pick, durable admission record or billing-lane fence.

The design and its edge cases are recorded in the parent plan for card t_a0e4d846 (revision 7). The rules that must survive an upstream sync:

1. `pace_pick` is the only chooser. Protected roles (main, critical, attended) and explicit pins never reach it. A failed, missing or stale reading, and a pool with no usable cost estimate, never move a session off its first entry.
2. The pool/lane table in `quota_routing.routes` is the only source for admission and recovery. Never compare model strings.
3. The admission is keyed by the logical execution, not by the claim or session id. `record()` returns the stored row's route and execution id, and `admit()` uses it, so racing starts agree. A foreign owner is refused, and a compression continuation reuses its owner's row.
4. Resolving a mapping runs the registered mapping lints (`hermes_cli/kanban_mapping.py::register_lint`). A failing mapping blocks the session and never starts on any entry.
5. An explicit pin always wins, and only the user's `/model` (`switch_model(..., user_override=True)`) clears the fence. Automatic switches keep it.
6. The execution id rides only on opted-in proxy routes (primary and auxiliary requests), next to `X-Hermes-Request-Class`, and both headers are dropped on a redirect. `prompt_cache_key` and the body are never touched.
7. A worker process has no admission table: `admit()` sends `quota.admit` (and `child.reserve` for a child) to the gateway owner. A lookup stamps `last_used_at`, and rows unreferenced for 24 hours are abandoned.

Conflict-review on sync: `agent/quota_routing.py`, `agent/quota_pacing.py`, `agent/agent_init_fallback.py`, `agent/route_binding.py`, `agent/agent_runtime_helpers.py::switch_model`, `agent/proxy_request_class.py`, `hermes_cli/kanban_mapping.py`, `gateway/session_kanban.py` (`_admit_kanban`, `_admit_goal_loop`), `tools/delegate_tool_quota.py` and `cron/scheduler.py` (`_admit_cron_route`, `_resolve_job_runtime`).

Retire when upstream offers equivalent per-provider pacing with a family-preserving fallback policy. To disable without reverting, set `quota_routing.enabled: false`, which is the default.

## Verification

Contract tests: `tests/agent/test_quota_routing_e2e.py`, `tests/agent/test_proxy_request_class.py`.

Run `scripts/run_tests.sh tests/agent/test_quota_routing_e2e.py tests/agent/test_proxy_request_class.py tests/ci/test_docs_drift.py`. Qualify the exact PR head with the repository gate.
