# Kernel cell session identity

- **Patch identity:** `kernel-cell-session-identity`.
- **Behavior:** Every execute_code cell request carries the calling turn's
  `HERMES_SESSION_ID`, `HERMES_SESSION_KEY` and `HERMES_SESSION_PROFILE`, read from the
  session ContextVars (`tools.code_execution_env.session_identity_env`). The kernel sets
  them in its `os.environ` before the cell runs, and `None` unsets a name. Processes a
  cell spawns, such as `subprocess.run(["trail", "whoami"])`, attribute to the session
  that ran the cell. Identity is bound per cell, never at spawn, because the kernel is
  owned by session key and outlives the session id that compaction rotates. Once the
  gateway session context is engaged, an unbound name is unset rather than read from the
  last-writer `os.environ` mirror, the same rule `terminal()` children follow. A
  delegated child's context binds its own id. `HERMES_KANBAN_WORKSPACE` and
  `HERMES_KANBAN_WORKSPACES_ROOT` pass the child-env scrub so attribution tools can name
  a worker's card; `HERMES_KANBAN_TASK` and the secret scrub are unchanged.
- **Source surfaces:** `tools/code_execution_env.py`, `tools/code_kernel.py` and
  `tests/tools/test_code_kernel_session_identity.py`. The remote kernel path
  (`tools/code_kernel_remote.py`) does not ship the overlay.
- **Upstream status:** Upstream `main` still drops every non-allowlisted `HERMES_*`
  name from the execute_code child and sends no per-cell identity. The open upstream
  PR #52000 forwards session ids to nested RPC tool calls, a different path.
- **Focused regression:** `python -m pytest tests/tools/test_code_kernel_session_identity.py
  tests/tools/test_code_kernel.py -q`. The rotation, delegated-child and scrub tests fail
  without the patch, and the mirror-leak test guards the engaged-gateway rule.
- **Contract tests:** `tests/tools/test_code_kernel_session_identity.py`.
- **Retire when:** upstream binds calling-session identity into execute_code children.
