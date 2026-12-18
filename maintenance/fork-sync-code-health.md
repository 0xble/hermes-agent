# Fork-sync code-health refactors

Fork patch identity: `fork-sync-code-health`.

## Contract

The frozen upstream sync must satisfy the unmodified main-side code-health
ratchet without changing runtime behavior, suppressing findings, or deleting tests.

Existing helpers moved into topical siblings retain original import/patch bindings:
`agent/turn_recovery_entitlement.py`, `cron/scheduler_delivery_results.py`,
`gateway/run_adapters_scope.py`, `gateway/run_notifications_process.py`,
`gateway/run_startup_secrets.py`, `gateway/run_turn_pending.py`,
`gateway/run_turn_runner_receipts.py`, `hermes_cli/update_cmd_fleet_receipts.py`,
and `hermes_state_sessions_workspace.py`. Phase extractions preserve ordering,
exception boundaries, and facade dependencies. Existing mixin methods remain
inherited attributes of their original classes.

The synchronous foreign-node predicate in `gateway/control_socket.py` runs through
`asyncio.to_thread`, preserving its short-circuit evaluation and error propagation.
Duplicate terminal lifecycle imports are consolidated without changing bindings.

The F811 in `test_profiles.py` was a local `import socket` shadowing its module
import, not a duplicate test definition. The pinned source and both merge parents
contain exactly one symlink-provider test; it remains collected and executed.
Profile skill-cache and finite-CLI metrics tests move unchanged into topical files.
The former in-process one-shot cleanup probe retired with upstream commit
`936f3465f8283645315c24c04016a50af61b2a2c`, which removed that runtime.
Gateway-backed one-shot dispatch and session finalization own the current lifecycle.

Contract tests: `tests/hermes_cli/test_profiles.py::TestCreateProfile::test_clone_config_never_follows_symlinks_out_of_the_provider_dir`
  `tests/hermes_cli/test_profiles_skill_counts.py::test_count_skills_publishes_timestamp_after_the_walk`
  `tests/hermes_cli/test_relay_shared_metrics_runtime_cli.py::test_finite_cli_runs_report_their_own_entrypoint`
  `tests/gateway/test_runner_startup_failures.py`
  `tests/gateway/test_pending_steer_drain.py`
  `tests/gateway/test_background_process_notifications.py`
  `tests/tools/test_browser_vault.py`
  `tests/cron/test_cron_live_bot_delivery.py`

## Semantic re-resolution follow-through

The release-sync re-resolution also splits adapter Markdown split guards, busy restart
redelivery, interrupt-time plugin dispatch, queued copy delivery, shutdown-note target
reservation, ephemeral reply coercion, progress-lane admission, turn notice callbacks,
stream tick updates, browser result projection, environment process readers, and sandbox
image defaults into topical siblings. Moved methods keep their original qualified
identities and remain inherited by the original classes; late-bound facade imports
preserve existing monkeypatch seams. The split adds no cap configuration or waivers.

Standalone and environment delivery boundaries log tracebacks at the catch site.
Profile config reads use coherent runtime-scope bindings, including the single-profile
launch lane's deliberate unbound home/terminal state. Duplicate Telegram rich-message
tests retain the newer superset (including inline-fence and ordered-start assertions),
not the stale second definitions that shadowed it.

## v1.0.0 sync ratchet findings

The v1.0.0 merge raised the hosted ratchet on lines the fork did not author. Each class has one disposition.

- **PLC0415 in `tools/`.** Upstream v1.0.0 keeps these imports inside functions, and most flagged lines
  are byte-identical to the tag. The rule is fork-only, so hoisting would diverge from upstream across the
  whole tree for no behavior gain, and a hoist can create import cycles the tag avoids. Each line carries
  `# health: allow PLC0415 -- <why>` naming the upstream (or pre-sync fork) module that keeps it lazy.
  Hoisting belongs to a later `tools/` import rework that sweeps the cycles first.
- **BLE001.** The 5 catch-alls sit at isolation boundaries (store-error logging, migration step results,
  MCP runtime teardown) and each allow comment names what the broad catch protects.
- **CC and FILE_LINES.** Fork code was extracted without behavior change into sibling modules
  (`agent/error_classifier_rules.py`, `gateway/session_authority_drain.py`,
  `gateway/run_busy_slash_confirm.py`, `hermes_cli/goals_gate.py`, `pm/uv_cache_merge.py`,
  `persistence/sqlite/_holder_files.py`, `tools/terminal_tool_cwd.py`). Origin modules re-import moved
  names so existing patch seams hold, except the pm seed helpers and the state-db guard knobs, whose tests
  now patch the owning module.
- **Desktop TypeScript CC (3 functions).** The code is upstream's, unmodified. Each is annotated
  `# health: allow CC` and retires with the next upstream decomposition of that file.

## Release integration boundaries

Keep goal notice retries and hidden-card handling in `gateway/run_goal_notices.py`.
The runner inherits those methods. The session query filters use the same
`escape_like` function as their callers. The background dispatch summary, prior
turn speech reset, pinned provider fallback, post-delivery cleanup and empty-session
reap each preserve the caller's ordering and failure behavior. The desktop palette
keeps the same modifier key state across renders. Its send test asserts the actual
success value even when the underlying result type also permits a dropped message.

A provider callback or Telegram request can raise with a credential or private
payload in its text. The narrow catch boundaries in the credential pool, provider
status and Telegram handlers deliberately avoid raw tracebacks. Pool diagnostics
identify the error type. A failed retirement notice cannot admit a private message.
Goal migration failures retain their traceback.

Contract tests: `tests/tools/test_async_delegation_child_recovery.py`,
  `tests/gateway/test_goal_status_notice.py`,
  `tests/gateway/test_attended_busy_activity.py`,
  `tests/gateway/test_pre_agent_fallback_notice.py`,
  `tests/gateway/test_execute_claimed_cancel_stamp.py`,
  `tests/persistence_sqlite/housekeeping/test_auto_prune_and_vacuum.py` and
  `tests/contracts/conversation/test_sessions_contract.py`.

## Retirement and rollback

Retire when a later frozen upstream baseline includes equivalent decomposition.
Rollback the commits carrying this identity together; reverting only a sibling
would break imports. No ratchet configuration or exemptions belong to this unit.
