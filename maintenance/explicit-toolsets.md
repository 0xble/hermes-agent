# Explicit toolsets

Fork patch identity: `explicit-toolsets`

Contract tests: `tests/gateway/test_session_policy_explicit_pick.py`,
  `tests/tools/test_delegate_toolset_scope.py`

The Io runtime branch carries the 5 upstream commits from `410176be97e`
through `698a04b8948`. They restrict an explicit toolset selection in
`gateway/session_policy.py`. The default profile can include plugins and MCP
servers that the operator left out of a restricted session.

Use [the acceptance check](../TEST.md#explicit-toolsets) before changing
session policy or refreshing the runtime. Keep the normal profile, an explicit
extension and a composite selection working. A restricted child must inherit
only what its parent can use.

Retire this backport when the pinned runtime includes the upstream series and
passes the same checks. To recover the prior behavior, restore the previous
signed runtime and suspend restricted sessions until the check passes.
