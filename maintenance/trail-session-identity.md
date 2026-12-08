# Trail session identity

- **Patch identity:** `trail-session-identity`.
- **Behavior:** New Kanban worker runs store the admitted worker's `session_id` in
  `task_runs.worker_session_id` before owner submission. Cron binds the persisted
  job id beside the cron session marker, including sanitized `no_agent` script
  subprocesses, so consumers such as `trail` resolve `cron_job` without inferring
  it from timing. New cards created through the MCP tool or CLI record a
  persisted creating session id; worker-created cards continue to inherit the
  parent card's durable origin, and synthetic or unpersisted ids remain absent.
  Existing rows are not backfilled with guessed attribution.
- **Source surfaces:** `gateway/session_kanban.py`, `hermes_cli/kanban_db.py`,
  `hermes_cli/kanban_db_connect.py`, `hermes_cli/kanban.py`,
  `tools/kanban_tools.py`, `cron/scheduler.py`, `cron/scheduler_script.py`,
  `gateway/session_context.py` and `tools/environments/base_session_env.py`.
- **Upstream status:** Upstream `main` has no equivalent Kanban run or card-origin
  persistence. Upstream issue #162516 and open PR #106008 propose cron job
  identity through the same session-context mechanism; this patch deliberately
  carries only the job id needed for attribution, not origin authorization or
  execution metadata.
- **Focused regression:** `scripts/run_tests.sh
  tests/gateway/test_session_kanban_worker_session.py
  tests/gateway/test_session_kanban_run_off_loop.py
  tests/hermes_cli/test_kanban_cli_creator_session.py
  tests/cron/test_cron_script.py
  tests/cron/test_scheduler_cron_session_isolation.py
  tests/cron/test_script_context_propagation.py`.
- **Contract tests:** `tests/gateway/test_session_kanban_worker_session.py`,
  `tests/hermes_cli/test_kanban_cli_creator_session.py`,
  `tests/cron/test_scheduler_cron_session_isolation.py` and
  `tests/cron/test_script_context_propagation.py`. They cover migration,
  exact-run write fencing, the real owner-admission boundary, CLI and tool
  creation, stale-origin rejection, isolated cron bindings, and sanitized script
  subprocesses.
- **Retire when:** Upstream persists worker/card provenance and exports cron job
  identity with equivalent isolation and stale-id behavior.
- **Rollback:** Revert commits carrying `Fork-Patch: trail-session-identity`.
