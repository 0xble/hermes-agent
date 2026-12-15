# Subagent Worktree Add Cleanup

Patch identity: `subagent-worktree-add-cleanup`.

With `delegation.worktree_isolation`, a timeout during checkout can leave an incomplete tree with Git's `initializing` lock. An ordinary checkout failure can remove the directory and its Git metadata while leaving a new `hermes-subagent/*` branch that blocks a same-name retry.

Subagents record the repository for the sweep before calling the same `worktree_ops._worktree_add` helper as `hermes -w`. It reserves the path, creates the branch separately and gives checkout 120 seconds. Cleanup can then identify a branch it created even if Git removed the checkout metadata. A pre-existing branch or directory stays untouched.

Immediate cleanup releases an `initializing` lock only after proving that no Git process still holds the checkout. A [later sweep](worktree-gc-git-isolation.md) also requires the lock and tree to meet the age cutoff. Windows lacks the POSIX holder probe, so it preserves the locked checkout and branch until the owner verifies that Git has exited and removes them.

Upstream proposal NousResearch/hermes-agent#98754 raises the budget only. Retire when the selected released upstream both bounds the add sensibly and cleans up a failed add, and the guard tests pass without this patch.

Contract tests: `tests/tools/test_subagent_worktree.py::SubagentWorktreeTests::test_create_retries_same_name_after_checkout_failure`, `tests/tools/test_subagent_worktree.py::SubagentWorktreeTests::test_create_timeout_removes_stranded_initializing_checkout`, `tests/tools/test_subagent_worktree.py::SubagentWorktreeTests::test_create_failure_keeps_preexisting_branch`.
