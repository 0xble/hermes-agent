# Hermes acceptance tests

## Explicit toolsets

Use a disposable profile and a test interpreter built with the development,
test, MCP and ACP dependencies. Set `HERMES_PYTHON` to its Python executable.
Use [the test runner](tests/AGENTS.md) for the policy checks.

```sh
scripts/run_tests.sh tests/gateway/test_session_policy_explicit_pick.py \
  tests/tools/test_delegate_toolset_scope.py
```

For the runtime check, call `gateway.session_policy.build_policy` from this
checkout with a synthetic CLI profile. Give the profile an enabled MCP server
and register 2 plugin toolsets. Use no credentials or live connections.

1. Request `skills` and `delegation`. Check the returned toolsets are exactly
   those 2. Pass them as the parent's enabled toolsets to
   `tools.delegate_tool_toolsets._resolve_child_toolsets` for a leaf.
   After applying the disabled list, only `skills` should remain.
2. Omit the selection, then explicitly request `all`. Both sessions should
   retain the server and both plugins.
3. Select the MCP server by name with `skills`. Only that extension should
   remain. Check the `mcp-` alias too.

The signed release has a separate check for model responses and handoff.
Stop before sending the first prompt if the actual tool list is wider than
the requested selection.
