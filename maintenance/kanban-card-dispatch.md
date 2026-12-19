# Kanban card dispatch hardening

Fork patch identity: `kanban-card-dispatch`.
Contract tests: `tests/hermes_cli/test_kanban_host_cap.py`, `tests/hermes_cli/test_kanban_load_guard.py`, `tests/hermes_cli/kanban_db/test_worktree_anchor.py`, `tests/hermes_cli/test_kanban_worktree_teardown.py`, `tests/hermes_cli/test_kanban_infrastructure_worker_loss.py`, `tests/hermes_cli/test_kanban_managed_worker_loss.py`, `tests/hermes_cli/test_kanban_pre_execution_loss.py`, `tests/gateway/test_kanban_notifier.py`, `tests/gateway/test_kanban_result_exit.py`, `tests/hermes_cli/test_kanban_worker_argv_safe_path.py`, `tests/hermes_cli/test_kanban_specify.py`, `tests/hermes_cli/test_kanban_pr_acceptance.py`, `tests/hermes_cli/test_kanban_pr_acceptance_refusals.py`, `tests/hermes_cli/test_kanban_pr_acceptance_superseded.py`, `tests/gateway/test_kanban_dispatcher_cadence.py`, `tests/gateway/test_session_kanban_review_skill.py`.

## Required behavior

- Cancelling unclaimed work records a reason without satisfying a dependency or
  claiming delivery. Reopening returns it to triage. Neither action may proceed while
  the submitter or its bound interpreter can still work on the ticket. Blocking closes
  the run, but does not prove either process stopped. A live PID with unreadable
  identity or an unmatched remote binding holds the ticket. Check the reported
  run on the original host. There is no manual override for missing exit evidence.
  The reaper clears the submitter PID only after the grace period. A bound
  interpreter still working then exits on the next watcher tick.
  See `tests/hermes_cli/test_kanban_cli.py`, `tests/hermes_cli/test_kanban_terminal_worker_reaper.py`
  and `tests/plugins/test_kanban_workflow_matrix.py`.
- The embedded dispatcher keeps its 60 s cadence when the gateway loop's default thread pool
  is saturated. Its reap, auto-decompose and tick hops run on a private single-thread executor,
  because turn housekeeping can park every default worker on the state.db writer mutex and a hop
  queued behind them waited minutes (reap gaps p90 387 s, max 1,167 s on 2026-12-04). Ticks run at
  a fixed rate, so a tick's own duration counts toward the interval (an overrunning tick is
  followed by the next at once). The boot delay sits inside the lock's
  `finally`, so cancellation before the first tick still releases the dispatcher lock. With psutil present,
  `_pid_alive` skips the macOS `ps` fork: `_pid_exists` already reports zombies dead.
- A PR-URL completion contract whose PR is CLOSED unmerged is accepted only when a trusted
  repository owner, member or collaborator explicitly comments at or after the close that it landed
  in, was superseded by, or was squashed into a merged same-repo PR (negated mentions skipped), and
  that replacement references the closed PR, changes all its files, is on the base branch and passes
  acceptance (never chained). A cross-reference alone, closing alone, or an unmerged or failing superseder stays rejected.
- `kanban edit --completion-contract` refuses any process under a worker (`HERMES_KANBAN_TASK`
  set), and `kanban promote` moves a `triage` card to ready, so no one hand-edits the database.
- Triage specification keeps plain `Done when:`, `Proof:` and `Workspace project:`
  lines and named approval/amendment blocks from the card body, including text
  beyond the prompt's length limit. A conflicting rewrite keeps the original
  body, and a concurrent edit leaves the task in triage for a fresh attempt.
- `kanban.max_in_progress` caps running cards on this host at 12 by default (Brian's call on
  2026-11-27), overridable in config. It is counted across every board and profile the dispatcher
  ticks, and a missing or invalid value means the default. At the cap, ready cards stay queued and
  are not charged. This replaces the memory-derived default (MemTotal / 512 MiB clamped to [2, 8],
  uncapped where memory was unreadable). The memory-pressure guard still holds spawns back on a
  Linux host short of memory.
- An opt-in host-load guard holds new spawns while the 5-minute load average exceeds
  `kanban.max_load_per_cpu` x logical CPUs (off by default, since holding spawns lowers effective
  concurrency; 1.5 is the suggested value), because a count cap can't see how heavy
  each worker is: on 2026-12-17 dispatch drove the 28-CPU Mac Studio from load ~8 to 55-80 under
  `max_in_progress: 20`. Running work continues. Each held ready card gets one `load_held` event per
  hold episode, and its next `claimed` event marks the resume. An unreadable load average holds
  nothing, and `0` leaves the guard off.
- A gateway-enforced Stop is reclaimed as infrastructure without charging the ticket's retry
  budget. Evidence is the system Stop exit code (79) or an exact-run `worker_lost` record from the
  owner's latched Stop. A matching terminal worker result takes precedence. An EOF or malformed
  frame can still be a real crash while a Stop is pending. Boot-recovered losses without explicit
  Stop evidence retain the existing `OWNER_RESTART_LIMIT`. A user's Stop and an unknown receipt
  alone do not qualify. A structured drain refusal extends the submitter's wait for the same
  attempt (it does not prove what happened to the attempt). On a silence timeout, as on an unknown
  receipt, the client first reads any exact bound worker result.
- A startup MCP discovery timeout is an infrastructure loss when the owner's record matches the
  run, claim and bound interpreter. A submitter that times out waiting for a silent owner only
  qualifies if the dispatcher can prove the owner never admitted that run. The run is recorded
  `crashed` with `infrastructure`, `consecutive_failures` is untouched, and the normal infrastructure
  cooldown spaces the next attempt. A worker that lost its owner link (`managed_worker_failed`) before the owner recorded
  `worker_bound` or `worker_result` for the run is uncharged infrastructure too (no card code ran),
  bounded by the storage-transient retry streak. After binding, an unknown receipt, lost channel, or
  timed-out persistence acknowledgement is not startup proof, and a bare `EOFError` is never proof. A matching bound interpreter's durable result can
  resolve an unknown receipt without inventing a successful run.
- A worker that exits reporting `gateway restarted or became unavailable` or `Kanban owner refused: storage_unavailable` uses the storage-transient cooldown and 5-consecutive-retry limit only when its run has no `owner_admitted`, `worker_bound`, `worker_result` or `worker_lost` event. The owner writes `owner_admitted` in the claim-check transaction before it submits, and the crash sweep releases the claim under the same board write lock, so a run without it never started. The text alone is never replay proof: an admitted turn the gateway lost prints the same words with `Do not resend the turn`, and it stays an ordinary charged crash, as does a plain `Kanban execution unknown; retained by owner`. Regression: `tests/hermes_cli/test_kanban_gateway_loss_infrastructure.py`.
- A `completed` or `review_requested` wake carries the run's full summary (the task result for
  legacy rows), up to 16,000 characters with a pointer to `hermes kanban show` for the rest, and
  its guidance precedes the handoff. The event payload keeps its 400-character first line, which
  keeps board events and the dashboard stream small, and the chat ping keeps its one-line preview.
  A failed run read falls back to the event's summary.
- Completion, archive and `kanban gc` remove a finished card's clean linked worktree when its work
  merged even though no remote branch holds the commits (squash or rebase merge, branch deleted).
  Proof is the latest `pr_acceptance` receipt for a merged PR naming the worktree's exact HEAD, or
  `git cherry` against the remote default branch showing no unmerged patch. Dirty trees, unmerged
  patches and a receipt for a different head keep the worktree.
- The worker client starts as `python -P -m hermes_cli.kanban_worker_client` with the task
  workspace as cwd, so a workspace that is a hermes-agent checkout never shadows the running
  release's modules. The flag is used instead of `PYTHONSAFEPATH` because the gateway the client
  may start does not inherit it. Adopted from NousResearch/hermes-agent#159413 (issue #126127).
- PR completion acceptance accepts a merged PR on the exact commit it landed as when its head is
  not green. Repositories with two-step CI run `qualification` only on the Mergify queue batch
  commit, so the ordinary PR head is intentionally red. GitHub must record the PR merged into its
  protected base, its `merge_commit_sha` must contain the reviewed head as an ancestor and sit on
  that base branch, every required context must be pinned to an app, and each must have concluded
  success on exactly that commit from that app. A green head is still accepted on its own evidence,
  and an open PR, an unpinned context or any missing, pending, failed, foreign-app or off-base
  landed evidence stays non-green. The receipt keeps the PR head and adds the landed commit and its
  checks. Brian asked for this on 2026-12-02 to land the CI rollout (Kanban card `t_307dc7a2`).
- When that landed commit is a nested merge inside a larger Mergify batch and has no check at all,
  acceptance uses the batch tip instead (Everguide #1418, landed `b38fe72c`, tip `2a94bf5f`). Exactly
  one merged `mergify/merge-queue/` draft PR opened by `mergify[bot]` in the same repository must
  hold the landed commit, merge as its recorded tip on the protected base, and list this PR number
  in its metadata. The tip must descend from the landed commit and sit on the base, and every
  app-pinned required context must have succeeded on exactly the tip, from the batch's own
  `pull_request` workflow run on its queue branch. Anything partial, ambiguous or failing, or a
  landed commit with failing or pending checks of its own, stays non-green. The receipt proof is
  `queue-batch` and names both commits (Kanban card `t_c5d24a5d`).
- PR completion acceptance judges only each app's newest same-name check run on a head, so a
  draft-era failed or cancelled run superseded on the same SHA no longer outvotes the newer pass.
  Runs from other apps, a newer failure and a newer unfinished run still block. A repository that
  requires no checks accepts a PR GitHub reads back as merged into its base at the same reviewed
  head, with a `merge_commit_sha` on that base branch. An open PR or missing merge evidence stays
  refused. A non-string `metadata.published_pr` is refused with a plain reason, not as an
  unavailable-evidence infrastructure error. Brian approved this on 2026-12-02 (issue #6328).
- A worktree card with no `workspace_path`, no project repo and no board `default_workdir` is
  refused before the insert, on every create path: `create_task` (CLI, `kanban_create`, dashboard,
  swarm) and decomposed children, whose whole fan-out aborts. The message is the one spawn gives,
  naming `--workspace worktree:<absolute-repo-path>`. Such cards used to be accepted and then fail
  both spawn attempts hours later (4 cards on 2026-12-04 and 2026-12-05, Kanban card `t_ab5b3be2`).
  Setting a board `default_workdir` is not the fix here, since one anchor would misroute cards for
  other repos. Scratch and dir creation are unchanged. Regression:
  `tests/hermes_cli/kanban_db/test_worktree_anchor.py`. Upstream report
  NousResearch/hermes-agent#159047 (its PR #159048 closed unmerged).
- `kanban.review_skill` (default `sdlc-review`) names the skill the review lane force-loads, at
  both the dispatcher's review lane and the gateway Kanban policy. A profile that opts out of
  bundled skills (`.no-bundled-skills`) has no `sdlc-review`, so every review run died at startup
  with `kanban_skills_unavailable`. Brian chose on 2026-12-05 to load his own `review` skill
  instead of turning bundled skills back on (Kanban card `t_d48c7e60`). Offered upstream; retire
  when upstream ships an equivalent key.
- With `kanban.launch_check.enabled`, a ready or review card launches only when 1 model on its
  chain has usage its level may spend (`hermes_cli/kanban_launch_check.py`). Levels sit on the
  numeric priority: P0 200, P1 150, P2 50, P3 0, P4 -50. P0 and P1 may spend the reserve, and their
  turns send the `interactive` request class so CLIProxyAPI's floor admits them. P2 to P4 launch
  only above the weekly reserve and the 5-hour share held back for chats. P4 launches only on
  usage about to expire or at night. Usage comes from the shared cooldown store (429 resets,
  overload pauses) and CLIProxyAPI's management auth-files. A card with no usable model parks
  `scheduled` until the earliest reset with reason `launch_check`. It wakes when the 5-minute
  recheck sees its pool back, when its priority is raised, or at the reset. A card waiting on
  another lends it its higher priority in dispatch order and in the check. A walled pin waits for a
  reset within 15 minutes, else it is released for the mapping chain. A pin needs a 1-line reason and
  clears at completion. Brian asked for this on 2026-12-08 after 15,158 of 20,333 launches in 7
  days ended rate-limited (Kanban card `t_eec61a5e`). Regression:
  `tests/hermes_cli/kanban_db/test_launch_check.py`.
- Reject literal template contracts on creation. An explicit CLI correction of a
  non-terminal card records both values, and a concurrent completion must recheck
  the contract before writing `done`. Upstream [placeholder fix](https://github.com/NousResearch/hermes-agent/pull/143909)
  and [edit request](https://github.com/NousResearch/hermes-agent/issues/121391) are
  separate efforts. Keep the fork behavior until both are covered upstream.
  Regression: `tests/hermes_cli/test_kanban_completion_contract_fix.py`.
- The worker lifecycle guidance starts a worker from the `build_worker_context()` text already in
  its first message (after any preloaded skills) and calls `kanban_show()` first only when that text is absent, later only to
  recheck state that changed since spawn. In 1 day of default-board runs (2026-12-12 to 12-13 PT),
  3,180 of 3,842 workers spent their first call re-reading the same context (median 23k chars,
  about 6.4 worker-hours of latency). The guidance names the header the renderer emits, so the two
  must change together. Regression: `tests/agent/test_system_prompt.py`.

## Scope and retirement

The source delta extends the existing `kanban.*` dispatch settings and dispatcher accounting. It
adds 2 configuration keys (`kanban.review_skill`, `kanban.launch_check`) and no schema or services. Retire a bullet when upstream ships the same
behavior. Rollback is a source revert.
