# Kernel cell session identity

- **Patch identity:** `kernel-cell-session-identity`.
- **Behavior:** Every execute_code cell request, local and remote, carries the calling
  turn's `HERMES_SESSION_ID`, `HERMES_SESSION_KEY` and `HERMES_SESSION_PROFILE`, plus a
  Kanban worker's `HERMES_KANBAN_WORKSPACE` and `HERMES_KANBAN_WORKSPACES_ROOT`
  (`tools.code_execution_env.session_identity_env`). The kernel sets them in its
  `os.environ` before the cell runs, and `None` unsets a name. Processes a cell spawns,
  such as `subprocess.run(["trail", "whoami"])`, attribute to the session that ran the
  cell. Identity is bound per cell, never at spawn, because the kernel is owned by
  session key and outlives the session id that compaction rotates. A bound session
  ContextVar wins, so a delegated child carries its own id. With none bound, the
  `session_id` passed to the tool call names the caller. Once the gateway session
  context is engaged, an unbound name is unset rather than read from the last-writer
  `os.environ` mirror, the same rule `terminal()` children follow. With no session id,
  every name is unset, so attribution fails closed. The spawn-time child-env scrub is
  unchanged.
- **Source surfaces:** `tools/code_execution_env.py`, `tools/code_kernel.py`,
  `tools/code_kernel_remote.py` and `tests/tools/test_code_kernel_session_identity.py`.
- **Upstream status:** Upstream `main` still drops every non-allowlisted `HERMES_*`
  name from the execute_code child and sends no per-cell identity. The open upstream
  PR #52000 forwards session ids to nested RPC tool calls, a different path.
- **Focused regression:** `python -m pytest tests/tools/test_code_kernel_session_identity.py
  tests/tools/test_code_kernel.py -q`. The rotation, delegated-child, key, explicit-id and
  remote-overlay tests fail without the patch, and the mirror-leak test guards the engaged-gateway rule.
- **Contract tests:** `tests/tools/test_code_kernel_session_identity.py`.
- **Retire when:** upstream binds calling-session identity into execute_code children.
