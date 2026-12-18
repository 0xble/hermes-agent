"""Scheduler and dispatcher defaults shared by the CLI config data (sandbox images: config_defaults_sandbox)."""

DEFAULT_CRON_MAX_PARALLEL_JOBS = 4

# ``kanban.max_in_progress``: running cards on one host, chosen by the operator (2026-11-27).
DEFAULT_KANBAN_MAX_IN_PROGRESS = 12

# Kanban multi-agent coordination. The dispatcher ticks every N seconds, reclaims stale claims,
# promotes dependency-satisfied todos to ready, and fires `hermes -p <assignee> chat -q ...` per
# claimable task. Run ONE dispatcher per profile; two on the same kanban.db race for claims.
KANBAN_DEFAULTS = {
    # Auto-subscribe kanban_create's gateway/TUI session to completion + block events (disable
    # for explicit kanban_notify-subscribe); mode "wake" wakes it without posting a status line.
    "auto_subscribe_on_create": True,
    "auto_subscribe_delivery_mode": "notify+wake",
    # Poll and deliver Kanban subscriptions from this gateway. Disable on profiles that do
    # not own notification subscriptions to avoid an idle five-second board probe.
    "notify_in_gateway": True,
    # Run the dispatcher inside the gateway process (~300µs per idle tick). False only if you
    # run it as a separate unit or don't want the gateway spawning workers.
    "dispatch_in_gateway": True,
    # Opt in only after verifying the proxy's background pacing and defer handling.
    "background_request_class": False,
    # Auto-claim tasks in the review column and spawn the assigned profile with review_skill.
    # Disable where every review is done manually from the dashboard.
    "review_dispatch": True,
    # Skill every review-lane worker force-loads; name your own skill to replace the bundled one.
    "review_skill": "sdlc-review",
    # Seconds between dispatcher ticks. Lower = snappier pickup; higher = less SQL pressure.
    "dispatch_interval_seconds": 60,
    # Auto-block after this many consecutive non-success attempts (spawn_failed, timed_out,
    # crashed) for the same task/profile. Reassignment resets the streak.
    "failure_limit": 2,
    # Worker stdout/stderr log rotation at spawn time (2 MiB + one backup). Raise to keep more
    # early failure evidence from long-running workers.
    "worker_log_rotate_bytes": 2 * 1024 * 1024,
    "worker_log_backup_count": 1,
    # Profile for the root/orchestration task after Triage decomposition; "" = default profile.
    # Does not control the decomposer LLM path (see auxiliary.kanban_decomposer).
    "orchestrator_profile": "",
    # Assignee when the orchestrator can't match one to an installed profile; "" = default
    # profile. A task never ends up with assignee=None.
    "default_assignee": "",
    # Global concurrency cap (#33488): the HOST never has more than N tasks in 'running' at once —
    # counted across every active board and profile and across both the ready and review dispatch
    # lanes (workers share one machine, so the cap bounds the machine, not each board; OOF-30). At the
    # cap, ready cards stay queued and are not charged. A missing or invalid value means this
    # default (12); the memory-pressure guard still holds spawns back on a Linux host that runs
    # short of memory.
    "max_in_progress": DEFAULT_KANBAN_MAX_IN_PROGRESS,
    # Host-load guard, opt-in: a positive value holds new spawns while the 5-minute load average
    # exceeds that multiple of logical CPUs (1.5 on 28 CPUs = 42). Running work continues; held
    # ready cards get one load_held event per episode. 0 (default) is off, because holding spawns
    # lowers effective concurrency; an unreadable load average holds nothing.
    "max_load_per_cpu": 0,
    # Per-profile cap: positive int = no single profile runs more than N workers even if the
    # global caps allow; blocked tasks defer to the next tick. None = no per-profile cap. Useful
    # when fan-out would saturate one profile's model/API quota/browser pool.
    # Unset (None) means "no per-profile cap" — backward-compatible with existing installs. Useful for
    # fan-out workflows that would otherwise saturate one profile's local model / API quota / browser
    # pool while leaving other profiles idle. See #21582.
    "max_in_progress_per_profile": None,
    # Launch check (hermes_cli/kanban_launch_check.py): before a claim, a card launches only
    # when 1 model on its chain has usage its priority may spend, else it parks until the
    # earliest reset. Off by default; the other keys default in kanban_launch_check.DEFAULTS.
    "launch_check": {"enabled": False},
    # Per-home claim allowlist for boards shared across Hermes homes (#110995): profile names
    # this home's dispatcher may claim (list or comma-separated string). None = any existing
    # profile is claimable. Set = fail-closed (an empty list claims nothing). Every home has a
    # root profile named "default", so on a shared kanban.db every home can otherwise claim
    # default-assigned cards.
    "dispatch_profiles": None,
    # Auto-run the decomposer on Triage tasks every tick. False = manual via `hermes kanban
    # decompose <id>` or the dashboard's Decompose button.
    "auto_decompose": True,
    # Max triage tasks decomposed per tick, bounding the aux-LLM burst from a bulk load. Excess
    # defers to the next tick.
    "auto_decompose_per_tick": 3,
    # Running tasks with no heartbeat (last_heartbeat_at) for this many seconds are reclaimed to
    # ready on the next tick; a still-running local worker is terminated first. 0 = off.
    "dispatch_stale_timeout_seconds": 14400,
    # Each tick, requeue 'running' cards with broken claim bookkeeping (claim_lock or
    # claim_expires NULL with a dead worker) that TTL/crash/stale recovery can't see. False
    # keeps orphans frozen for manual forensics.
    "reconcile_orphans": True,
    # Notify subscriptions survive `done` (completion is reversible) and are removed on archive.
    # On boards that never archive, the notifier GC purges subscriptions for tasks done with no
    # activity for this many days so stale rows aren't scanned forever. 0 = off.
    "done_sub_retention_days": 30,
}

# ``quota_routing``: provider pacing for background sessions (website/docs/user-guide/features/quota-routing.md).
# Off by default. Which entries of a mapping's chain may be paced is the mapping's own ``pace_band``.
DEFAULT_QUOTA_ROUTING = {
    "enabled": False,
    # One row per chain entry the pacer may classify: provider, model glob, ``family`` (the pool name
    # CLIProxyAPI reports), billing lane (included|paid|unknown) and ``expensive`` (never paced ahead).
    # Admission and every automatic recovery read this table.
    "routes": [],
    # CLIProxyAPI ``GET /v0/management/quota/pools``: ``url``, the .env variable holding its management
    # key (``key_env``), and how long a reading is cached or trusted. A failed read counts as gap 0.
    "pools": {"url": "", "key_env": "", "cache_seconds": 300, "max_age_seconds": 1200, "timeout_seconds": 3},
    # The report's per-pool session cost (<HERMES_HOME>/state/quota-routing/pool-cost.json). A pool with
    # fewer sessions than ``min_sessions`` or an older report has no usable estimate and is never paced.
    "cost": {"min_sessions": 20, "max_age_hours": 36},
    # The .env variable holding the CLIProxyAPI client key with the ``retry-owner`` attribute. Only a
    # Kanban worker's own turn requests send it; "" keeps every request on the ordinary key.
    "retry_owner_key_env": "",
    # After the first typed defer, the worker drops the retry-owner key once this many seconds pass.
    "retry_owner_deadline_seconds": 1800,
}

BACKGROUND_WORK_DEFAULTS = {"quota_routing": DEFAULT_QUOTA_ROUTING, "kanban": KANBAN_DEFAULTS}

AGENT_RECOVERY_DEFAULTS = {
    # Once api_max_retries AND the fallback chain are spent on a transient outage (5xx, 529,
    # connect/read timeouts) with nothing delivered, retry this many more cycles (jittered
    # 15/30/60/60/60s, Retry-After wins up to 120s) behind a visible countdown; Esc stops it.
    "auto_recovery_cycles": 5,  # auth/format/billing/policy errors never enter; 0 disables
    "auto_recovery_max_wall_seconds": 300,  # turn-wide bound on one outage (0 = unbounded)
    # A chat you started waits this long (total) for a route that comes back on its own, then
    # retries from the top of the chain, instead of ending with "fallback chain exhausted". A reset
    # further away fails at once, naming the time. 0 disables. Not for cron, workers or subagents.
    "attended_reset_wait_seconds": 1200,
}
