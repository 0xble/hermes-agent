# Subagent Worktree Add Cleanup

Patch identity: `subagent-worktree-add-cleanup`.

`delegation.worktree_isolation` creates each child's tree with `git worktree add`. Upstream bounds that call at 30 seconds and returns without cleanup when it fails. `worktree add` is not transactional, so a timed-out checkout leaves a partial tree with no index, Git's own `initializing` lock and the new `hermes-subagent/*` branch. No sweep reclaims a locked tree, and the repo was recorded for the sweep only after a successful add. On the Mac Studio this produced about 100 stranded checkouts a day, roughly 170 MB each, mostly nested under card worktrees.

The fork gives the add the same 120-second budget as `hermes -w`, runs it through `worktree_ops._git(tree_timeout=True)` so the whole checkout process group is killed and reaped before cleanup, reserves the path first, and on any failure calls the shared `_cleanup_failed_worktree_add`. That unlocks only after the holder probe proves no live Git owns the `initializing` lock, removes the tree and admin entry, and deletes the branch only when it did not exist before. The repo is recorded before the add, so the sweep still visits it if cleanup cannot run.

Upstream proposal NousResearch/hermes-agent#98754 raises the budget only. Retire when the selected released upstream both bounds the add sensibly and cleans up a failed add, and the guard tests pass without this patch.

Contract tests: `tests/tools/test_subagent_worktree.py::SubagentWorktreeTests::test_create_timeout_removes_stranded_initializing_checkout`, `tests/tools/test_subagent_worktree.py::SubagentWorktreeTests::test_create_failure_keeps_preexisting_branch`.
