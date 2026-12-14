# Shared primary cooldown

## Fork patch identity

This maintenance unit owns the fork patch identity `shared-primary-cooldown`.

## Required behavior

A rate-limited, upstream-rate-limited, or overloaded primary route
records its wall-clock cooldown under `$HERMES_HOME/state/model_cooldowns.json`. Billing
exhaustion is lane-scoped and stays in `CredentialPool`, so it does not arm this model-wide
breaker. Legacy billing-only records from releases before this lane-scoped behavior are discarded during state reads, so an upgrade cannot inherit a stale model-wide billing cooldown. Subagents, cron runs, and gateway-created agents adopt the first configured fallback
without retrying the primary while that record is active. The outage notice is
atomically claimed once per outage; the recovery notice is emitted only after a
successful primary response and only by the process that clears the record. A
response counts as primary success only when the agent's live route (provider,
base_url, model) equals the record's route and no fallback is active, so a
fallback reply never clears the outage. A rate-limit switch keeps a generic notice
when the shared record is unavailable or when it moves the user to a model other
than the one the outage notice announced.

An agent already on a provider fallback re-reads the shared record at every turn
start. While the record is active, the agent stays on the fallback and its in-memory
deadline follows the record, so a longer window that another process re-armed wins.
Restore only proceeds once the shared window has passed or the record is gone, and
restore never rewrites the record. Unreadable or malformed state files are not cleared
outages: fresh agents with a fallback chain use that chain without re-arming state or
inventing a record, and cached provider-fallback agents stay on fallback even after their
local deadline passes. Existing cached records and deadlines are preserved. If no
configured fallback can bind, turn-start adoption refuses the turn rather than probing
the primary. A successful read of absent or expired state releases this hold; agents
without a fallback chain retain the existing state-file skip. Unavailable-state adoption
uses the explicit `cooldown_state_unreadable` reason so its fallback notice describes the
state-file failure rather than inventing a provider failure.

Overload (`FailoverReason.overloaded`: HTTP 529 or 503 unless the body reads as context
overflow, any 5xx or 400 whose body names a local memory ceiling, a 429 with overload
wording, a status-less overload message, Gemini `unavailable`, and 403
`upstream_unavailable`) arms exactly like a rate limit. A `Retry-After` on the overload response is the
provider reset, capped at 24 hours with a warning that includes the raw hint. Readers
apply the same bound from the original observation. Without a hint the shared no-reset
backoff applies. The record's `reason`
is `overloaded`, so `hermes fallback status` shows it and the outage notice reads
"is overloaded until HH:MM". Generic 500/502 (`server_error`), timeouts and connection
errors do not arm; they keep the per-session retry, the generic fallback notice and the
short chain-exhaustion cooldown. `switch_deferred_by_reset` still applies only to rate
limits.

Readers treat a record whose `reset_at` or `recorded_at` is not a finite number (NaN,
±Infinity, junk), or whose `reset_at` is more than 31 days out, as malformed and prune it.
`arm_cooldown` ignores such a provider reset and falls back to the shared backoff. The
31-day ceiling admits weekly and monthly usage caps. `hermes fallback status` prints
`unknown` for a reset it cannot format instead of raising. A corrupted state file
therefore cannot pin a route through a malformed route entry or crash the status listing.
A malformed or unreadable top-level file is different: agents remain fail closed, and
status reports that the state is unreadable rather than claiming no cooldowns are active.

A 429 that arrives while the record is still active came from a request already in
flight before the outage was recorded, not from a fresh probe. It keeps the current
backoff level and the window exactly as recorded, so a burst of concurrent 429s costs
one 60 s window rather than 60 → 960 s, and a busy host's in-flight failures never push
the half-open probe back. A re-arm without a provider reset never shortens an active
window, so a header-less 429 cannot pull a known two-hour reset forward. A provider reset
time still replaces the window, since it is the authoritative answer. Backoff escalates
only on a 429 after the window lapsed, which is a real re-probe.

An explicit monthly usage-limit 429 names an exhausted billing cycle, even if it
omits the renewal date. Use the provider's valid cycle reset, otherwise recheck after
24 hours or a longer valid retry minimum. `monthly_quota` distinguishes a confirmed
reset from a recheck. Neither a concurrent throttle nor an overload can shorten that
hold. Primary requests and fallback binds compete for the same probe lease. The
listed deadline includes the lease so reviewers do not fan out while a probe runs.
An undated recheck survives idle periods beyond the ordinary stale-record grace.
Only a successful response from that route proves recovery.

An ordinary transient failure with no provider reset is not quota evidence, so its shared window is
bounded: the no-reset ladder is 60 → 120 → 240 → 300 s and stops there
(`_NO_RESET_COOLDOWN_SECONDS`); the stored level stops at 4. Only real re-probes move
the level, and only the record's own level counts: an agent's in-memory streak never
seeds a fresh record, and every worker re-arms from the record, so a hundred workers
sharing one route cannot compound it past the cap. Readers clamp a record an older
release let escalate (level and, for a backoff-sourced record, window), so an inflated
live record stops holding its route within five minutes of when it was written, with no
operator reset. A provider-declared reset (a quota wall such as a 30 h limit) keeps the
time the provider gave within the 31-day horizon. Only its level is clamped.

An attended turn (gateway platforms and the CLI, i.e. a person waiting on the reply; not
kanban workers, cron runs, subagents or delegated children) makes at least one real
request before the fallback chain counts as exhausted. When every remaining route is
held only by the breaker's own backoff, the walk binds the earliest-expiring one; a
route the turn has already run a request on is not offered again that turn. At turn
start, an agent cached on a fallback adopts the earliest-expiring route the same way,
and stays on the primary when the primary's own backoff ends no later than the best
fallback's. A provider-declared reset is never overridden. Machine-paced sessions keep
honouring the shared record strictly.

An expired record counts as the same outage only within a grace period: the larger of
10 minutes and the record's own window (up to the 4 h ceiling a provider reset can
leave). Busy profiles probe within seconds of expiry, so a record nobody re-armed
within that grace belongs to an outage that already ended. A 429 after the grace starts
a new outage, with a fresh outage id, an unclaimed notice, and backoff starting again
at 60 s. Readers prune these stale records, along with malformed ones.

`hermes fallback status` and `hermes fallback cooldowns` list active records.
`hermes fallback cooldowns clear --all` clears cooldown and probe records, but keeps
recovery tombstones so late in-flight failures cannot resurrect a recovered outage. If the file itself cannot be
read or parsed, this explicit operator action renames it to a `.corrupt-<time_ns>` backup
under the same writer lock, preserving the bytes for diagnosis. The CLI reports the
backup path. Lock or rename failures still exit nonzero; targeted clears do not quarantine.
`hermes fallback cooldowns clear <provider/model | model>` clears records that match
exactly. A bare model name matches that model on every provider, and substrings never
match. Neither form changes the configured fallback chain. `hermes fallback clear`
keeps its original meaning and empties the chain. A clear does not interrupt a turn
that is already running. Live cached agents pick it up at their next turn-start check,
which finds no record and lets the agent retry the primary. The same check also treats an
expired record as authoritative over the agent's cached deadline. A provider reset can
shorten an outage below a deadline cached earlier, so a cached fallback agent probes the
primary once the shared window passes. The expired record stays until that probe succeeds
and clears it with one recovery notice.

Half-open probes carry one durable owner token. A local token stops suppressing cooldown
arming as soon as it loses durable ownership (expiry, takeover, operator clear, or
replacement), and every primary exit consumes its local token even if settlement fails.
An older claimant must not overwrite another process's live probe. Runtime claims size
the lease to the primary request timeout plus a 120 s margin (SDK default: 600 s),
rather than scheduling renewal. A valid live lease survives expired-record pruning.
Probe failure reasons derive from `_SHARED_COOLDOWN_REASONS`, so rate-limit and overload
failures re-arm the existing outage and double its backoff instead
of releasing the lease for an immediate retry. Billing failures are lane-scoped and do not
re-arm the model-wide outage. `server_error` and `timeout` are explicit
probe-only additions: they do not arm a fresh shared breaker, but a failed half-open
probe is evidence that an already-recorded outage persists. When the request leaves the
primary for either reason, re-arm that outage with the same exponential backoff. Same-primary
retries retain the lease; interrupt/cancel exits release it without escalation.
Custom URL ownership is cached per profile/config revision and snapshotted before taking
the cross-process state lock; alias merging cannot parse config while holding that lock.

## Source surfaces and proof

- `agent/shared_primary_cooldown.py`: file-locked, atomic per-`HERMES_HOME` state.
- `agent/fallback_cooldown.py`: writer and shared backoff escalation.
- `agent/fallback_attended_route.py`: the attended-turn exception (earliest-expiring backoff-held
  route binds so a person's turn makes a real request; provider resets never yield).
- `agent/shared_primary_cooldown_runtime.py`: fresh-agent adoption, including unavailable-state fallback.
- `agent/agent_runtime_helpers.py`: the turn-start shared-record refresh for
  agents already on a fallback, and turn-start gating.
- `agent/chat_completion_helpers.py` and `agent/chat_completion_nonstream.py`: notice claim and recovery clear.
- `hermes_cli/fallback_cmd.py`, `hermes_cli/subcommands/fallback.py`: `status` and `cooldowns [clear]`.
- `tests/agent/test_shared_quota_windows.py`: overload cap, monthly recheck and concurrent probe ownership.
- `tests/agent/test_shared_primary_cooldown.py`: separate-process persistence, one-claim regression,
  real request-path (`run_conversation`) outage and recovery tests for the streaming,
  non-streaming and `direct_api_call` wrappers, and notice-retention tests. It also covers a
  cross-process regression (a cached fallback agent must honor a longer window that another
  process re-armed), stale-outage grace and pruning, the stranded fallback index, and exact
  clearing that reaches a cached agent at its next turn. Overload cases cover 529 with
  Retry-After and 503 without it through `run_conversation`, in-flight versus lapsed
  overload backoff, non-arming 500 and timeout, and non-finite record pruning.
- `tests/agent/test_overload_cooldown_attended.py`: the 2026-12-08 incident. An inflated
  overload record gives a short cooldown and expires with no manual reset; worker streaks do
  not compound; in-flight failures never push the window back; provider-declared resets keep
  their time; an attended turn with every route shared-cooled makes one real request on the
  earliest-expiring route (platform table, once-per-route, adoption, quota walls never
  overridden, real `run_conversation` turns against the loopback stub) while kanban, cron,
  subagent and delegated sessions touch no fallback.
- `tests/agent/test_shared_primary_probe_review.py`: all shared arming reasons (rate-limit, upstream-rate-limit,
  and overload) re-arm and double probe backoff for enum/string inputs; billing stays lane-scoped. Server errors and timeouts escalate only
  an existing probe outage, never arm a fresh breaker. Also covers lost-lease rearming, operator clear,
  takeover recovery, preserved tombstones, profile/revision-scoped config caching, and
  long-request lease coverage through both runtime claim entry points.
- `tests/hermes_cli/test_fallback_cmd.py`: the `cooldowns` list and clear surface, plus `clear`
  keeping its chain meaning, and `status` on a non-finite record.
- `tests/agent/_shared_cooldown_stub.py`: loopback OpenAI-compatible stub and child runner;
  `failure_status` selects 429, 529, 503 (overload body) or 500.
- `evals/provider_fallback/probe_shared_primary_cooldown.py`: isolated multi-process E2E; every turn
  runs through `run_conversation`. A pass prints three `PROBE_OK:` lines; the third is the 529
  overload phase.

## Upstream status

No upstream equivalent was found during S0. This is fork-only until an equivalent
released implementation exists upstream.

## Retirement and rollback

Retire when the selected upstream release provides shared primary cooldown state,
fresh-agent adoption, atomic outage notices, recovery ownership, and the CLI
inspection controls. Roll back by reverting the commits carrying
`Fork-Patch: shared-primary-cooldown`.

Contract tests: `tests/agent/test_shared_primary_cooldown.py`, `tests/agent/test_shared_primary_probe_review.py`, `tests/agent/test_overload_cooldown_attended.py`, `tests/hermes_cli/test_fallback_cmd.py`.
