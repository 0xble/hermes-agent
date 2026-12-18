# Fork CI reliability

## Prompt-prefix journey isolation

Fork patch identity: `release-qualification`.

The cross-surface prompt-prefix journey runs in its own file so the default 300-second watchdog applies independently of the CLI-only and TUI-only restart journeys. Both files use the same fixture and assertion helper to verify the cached prefix and durable history. Retire the split when the selected upstream suite gives these journeys independent execution bounds.

Contract tests: `tests/e2e/core/history/test_prefix_stability.py`, `tests/e2e/core/history/test_prefix_stability_surface_switch.py`.

## Reset cleanup fixture scope

The reset resource-cleanup probe has a cached agent but no persisted old
conversation. Its mock route index stays empty so cold goal/loop retirement
cannot consume the close-start window before resource cleanup begins. Keep the
real reset handler, off-loop close, heartbeat and survivor assertions unchanged.
The fixture correction reuses owner commit `42a358abfdd1183332132a178c19e6130b01318a`
and changes no production behavior or wait bounds.

The shared-metrics worker join retains its 10-second bound and assertion. On
failure it dumps all thread stacks to distinguish a native flush wait from
SQLite contention. The hosted database-locked warnings alone do not establish
the worker's blocking point, and inserting another join between sessions would
only split the time budget without diagnosing the stall.

## Historical git-install download isolation

The dispatcher-restart E2E also covers the gateway submitter's spawn/publication gap. The
submitter adopts its PID on the live run before contacting the owner, using the same registration
as the former CLI worker. A killed dispatcher therefore leaves a live handle for TTL extension,
and a reclaimed submitter exits before admission. Native CLI PTY coverage keeps its private tmux
server alive across empty-session gaps and destroys it in teardown, avoiding last-session shutdown
racing the next client launch.

The shallow/partial clone suites retain smart HTTP, complete subject ancestry, historical
N-1 installer bytes, all clone-shape/transfer assertions and the 900-second nightly file bound.
Their three simultaneous real installs share only explicit runner content caches (uv, managed
Python, npm and SHA256-keyed PM archives). Each native store, checkout, PM install identity,
venv, active selection record and Hermes user home remains distinct. PM's machine uv cache is
linked to the explicit content cache because PM intentionally does not use `UV_CACHE_DIR`.
The shell runner carries explicit `UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`, and `npm_config_cache`
inputs across its `env -i` boundary under private names. The file runner restores them only for
files inside `tests/e2e/core/upgrade` and removes the private names from every worker. Ordinary
tests and their subprocesses receive none of these caches, even in a mixed invocation. The runner
regression also proves installed/runtime/user state and credentials remain scrubbed.
Only absolute explicit cache paths are eligible. Resolve symlinks and refuse descendants of
`.hermes`, `.cache/uv`, `.npm` and `.local/share/uv` under the OS password-database home, even
when `HOME` names a sandbox. Failure to resolve that account also drops these inputs.
N-1 receives a private copy of the runner's actual uv, avoiding repeated Astral bootstrap.
The Git worlds pass the existing `--skip-browser` option to both real installer versions.
Their contract is clone shape, transfer, hydration and update behavior, not optional browser
provisioning. In the local Linux reproduction on failing commit `80718d41`, partial/shallow
installers spent time in `npx playwright install --with-deps chromium` (a separate 600-second
optional step), then completed in 566/586 seconds. Only `test_upgrade_path.py` reproduced the
900-second kill, during its sixth scenario. These observations do not establish the exact
subprocess responsible for either historical partial/shallow kill.
Skipping that unrelated step does not replace the installer or bypass Git/dependency assertions.
Cold real installer download coverage remains in
`test_install_fresh.py::test_fresh_install_serves_head_and_runs_a_turn`: its `installed` fixture
starts with an empty machine home, does not use `InstallCache` or copy uv/runtime artifacts,
and runs the real installer against its pinned download sources. This PR does not preseed that
separate cold path; all three git worlds retain the download-sharing optimization.

`make_leg(root, template_home)` remains supported for other upgrade suites. Omitting the optional
cache creates download storage under that leg's own root; only explicit fixture-cache callers share
content and opt into PM archive preparation. Keep caller audits and a two-argument regression when extending shared test helpers.

`test_upgrade_path` uses the same download-only fixture for its repeated N-1/update legs. Its
bare origin advertises only the subject branch, like `_install_helpers.make_origin`, rather than
all branches of a developer's partial clone (whose unrelated missing blobs could trigger network
fetches during a local fixture clone). No source clone is redirected to external GitHub. The
small local-repository regression proves the unrelated branch stays unadvertised; cache
regressions prove user state and installed environments are not shared.

## Bounded archive acquisition and diagnostics

`InstallCache.artifact` retains only bytes matching a lockfile SHA256. A complete cache hit
performs no HTTP request. A cold request uses curl's 10-second connection and 30-second total
bounds, no retries, and atomic publication. Status, URL and checksum failures surface immediately.
Preparation tries each lock URL first, then the maintained pinned mirror on download or checksum
failure, checking the same SHA256 for either source. If both fail, diagnostics name both URLs.
Each sandbox receives
private copies of PM's `fetch-<sha256>` entries. PM may delete those copies after publication
without losing the retained archive. Retained archives are stored beside the explicit uv cache
(in `<uv-cache-name>-pm-archives`), outside uv-owned buckets, so `uv cache prune` cannot
discard them. Only shell-installer worlds extract bootstrap uv from the exact pinned archive
into the slot the unmodified historical shell installer already checks. Legacy handoff legs seed
archives without pre-extracting that slot: the staged-uv bootstrap assumes the launching Python
is suitable, while N-1 may run Python 3.13 and HEAD requires 3.14. PM must acquire its complete
pinned toolchain on that path before preparing the new runtime.

The previous shared `HERMES_RUNTIME_DIR` was a mutable native store. Its `.install.lock`
serialized the nominally parallel installs across downloads. It was not an immutable download
cache, and its archive entries disappeared after successful publication. PM runtime preparation
and venv selection are separately scoped to each install, so this does not establish a runtime
preparation deadlock.

Each step that uses the download cache has its own bound: archive requests and cache locks
30 seconds, the historical installer 600, the retained clone 120, each `hermes update` 1200,
passive checks 600 and version probes 180. Raw Git helper operations are bounded too. uv and
npm HTTP requests receive explicit shorter transport limits. No assertion, clone shape, update
scenario or outer watchdog is relaxed. A slow or failed step produces an ordinary failure with
subprocess output.

These files previously shared one 840-second budget per file, spent in parallel by every
shape, and each later command got only what was left. On the hosted Linux nightly a whole
file now takes up to about 980 seconds, so an update got 31-339 seconds and a version probe under 3
seconds (nightlies 46998779908 and 47043525652). Per-step bounds need a file watchdog that
fits the measured file, so the slow upgrade files carry their own bound in `FILE_TIMEOUTS`
(see [ci-slow-file-timeouts.md](ci-slow-file-timeouts.md)).

Contract tests: `tests/e2e/core/upgrade/test_install_downloads.py` `tests/e2e/core/upgrade/test_install_cache.py`

## Worker deadline exit observation

The deadline probe keeps its 2-second request bound and immediate worker-reaped
assertion. A killed non-child can close its inherited stdout pipe before the
kernel marks it a zombie. The caller has already read EOF, so the sleeper cannot
still retain that pipe, but an immediate liveness probe can still see it exiting.
Observe descendant exit within the existing 5-second cleanup bound, matching the
sibling worker lifetime tests, and kill any owned survivor on failure. Keep the
no-survivor assertion and production cleanup unchanged. Hosted run
https://github.com/0xble/hermes-agent/actions/runs/42753302737 recorded this race in
`test_worker_deadline_reaps_the_worker_and_its_child[True]`.

Contract tests: `tests/pm/test_worker_deadline.py`, `tests/pm/test_worker_lifetime.py`.

Retire this fixture correction when upstream observes asynchronous descendant exit
without assuming zero signal-delivery latency. Rollback changes no product state.

## Upgrade scenario scheduling

The historical N-1 migration file previously ran 7 cases serially. On failing
commit `80718d41`, its real Linux reproduction reached the sixth case at 14:39
and was killed at 900 seconds. With bounded downloads on `56ff43da`, the first
3 cases passed, the lock-only recovery exhausted the 840-second diagnostic
budget, and the remaining 3 cases reported that budget exhaustion. The active
subprocess reached HEAD runtime preparation, not a perpetual Git freeze seam.

Schedule clean/long-scalar, autostash, interrupted-pull, interrupted-dependencies
and offline cases in separate files, following the existing hostile-commit layout.
All 6 complete test-function ASTs (7 parametrized cases), assertions, guards and
historical base selection remain identical. Each file owns its provider, seed,
installed environments and user state. Only explicit download caches are shared.
This adds 4 seed builds while removing serial aggregation under 1 file watchdog.
The nightly command discovers the whole directory with retries disabled. The 900-second
watchdog remains unchanged for these files.

Retire this scheduling adaptation when the upstream harness schedules the same
fresh-install scenarios within the existing finite budget. Rollback restores the
original file grouping without changing product code or stored user state.

## Fork upgrade release contract

Git-world N-1 means the newest `origin` `deploy/nightly-*` promotion that is a strict
ancestor of the candidate, not the nearest upstream CalVer tag. Discover refs using a bounded
`ls-remote` and fetch a missing promotion object without changing `nightly.yml`. When those refs
are unavailable, use the immutable `deploy/nightly-20261103` floor
`002f8807dbdef3b9aa450980baa501c6e9920f58`; fail loudly if neither resolves. Ignore promotions
before that floor. Both it and subsequent promotions contain upstream #126150's shallow healing
fix (#123254), while upstream `v2026.9.24` performs an unfiltered `git fetch origin main` before
swapping updater code. A depth-1 *install* does not make that later fetch depth-limited: the real
smart-HTTP backend correctly sends hundreds of MB of historical blobs. This is a historical
product defect, not a cache, browser, dumb-HTTP or fixed-pack fixture defect.

Provision the genuine promoted runtime first, then seed its retained depth-1 Git metadata with a
fresh real depth-1 smart-HTTP clone of the same commit. Modern bootstrap heals shallow clones at
install time, so seeding before bootstrap cannot model retained legacy user state. Replace only
the sandbox checkout's `.git`; never its source or installed dependencies. Record the real clone's
shape and transfer baseline. Use this shared `World.seed_clone_shape` for partial cells too,
asserting exact tree:0/blob:none/full input shapes so bootstrap cannot silently erase updater
coverage. Keep the original shape, transfer, ancestry and two-update
assertions. Passive checks advance through 3 synthetic releases on the real origin after HEAD,
so a recent promotion cannot collapse their 3 distinct shallow grafts. Current shallow-healer
real-Git regressions remain independent of release selection;
never truncate history, patch the historical updater or raise either timeout to make this pass.

Local prerequisite: run historical upstream-tag suites from a tag-pinned object store rather than
sharing mutable refs with other worktrees. A global `fetch.pruneTags=true` (with prune enabled)
lets another fetch against the fork delete a just-hydrated upstream tag the fork does not publish,
silently selecting August again. Verify the selected tag/SHA at execution time. This is separate
from immutable object hydration needed for a partial developer checkout; hosted full-history,
fresh-tag checkout is the arbiter for unchanged `test_upgrade_path.py`.

Contract tests: `tests/e2e/core/upgrade/git/test_release_selection.py` `tests/hermes_cli/test_update_shallow_heal.py`

Historical baseline: nightly 41454766643 completed shallow/partial/upgrade_path in 659.5/677.8/816.0
seconds; 41834945580 timed out all three at 900 seconds. That establishes expensive successful
runs, not a proven deadlock. Local process snapshots show installer dependency/runtime downloads
and N-1's npm workspace install after the loopback Git clone has completed. Network is still
required on a cold dependency cache; do not describe this fixture as offline or claim complete
nightly coverage from a focused run.

## Required behavior

The current CI interface is owned by [repository-ci-contract.md](repository-ci-contract.md);
this unit keeps the reliability rules that every profile must still satisfy. Two profiles
carry different evidence and must not be confused:

- **Two-step queue.** A PR push runs the quick lane (repository guards, static and Node gate, prompt-surface
  diff), aggregated as `pr-checks`, which admits the PR to the Mergify queue together with
  `landing/reviewed-gated`. Mergify batches queued PRs (dynamic batches of 1 to 5, 2 batches checked
  speculatively at once) on a draft `mergify/merge-queue/*` PR, and only that batch head runs the full
  gate, every Python and e2e shard included, aggregated as the required `qualification` check. Mergify then fast-forwards main to the exact
  qualified SHA. Branch protection requires `qualification` without strict up-to-date. While the base has no
  `.mergify.yml`, an ordinary ready PR qualifies directly, which is how the queue configuration itself landed.
- **PR gate** (`./bin/ci gate <sha>`, run by `.github/workflows/gate.yml`, aggregated as the
  required `qualification` check): static policies, the focused Python files listed in
  `GATE_PYTHON_FILES` in `scripts/ci/portable.py`, and the bounded Node checks. It is
  deliberately partial. A gate pass is not complete-suite evidence.
- **Complete profile** (`./bin/ci nightly <sha>`, `.github/workflows/nightly.yml`, and the
  local `./bin/ci full`): the canonical `tests` tree through the isolated
  `scripts/run_tests.sh` harness plus all nine nonrelease Node checks, E2E, docs, Rust and
  container lint. Claims of complete coverage need this profile, not the gate.

The hosted static job runs `python -m scripts.code_health --base
"$(git merge-base origin/main HEAD)" --head HEAD` as a blocking step in a small
`uv run --no-project` environment with checkout-pinned Python and Ruff (no full
application install). The repository-owned `static` lane runs the same ratchet
with its checkout Python.
This compares committed PR changes with their merge-base, preserving existing
findings while rejecting new blocking patterns (including BLE001) and per-unit
cap growth. Global Ruff selection is unchanged. `qualification` already requires
the static job; no new required check or branch-protection setting is needed.
The git-guard wrapper delegates to `./bin/ci`; its lane list is not authoritative.

Upstream's `ca682666b8c` later wired code health into `lint.yml`. The fork had
already removed that workflow in `d77a654d860`; subsequent upstream integrations
retained its deletion and never added the ratchet to the portable static lane.
This is a missed upstream enforcement port, not evidence that a working fork
ratchet was deliberately disabled. Adding it at this source-owned boundary
preserves the separate ratchet instead of imposing legacy findings through Ruff.
Retire this wiring only when its replacement proves the same base-to-head
blocking behavior. This source-only patch changes no installed runtime.

Profile-owned plugins are tested from their canonical source repository, not from this
Hermes application checkout. A selected lane (`check --lane`) is partial evidence. No
profile uses changed-file classification, and the complete profile never substitutes a
smoke manifest for complete discovery.

Upstream-sync fixtures retain the fork's admission, detached-pruner, native
browser, resident-completion and degraded-platform contracts. Use a real base
interpreter and valid `pyvenv.cfg` when a release fixture executes Python,
instead of linking a fake environment back through another virtualenv. A
parked bot keeps the gateway serving local clients, while ownership conflicts
still terminate startup. Assertions must verify those outcomes, not merely
relax an exit-code expectation. Regenerate prompt-surface fixtures through
`scripts/ci/prompt_surface.py render` after changing tool catalog descriptions.

`run_tests_parallel.py` retains the child return code (and terminating signal),
runner status and presence/absence of a terminal pytest summary on every failed
attempt. A timed-out or crashed child with no parsed outcomes is reported as
"NO TEST OUTCOMES RECOVERED", never asserted to have run no tests. Keep the
failure-count headline and every cause bucket visible. On POSIX the runner asks
only the pytest child for its thread and live asyncio task stacks before the
existing deadline. The dump bypasses pytest capture and is included in timeout
output; process-tree cleanup still runs at the hard cap. Asyncio stacks are
best-effort if the main thread cannot run Python. Windows cleanup is unchanged.

Update-finish fixtures copy the native `plugins` tree as well as core packages:
bootstrap performs real registry discovery, so an incomplete fixture creates a
false gateway-restart followup after a genuine build failure. Startup fixtures
pin the import-time process home to their simulated launch home. Do not stub
control-socket admission or weaken the real-home I/O guard to make them pass.

TypeScript qualification keeps the composer's actual `void | boolean` promise
return and one finite `PromptSubmitResponse.status` union, including `rejected`.
Do not replace these with broad strings or suppress type errors.

Shared update E2E signal injection must never enumerate or signal another file's
processes when CI lacks usable bubblewrap. The existing fixture HOME boundary
scopes the command agent's process table and each signal request. Fallback close
kills captured kernel process incarnations, including detached completion
children, before the leak check reaps them. Kernel PID namespaces remain in use
where available. NamespaceHost explicitly passes `HERMES_E2E_NAMESPACE_MODE`
through the agent invocation environment: `pid` preserves every PID-namespace
process even when its HOME changes or is absent; `home` alone enables fallback
HOME filtering. Missing/invalid mode or missing fallback HOME fails closed.
Controlled process-table regressions cover both modes without host signalling;
controlled host regressions load the actual NamespaceHost implementation with
local helper/reaper stubs, without importing Unix-only dependencies. All eight
controlled cases remain unmarked for Linux, macOS and Windows. Native Linux
regressions retain foreign-sibling refusal and detached cleanup.
No test is skipped and no worker count or timeout is relaxed.
Before destructive signal delivery, the live-system guard records independently
verified identities from the test's full subtree. Bottom-up TERM can kill a
foreground child, reap its shell, and orphan a TERM-ignoring sibling before the
sibling is signalled. Remembering only the first recipient's descendants loses
that valid owner. Retained ownership still requires a fresh matching creation
time and each surviving group member's independent proof. Foreign, mixed,
recycled and unverifiable identities remain refused. Deterministic regressions
force sibling reparenting between delivery calls, and the real POSIX grace-kill
regression must pass without guard bypasses or longer timeouts.
The reset-cleanup liveness regression rendezvous with the actual worker via
`call_soon_threadsafe` and an asyncio event, then holds cleanup until the loop
releases it. Reset setup and executor admission have no separate one-second
speed requirement; the test still rejects inline cleanup and a reset that
omits cleanup. Every assertion path releases the worker, drains the reset task,
and stops the fixture's executor. Loaded-runner scheduling must not be confused
with an event-loop deadlock or repaired by widening a timeout.
The post-commit restart oracle follows the pause-record recovery warning rather
than the older fleet-restart wording, while still proving that the warning
clears only after a gateway serves the new commit.

Local native Electron case-spelling security tests require a case-sensitive
temporary filesystem. On a default case-insensitive macOS volume, provide a
job-owned case-sensitive APFS scratch image through `TMPDIR` to the canonical
`./bin/ci gate <sha>` entrypoint. Prove distinct case-only directory identities
before running. Keep the checkout's pinned toolchain and every assertion intact,
then detach and remove only the invocation's disposable image after all owned
processes have exited. Portable CI enforces this precondition before setup or
lanes on macOS. Direct npm case-spelling tests enforce it at their fixture
boundary too. Use `scripts/ci/case-sensitive-tmpdir.sh` to provision scratch
explicitly. [portable-ci.md](portable-ci.md) documents the commands and cleanup.

Electron fixture cost must stay proportional to the assertion under the full
project's default worker concurrency. The channel-version MSIX test shares the
checkout's import-only PM and release packages through directory junctions,
as it already does for Node dependencies, and admits each exact request once
through the existing synchronous batch validator before loading the real
packager configs. All four rollover cases still use the real MSIX writer and
Python artifact recorder, including the wrong-application rejection, but share
one in-process Node module and one Python recorder instead of eight cold
process starts. The writer module stays beside its disposable packaging tree
so its real module resolution and build hooks retain the fixture boundary.

The review payload-cap fixture uses Git's index and one shared blob for most
of its over-cap rows, plus real untracked files on both sides of the cutoff.
It still exercises real Git status/diffs, line counting and the renderer cap,
without creating, reading and deleting thousands of physical files. The
source-handoff fixture gets the canonical install key from Python once and
stages channel records directly. One Git fast-import creates its four empty
commits instead of a commit/rev-parse subprocess pair per commit. The config
writer has its own Python tests;
both release-channel forced handoff probes remain real. Main's unchanged
branch snapshot is reused for the UI fallbacks, with the no-publication-I/O
assertion starting before its real Python check. Keep existing
deadlines, worker policy and behavior assertions. Retire these adaptations
when upstream fixtures provide the same bounded work and coverage.

The post-commit restart oracle follows the pause-record recovery warning rather
than the older fleet-restart wording, while still proving that the warning
clears only after a gateway serves the new commit.

Portable Python execution passes `--file-retries 0`, including E2E and native OS
qualification. A fail-once test stays failed at the gate entrypoint. Interactive
runner defaults remain unchanged. The Windows Desktop cwd self-test retains its
60-second limit; on a timeout it snapshots the PowerShell parent exit state
and live descendant PIDs/names/statuses, kills the snapshotted process tree,
then performs a bounded drain to capture partial stdout. If the drain still
times out, it raises the snapshot without closing a pipe held by a reader thread.
Nightly 36492811025 timed out inside Python's stdout reader-thread join,
without child output or process-state evidence. The exact test and updater script
were unchanged from two earlier successful Windows lanes, so the runner-versus-
child cause remains unknown. This diagnostic tests the next failure boundary,
not a claim that process inheritance caused that run. Upstream issue #95971
records a different updater fixture hanging on hosted Windows; no product change
or changed timeout is justified by this run alone.
`scripts/ci/tests/test_portable.py` exercises
both outcomes with a real pytest file and a persistent attempt counter. The slow
summary E2E explicitly configures `compression.abort_on_summary_failure: true`
when asserting no archived history: with the default false, a second stalled
summary route intentionally commits a deterministic fallback without using the
failed model's output. Nightly run 36456019275 recorded the slow-mode
archiving assertion, but its test output does not expose the summary route; the
existing deterministic fallback implementation explains why the assertion can
fail. The abort-mode test still checks that a cancelled or late summary cannot
archive history. The Desktop tenancy E2E retains its 150-second cron deadline
but, on failure, reports per-profile request counts, heartbeat/success age, and
canary job state (no prompts or keys) so the next missed fire can be attributed
to enumeration, ticker liveness, claim, or execution instead of an opaque timeout.

The real-process self-reaping-supervisor fixture waits for both the child's
startup and a parent-ready marker written after its TERM trap is installed.
A controlled FIFO hold after the fork reproduced the old fixture accepting
child readiness alone: the actual registry delivered TERM before the handler
existed and the supervisor exited -15. Holding that same point now keeps the
readiness predicate false until release. Exit-zero and parent-only TERM
assertions remain unchanged, as do production parent-first signalling, grace
windows, worker counts and timeouts.

The process-registry unit fixture isolates PM's PATH store with a temporary
`HERMES_RUNTIME_DIR` (as in `test_store_path_dirs_cache`) and console-script
discovery with `_resolve_hermes_bin_dir = lambda: None` (as in
`test_persist_on_release`). These tests exercise process spawning and teardown,
not the operator's managed Hermes installation. The payload-aware resolver
introduced in `3383a1d8b3` probes a sibling `manifest.json`; in a checkout under
real `HERMES_HOME`, that sibling is correctly outside HomeIOGuard's source-tree
exemption. The persistence lifecycle fixture owns the same temporary PM store
and stubs unrelated dependency activation when importing `run_agent` for cleanup
hooks; it still executes the real lifecycle method, survivor wrapper and registry.
An exact-main fixture reproduced all eighteen original guard failures before
this isolation; isolating console-script discovery alone did not fix PM's
independent store lookup. Leave payload discovery, the home guard and every
process assertion unchanged. Run both process files alongside the real-home
tripwire tests; retire this adaptation when upstream isolates those host lookups.

Prompt-surface review keeps full commit ancestry for the merge-base comparison,
but its checkout uses Git's `blob:none` partial-clone filter. Fetching every
historical blob exhausted the job's 5-minute budget before review could run,
even though the review reads only the head tree and the merge-base snapshot.
Checkout and base `git archive` hydrate the content actually read. A real local
Git regression leaves an unrelated historical artifact missing while rendering
the base-to-head prompt diff. The job timeout, staleness test, committed
snapshots, qualification requirement, and core-approval path are unchanged.

The PM upgrade harness must re-pin its local-origin `main` channel after writing
fake-provider configuration. Replacing `config.yaml` otherwise erases the
installer's channel record and makes an official-origin sandbox fall back to
`stable`, spending live anonymous GitHub API quota. Keep the managed-environment
`update --check` behind a dead HTTP(S) proxy and assert `Update channel: main`;
its Git origin is a local path and must remain usable without release HTTP.
`tests/hermes_cli/test_pm_update_check_harness.py` reproduces a rate-limited
403 through the real checker before configuring, then verifies that the real
harness restores `main`, makes no release HTTP request, and leaves HEAD and
configuration unchanged during `--check`. This ports upstream
[PR #147904](https://github.com/NousResearch/hermes-agent/pull/147904), with an
additional deterministic regression. Retire this fork note when the upstream
fix and equivalent no-network coverage are present through normal integration.
Do not substitute a GitHub token, retries, skips, or a successful unknown state
for the fixture's local-origin contract.

The nightly fetches upstream CalVer release tags before its historical upgrade E2E:
`actions/checkout` sees only fork tags (latest `v2026.8.3`), otherwise the test's
`git describe HEAD~1` stages an obsolete updater instead of the previous release.
The test still uses a local origin with no network and seeds a v45 user config to
exercise the MCP disabled → enabled migration even when the release binary is v46.
A missing upstream tag fetch fails the nightly rather than silently narrowing coverage.

The macOS immutable-release plugin rejection matrix builds one real checkout and
candidate venv, then tests each plugin kind through the existing-candidate smoke
path. The previous five parametrized cases each independently rebuilt the entire
web UI and venv. On hosted macOS this exhausted the 300-second per-file bound
partway through the fourth case, not in launchd. Reusing a ready, immutable
candidate preserves each kind's import rejection, unflipped pointer, and partial
receipt without repeatedly testing unrelated build tooling.

The Codex host-binding catalog test keeps unrelated account-usage refreshes
offline. Otherwise its daemon can outlive the test, resolve a later test's pool,
and send an earlier key into that test's HTTP recorder. Host and exact-key
assertions remain unchanged. Dedicated usage tests still exercise real workers.

The OpenRouter image-provider catalog ownership test supplies fixture HTTP
responses and explicit runtime endpoints instead of reading OpenRouter's live
inventory. Every curated Image API id must still appear for OpenRouter and none
for Nous. A separate catalog-failure test builds the Image-API-enabled provider
and preserves that same snapshot/isolation contract when HTTP raises.
Recorded requests also prove the live parsing path ran rather than its
offline snapshot fallback, and that Nous never queried `/images/models`.
Upstream catalog churn must not turn this routing contract into a change detector.
Production continues to prefer live inventory and use curated metadata as the
offline snapshot; catalog absence alone does not prove a model's generation
endpoint or existing explicit overrides are unsupported. Related SDK-wiring,
accounting and plugin-only resolution tests stub the DeepInfra inventory,
OpenRouter pricing catalog and models.dev provider catalog respectively, without
replacing the behavior each test actually asserts.

ACP attachment uses cache-only registry, label, aggregator and recommendation
metadata plus shared endpoint caches. The background picker warmer also enumerates
named proxies whose slugs collide with canonical providers. Ordinary inventory
readers keep their live discovery behavior. Nous policy, tier, free-tier and
Portal recommendation behavior is unchanged from base: unknown policy remains
unfiltered, and expired governed catalogs synchronously refresh with the existing
8-second request timeout. This change does not invent a second entitlement cache.

See [portable-ci.md](portable-ci.md) for tool versions, worktree isolation,
coverage allocation, native qualification and release boundaries. Contributors
need no personal tooling or publisher credentials. Both exact-SHA profiles bind
results to the selected candidate and fail closed on cancellation or timeout.

As in PR #50, no profile runs signed desktop packaging, whose stamp requires release
context; it belongs to release qualification. Unknown skip labels and invalid concurrency
must fail rather than narrow coverage silently.

Historical: before the gate/nightly split, a standalone runner published a required
`local-ci/full` check that ran the complete profile on every PR, including all nine Node
checks. That check is no longer required; `qualification` replaced it.

## Supply chain scan on release syncs

The `fork-ci-reliability` patch gives Git a bounded rename search of 10,000
candidates when the scanner pairs removed and added paths. Git can otherwise
skip similarity detection on a large sync and report unchanged lines from a
renamed module as new. Keep the similarity threshold and the one-for-one
line accounting. New lines and additional copies must still trigger the scan.
Retire this adjustment when the released scanner handles edited moves above
the runner's default limit. Reverting it restores Git's configured search limit.

Contract tests: `tests/ci/test_repo_guard_checks.py`.

## Provenance and disposition

Fork patch identities: `fork-ci-reliability`, `ci-gate-cancelled-blocks`, `fork-ci`.
The `fork-ci` identity owns the subagent process handoff test synchronization below.

Fork-Patch-Backfill: ed3b7d08dfcd7475238cf8ec4c946a9b9ac9ddf6; fork-ci-reliability

`ci-gate-cancelled-blocks` owns the requirement that interruption cannot count as
success and that the Fork-Patch contract is checked. The portable static lane
enforces trailers, while the standalone runner rejects interrupted results.
The old Actions gate counted only `failure`, so `cancelled` fell through to success. A job that
exceeds `timeout-minutes` is recorded as cancelled, which is how #42, #51 and #53 each
reported all checks passing after being cut off mid-suite at the 30-minute cap this unit
raised. The trailer rule landed in #47 as a client-side commit-msg hook, which a squash
merge composes past; #48 merged one commit later with no trailer (repaired in #55 via
`Fork-Patch-Backfill`). The old Actions implementation can retire when the
portable static check and runner cancellation behavior are verified. Preserve
the behavior and this identity's historical ownership across that replacement.
Upstream design checked at `0ddeaf9334ff232a01612a51520a043db2cab77b` on 2026-09-21.
Root AGENTS and CONTRIBUTING require the canonical isolated runner and behavioral
regressions. The upstream runner assumes 96 cores; replicating that hosted cost
is unnecessary for this release-based personal fork. Repository CI is the owner,
not a runtime plugin or configuration setting.

The baseline runs 35623697079 and 35624448087 showed the same inherited failures.
The affected tests drifted from fork behavior: constructor state, profile-scoped
notification config, added Telegram handler, backup vanished-versus-error semantics,
cron timezone argument, pooled search-read instrumentation, and Telegram emphasis rendering. The quickstart test relied
on host RAM to produce a recommendation. Keep real constructors/profile routing and
pin hardware only at the probe boundary. Host-specific Cua launch tests exercise
Linux binaries and macOS app launches on their native hosts. Permission tests
resolve the temp-root alias before testing a new directory, preserving the
operator-owned symlink permissions policy. HTTP-mocked media tests also stub DNS
with a public address so host proxy routing cannot bypass or trip the real SSRF
guard. Readiness tests supply disk usage at the host probe, preserving the real
90% degradation calculation. Preserve unreadable-backup failure coverage
by injecting an actual archive-write error rather than treating a vanished file as
unreadable. Regenerate renderer vectors from the real oracle.

Related upstream searches for quickstart/hardware, memory_session_switch, conformance
vectors, watch drain, and background notification/profile semantics found no exact
replacement patch for the original CI failures. Later full local coverage found
the macOS Cua/temp-root issues also described by related upstream
[PR #110770](https://github.com/NousResearch/hermes-agent/pull/110770), open at
`f1ff453a1cdf56d95b42fa58c829231b64100b16`. Its Cua stubs corroborate the diagnosis.
The local permission fixture resolves its real path instead of mocking the
symlink guard, and Cua assertions run under explicit native OS markers. The
unrelated sitecustomize changes are excluded. No upstream contribution is claimed
for these fork adaptations.

The complete local run also exposed platform assumptions in fixtures. Canonical
path assertions preserve macOS symlink resolution; contributor collision tests
compare actual entries and contents on case-insensitive filesystems. Kernel
ownership counts real child process identities with psutil instead of GNU pgrep.
Native Linux markers scope GNU CLI and WSL tests. Unix socket tests use short,
owned temporary paths within Darwin's socket-name limit. Audio fixtures preserve
the Apple Silicon CPU safety policy and isolate the fake wake-word runtime.
Timer and remote-kernel concurrency fixtures use bounded Events to establish the
intended owner before asserting behavior; real worker threads and watchdogs remain
in place. Updater tests isolate all launchd inventory and profile-plist probes so fake
updates cannot discover the host gateway. No runtime safety guard is disabled.
The desktop installer-ownership fixtures wait for a readiness message from their real
Python children before checking process arguments or native update ownership. Full
platform concurrency left a shell wrapper running beyond its former 40 x 25ms
polling window. The managed-launcher fixture polls the atomic terminal-status file
within the existing test budget. macOS directory watches can coalesce changes
without naming that file, even after it exists, so events alone cannot prove
publication. Waiting on the file also covers publication before exec returns.
The existing finite Vitest budgets and all argv, log, status, mode and native-ownership
assertions remain intact. Three-second startup/update injection reproduces both
former failures and passes with condition-based synchronization, without retries.
The bundled gateway-ticket fixture links the selected Python's base interpreter,
not its venv executable. A copied venv binary depends on its adjacent `pyvenv.cfg`
to find the standard library, which is absent in the fake payload. With a copied
venv first on `PATH`, the unchanged test fails at gateway-ticket bootstrap, while
linking `sys._base_executable` passes through the real payload interpreter and
socket. The rejecting CLI shim, exact ticket assertion and existing timeout and
platform selection remain unchanged. No production resolver changes are needed.
Retire when upstream's fixture preserves an equivalent standalone Python layout.

The portable Linux sandbox exposed a browser port-allocation bug when IPv6 is
unavailable. Upstream [PR #91455](https://github.com/NousResearch/hermes-agent/pull/91455),
commit `c97962cd883e0da52ed821cf6c145eb1b938f5c4` by Petr Bohac, addresses the same
failure. Its patch was cherry-picked without committing and reconciled with the
current function layout. Probe actual IPv6 loopback availability, then require
exclusive binding on available families. Retain the upstream regression and
author credit in delivery. A real occupied IPv4 socket reproduced the bug before
the adaptation and was skipped afterward, both with simulated unavailable IPv6
and with the host's native dual stack. Full sandbox verification remains separate.

Doctor diagnostics also replaced explicitly selected remote terminal backends
with `local` when running inside a container. The narrow correction from
upstream [PR #94233](https://github.com/NousResearch/hermes-agent/pull/94233),
commit `3a38547622af647df999d9f9b2ea6f7450678b61` by Kyzcreig, preserves that
selection. The container informational message applies only when the selected
backend is local. Explicit Docker checks remain unchanged. The existing Vercel
diagnostic and secret-redaction test covers both container-probe outcomes.

Other portable-run failures came from fixtures inheriting container policy or
clearing their isolated home, and from inherited assertions predating deliberate
fork behavior. Permission and host-service fixtures now select their intended
host policy while retaining separate container-policy tests. Feishu persistence
uses an owned home and real atomic writing off the event-loop thread. Update
notification tests require truthful unverified-runtime messaging, bounded output
delivery and marker cleanup, rather than claiming the old runtime is healthy.
Cron alerts retain the upstream plain-language notice and cron-specific fallback
guidance. These repairs require fresh sandbox proof before migration acceptance.

The pre-fix full local baseline on macOS discovered 4,200 files: 49,601 passed,
74 failed, 560 skipped. Four updater files account for 14 failures, 26 failures
come from a separately owned Darwin native-search cleanup race, and 34 are the
host fixture defects addressed here. Focused reruns establish repaired fixtures;
the original full run is not reported as green. Candidate extension files are
additionally included in both bounded and full fork validation.

## Display watcher hosted-load race

The `fork-ci-reliability` identity also covers `tests/tui_gateway/test_display_watch.py`.
The process-wide lease watcher runs `_poll_runtime_files` every 0.5 seconds, while these tests
invoke the same pass directly. Under hosted load, the background pass could claim a launcher
liveness transition and update `_runtime_marks`, then spend time building the snapshot; the manual
pass returned before that broadcast, so the test saw no `display.status` event. The test helper now
serializes lease/runtime polls with one lock, preserving the real watcher and exact one-event
assertion while making the observation wait for the claimed broadcast. The external-start test also
holds that lock across its two start writes (`launcher.pid`, then `env`), so a background pass
cannot broadcast the half-written start as a separate transition. The runtime already treats
zombie launchers as dead in `tools/bot_desktop/runtime.py::_pid_alive`, so this is test-only
synchronization, not a production liveness correction. Retire when the watcher exposes an owned
synchronous poll/flush boundary or upstream makes this test isolation unnecessary.

## Subagent process handoff preconditions

The `fork-ci` identity covers `tests/tools/test_subagent_process_handoff.py`. Its
handed-off child ran `sleep 0.4` and its sibling and foreign processes ran fixed
sleeps, while the test enabled notification and spawned the sibling before calling
handoff. Under hosted load the handed child exited first, and the unchanged handler
correctly refused it as already exited, so the test read `status` from an error-only
result (hosted job 127391871875). Controlled scheduling of the unchanged test
reproduced that `KeyError`. Each real process now waits on a test-owned release
file until its ownership and notification preconditions exist. The handed process
is released only after handoff, and the test waits on completion publication
without consuming the parent's notification. Real subprocesses, parent delivery,
orphan accounting and exited, foreign and non-child refusals remain asserted.
Product code is unchanged. Retire when upstream synchronizes these preconditions.

Contract tests: `tests/tools/test_subagent_process_handoff.py`.

## Update pause consumer publish race

The `fork-ci-reliability` identity also covers
`tests/hermes_cli/test_update_pause_boundaries.py::test_consumption_checkpoints_debt_before_unlink_and_producer_death`.
Its consumer subprocess published `consumed` with a plain `write_text`, while the test waited only
for the path to exist and then parsed it. Under hosted load the reader could open the file between
create and payload write and fail with `JSONDecodeError`. The subprocess now writes a sibling and
`os.replace`s it into place, so existence implies a complete payload. Product code is unchanged.
Retire with the test if upstream rewrites this cell harness.

## Nightly Linux notification regression

The `fork-ci-reliability` identity covers the cut-completion notice assertion in
`tests/tools/test_notify_on_complete.py`. The formatter intentionally ends every
completion with `PROCESS_NOTIFICATION_END`; the older test still required the
payload's closing bracket to be the final character. Assert the exact bounded
output and framing terminator together. The nightly Linux failure was a stale
test expectation, not a truncated-notice product defect.

## Hosted room independence test lease

The `fork-ci-reliability` identity also covers
`tests/tui_gateway/test_hosted_room_driver_runtime.py::test_waiting_room_does_not_block_an_independent_room`.
It ran the threaded runtime on a 0.4s wall-clock room lease and waited 1.0s for the waiting room's
submit. If starting the task stalls for longer than the lease, the pre-submit renewal finds the
lease expired and fences the attempt, which goes `indeterminate` and is never submitted, so the wait
fails at any length. The test now uses a 30s lease, as `test_authority_loss_stops_terminal_commit`
does, and a 5s submit bound. Product code is unchanged. Other tests in the file still run on the
0.4s lease. Retire when upstream stops this test depending on lease expiry.

## Git fixture isolation

The `fork-ci-reliability` identity also covers the real-Git fixtures in
`tests/hermes_cli/test_worktree_gc.py`, `test_worktree.py`, `test_gitlock.py`,
`test_goal_gates.py`, and `test_update_skip_unchanged_editable_install.py`.
A redirected `HOME` alone does not isolate an explicit `GIT_CONFIG_GLOBAL` or
an inherited XDG config path: signing and lefthook settings can stop fixture
commits before their behavioral assertions run. These fixtures set the global
config to `os.devnull`, disable system config, and redirect XDG config into
`tmp_path` for Git subprocesses and their production-code callers. The canonical
runner retains the CI-provided safe.directory config; changing its global
allowlist would discard that boundary and would not protect direct pytest runs.
Upstream main at `cb3142d3257b15ac42de544bd585793567400d0f` has the same
worktree-GC fixture leak; [upstream contribution #124019](https://github.com/NousResearch/hermes-agent/pull/124019)
uses only the single shared test file. [Fork delivery #173](https://github.com/0xble/hermes-agent/pull/173)
also repairs the four sibling test files that fail under the same poison config.
A poison global config with `commit.gpgsign=true` fails setup before the patch,
and all 95 affected tests pass after it. Retire the fork adaptation when a
released upstream revision provides the same hermetic tests.

## Escalated-kill finalization ownership

The `fork-ci-reliability` identity also covers
`tests/tools/test_kill_verify_tree_death.py::test_escalated_kill_of_sigterm_ignoring_child_reports_killed`.
After SIGKILL, the reader thread can observe exit and claim finalization before
the kill commits. The kill then returns `killed` without waiting for the owner's
receipt IO, by design. The owner moves the session to `_finished` and then sets
`_completion_event`. The test waits on that event before asserting the finished
map and the durable `killed` receipt. A `reader_owns` case forces this interleaving.

## Audio playback isolation

The `fork-ci-reliability` identity also covers test audio isolation. The autouse
`_audio_playback_guard` stubbed only `hermes_cli.voice`, but the streaming TTS
pipeline late-imports `tools.voice_mode.play_audio_file`. On macOS,
`TestStreamTtsToSpeaker::test_none_sentinel_flushes_buffer` synthesized "Hello
world." through keyless Edge TTS and played it with `afplay` on every run. The
guard now also stubs `tools.voice_mode.play_audio_file` and
`_play_int16_via_tempfile`. The sentinel test fakes synthesis and asserts one
playback. Tests that exercise playback with mocked backends opt out through
`@pytest.mark.real_audio_playback`. This adopts upstream
[PR #111089](https://github.com/NousResearch/hermes-agent/pull/111089) by
yanglei070-ux for [issue #88898](https://github.com/NousResearch/hermes-agent/issues/88898).
The adaptation keeps the fork's portable `TestPlayBeep` and Linux-only WSL2
class, and omits upstream opt-out tests the fork already removed. A logging
`afplay` shim on `PATH` recorded one call on the base and none with the patch.
Retire when a released upstream revision carries equivalent guard coverage.

## Desktop handoff fixture teardown

The `fork-ci-reliability` identity covers the sidecar-publication timeout cell in
`tests/scripts/desktop_update/test_handoff_delegate_publication.py`. Releasing
A7 lets the real handoff finish naturally. A later `os.killpg` races that exit:
surviving, reparented helpers cannot prove test ancestry after their leader has
exited, so the live-system guard correctly refuses the group signal. Release A7
and join the handoff under the existing 10-second teardown bound instead. Require
exit code 3 and marker removal as well as the original parked-update and
no-delegate assertions. Product code, the real 10-second lock deadline, and the
live-system guard are unchanged. A Linux probe that lets the leader exit before
group inspection reproduces the old guard refusal. Retire when upstream adopts
cooperative teardown for this cell.

## Linked worktree test venv

The `fork-ci-reliability` identity also covers the canonical runner's venv
probe. `scripts/run_tests.sh` looked only at the checkout's own `.venv`/`venv`
and the release venv, which has no pytest. A linked worktree under
`.worktrees/<name>` therefore exited "no virtualenv with pytest found" unless
the caller exported `HERMES_PYTHON`, and exact-candidate reviewers inspecting
worktrees approved from static reading. The runner now also probes the primary
checkout's `.venv`/`venv`, found through `git rev-parse --git-common-dir`,
after the worktree-local ones. `scripts/ci/tests/test_python_scratch.py`
builds a real linked worktree whose only pytest-capable venv is in the primary
checkout, and fails on the previous probe order. Upstream main (after
`v2026.9.24`) replaces the probe list with per-checkout activation
(`scripts/_activation.sh`, `activate`), which builds a test environment for
each worktree. Retire this probe when the fork adopts a released upstream
runner with that activation.

## Explicit-interpreter dependency paths

The `fork-ci-reliability` identity covers `scripts/run_tests.sh` preserving the
Nix devShell interpreter's inherited `PYTHONPATH` across its `env -i` boundary.
Only the explicit, unactivated `HERMES_PYTHON` lane inherits this path; a normal
checkout activation still starts with an empty extra path. If the live-gateway
pytest guard is installed, append its directory instead of replacing the
interpreter's dependency path. `tests/scripts/test_run_tests_shell.py` runs the
real shell harness with an import available only through that inherited path,
both with and without the guard. Retire this adaptation when the supported Nix
interpreter no longer depends on `PYTHONPATH` for its locked environment.

## Hosted load-progress fixture isolation

The `fork-ci-reliability` identity covers `tests/hermes_cli/test_load_progress.py`.
The tests inject events directly, but `get_loading_progress()` started the real
process-lifetime SSE watcher. With no managed endpoint, its first iteration
cleared the injected snapshot between event application and assertion. Hosted
run 38038101921, job 114172687324, failed with `assert 'm1' in {}`. A per-test
snapshot, disabled watcher startup, and a no-op `_clear_snapshot` (so a watcher
already started by another test in the same process cannot clear it) isolate
this unit boundary; the endpoint ownership and event-consumer assertions remain
unchanged. A forcing probe that
waits for the watcher's first clear failed 200/200 before and passed 200/200
after. Retire this adaptation when upstream isolates these direct-event tests.

## Hosted OpenRouter browser observation

The `fork-ci-reliability` identity also covers the nonce-path HTTP test in
`tests/hermes_cli/test_auth_commands.py`. Hosted run 38039556937, job
114176942229, raised `KeyError: 'genuine_status'`: returning the authorization
code means the callback server has accepted it, not that the browser worker has
published its response status. Join the real client thread with a bounded,
explicit failure before asserting its result, and surface client exceptions in
the test thread. If the loopback call fails, bounded cleanup attaches unfinished
worker and redirect-error diagnostics as notes to that same exception, preserving
its traceback instead of replacing it with an assertion. Both forged-path
rejection and genuine-path success assertions are retained. Delaying the client
after it receives the genuine response caused
188 failures in 200 iterations before and none in 200 afterward. No callback
port, server behavior, timeout policy, retry, or assertion was relaxed. Retire
this adaptation when upstream synchronizes the browser test's result owner.

## Metrics worker phase drain

The `fork-ci-reliability` identity also covers the suite's phase-boundary wait for
the gateway shared-metrics worker. Cron and gateway code hand each metric to one
background thread (`hermes_cli/observability/shared_metrics_gateway.py::_submit`).
That thread's first job lazily imports the metrics runtime, which registers named
loggers. Pytest starts every setup, call and teardown phase with
`catching_logs.__enter__`, and that method iterates the live
`logging.Logger.manager.loggerDict`. A job still running from the previous phase
raised `RuntimeError: dictionary changed size during iteration` at teardown of
`tests/cron/test_warning_execution_outcome.py` (hosted job 114104725116). The
next setup then cascaded into "previous item was not torn down properly". The
loop belongs to pytest, so `tests/conftest.py` drains the worker at the end of
each phase hook. `drain()` no longer starts a worker when none exists. Upstream
main has the same worker and loop. Retire this when upstream drains or joins the
worker in its suite, or when pytest copies `loggerDict` before iterating it.

## Hostile Git file budgets

The hostile Git commit and post-commit suites use bounded test files with at most
two expensive cells each. Shared setup and helpers live in `_hostile_commit.py`,
`_hostile_post.py`, and `_hostile_diagnostics.py`; underscored modules are not extra
runner tasks. Commit cells retain a fresh install per test, since they deliberately
corrupt their checkout. Post-commit cells retain module-scoped worlds within each
bounded file; the SIGKILL and interrupted-tail cells have their own worlds. All
17 original cells, marks, and assertions remain. The 900-second file bounds are
unchanged.

Phase markers identify installation, namespace startup/CLI/teardown, the active
cell, and sandbox mode. Passive watchdogs emit bounded owned-log tails at
180/360/540/720 seconds and Python stacks every 240 seconds, using original stderr
so timeout kills do not discard pytest-captured diagnostics. They never query a
potentially stuck namespace RPC.

A file split is not Linux qualification. Before hosted hostile signal cells run
without bubblewrap, require a verified namespace-containment prerequisite that
restricts enumeration, signaling, and teardown to fixture-owned processes only
in fallback mode, while preserving the full namespace process view under
bubblewrap. Without that prerequisite, keep the draft unqualified and block
hosted proof rather than dispatching unsafe cells or weakening them.

Compare complete test-function ASTs against the exact base (including decorators,
parameters, and assertions), verify that each of the 17 cells is collected once,
and run `scripts/run_tests.sh tests/scripts/test_upgrade_hostile_diagnostics.py`
through the canonical harness. On macOS the hostile cells retain their existing
Linux platform skips; this proves collection, not Linux behavior. Require safe,
exact-head hosted Linux proof before qualifying the regrouping. Retire this
adaptation when the accepted upstream harness independently schedules the cells
within the same finite budget without sacrificing fresh-install isolation.

## Test-Owned Session Provenance

The `fork-ci-reliability` identity also covers process ownership in the live-system
guard. A shell can orphan helpers before Python's first signal, while its owned
session leader remains alive. Live ancestry and a pre-signal descendant snapshot
then miss legitimate members of the group. Require every member's identity as
before, with POSIX session membership as an alternate origin proof only while the
same verified owned session leader is alive. Recheck both process creation times,
SID and PGID, reject members older than the leader, and never override a stale
cached identity. Shared foreign sessions, unverifiable processes and genuinely
unowned groups remain blocked. Previously verified identities continue to cover
leaderless groups without trusting a bare PID or PGID.

On macOS a gateway start bootstraps a transient launchd plist, and launchd, not
the test, then runs the gateway under an osascript wrapper with ppid 1. The
bootstrap argv names only the plist, so the guard reads the plist's
`ProgramArguments`. It applies the same gateway-spawn check to the wrapped shell
command and refuses the bootstrap unless the test is marked
`spawns_gateway_lookalike`. Without this, a cron unit test that reached
`run_canonical_job` leaked a real detached gateway that kept its pytest
`HERMES_HOME` for hours. Retire this when upstream starts gateways without a
launchd job or its own guard inspects launchd payloads.

Run the live-system guard canary, process registry and PTY suites, plus the real
handoff publication fixture. The canary creates an inert orphan before the first
signal and covers stale identities, vanished leaders and changing membership.
Linux handoff behavior requires native Linux evidence, not a macOS platform skip.
Retire this adaptation when the accepted upstream guard proves the same owned
process topologies without allowing signals to unrelated live processes.

## Attachment Probe Runtime Isolation

The `fork-ci-reliability` identity also covers the attachment-handshake probe.
It supplies the test runner's already-required Node.js through `HERMES_NODE`,
resolved with `node -p process.execPath` in the runner's real environment, not
as a PATH shim that depends on version-manager configuration under `HOME`.
It disables lazy installs in its credential-stripped child environment. An
unused bootstrap flag did not prevent a fresh PM runtime and Node installation
inside each isolated home. The genuine-owner control also requires that no
managed tool store was created. Keep the real CLI, HTTP discovery, owner lease,
90-second deadline and live-system guard unchanged. Run the attachment file
on Linux and macOS. Retire this adaptation when upstream's attachment fixture
selects its supplied runtime without provisioning one during the assertion.

## Verification and retirement

The host-installation tripwire also protects the captured account's `.local/bin`
and `Library/LaunchAgents` from Python writes, removals and link publication.
Reads remain available for command and service discovery. Script/installer tests
own a temporary machine home through `HOME`, `Path.home()` and the current-UID
`pwd` lookup, and their ordinary subprocesses inherit that home. Ordinary tests
may opt into the same fixture when a real repair also publishes machine-level
CLI paths, including the doctor stale-iterations repair regression. Other tests
retain stable HOME semantics from upstream commit `ea8adb5e222d`; this is not a
sandbox for native children that discard the fixture environment.

Desktop smoke listener discovery on macOS intersects its existing ownership
candidates with the listening port before opening process descriptors, and skips
the native query when there are no candidates. This keeps unrelated host processes
outside fixture discovery while retaining the OS-listener and provenance checks.

Two disposable regressions were red on `cc277b4e2ffe`: host-installation paths
were mutable, and installer subprocess destinations used the operator's home.
Run `scripts/run_tests.sh tests/hermes_cli/test_real_home_tripwire.py
tests/scripts/test_installer_home_isolation.py` for the boundary, then the full
`tests/scripts` subsystem. Check the doctor opt-in with
`scripts/run_tests.sh tests/hermes_cli/test_doctor.py -k TestDoctorStaleMaxIterationsDrift`.
The Node gate covers `tests-js/scripts/desktop-smoke.test.ts`, including native
host-ledger ownership and candidate-scoped discovery. Related upstream [PR #111453](https://github.com/NousResearch/hermes-agent/pull/111453)
isolates individual host-service leaks, and [PR #76464](https://github.com/NousResearch/hermes-agent/pull/76464)
skips legacy Node link publication during recovery. Both are merged, but neither
replaces this shared write boundary. No new upstream contribution is claimed.
Retire this adaptation when the accepted upstream release protects those
destinations and installer machine homes through equivalent executable coverage.
Rollback removes the added host-directory registry, restores the guard's app-only
write callback, and removes the shared machine-home fixture, its consumers and
regression. Reverting candidate-scoped native discovery restores the prior smoke
helper without changing product runtime.

The qualified checkpoint `ca6782850432927f33df4775cb6dd45bb51460d2`
adds real-process Kanban and tenancy fixtures. Their OS home is separate from
their explicit Hermes home so native service discovery assigns a unique profile
label instead of finding the developer's host-wide default launchd gateway.
The service-ownership guard remains active. The approval-boundary matrix runs
GNU `rm` long flags on Linux, where that syntax is executable, while retaining
the portable destructive-command variants on macOS. These are test-harness
adaptations under `fork-ci-reliability`, not runtime-policy changes.

The classic CLI parity interrupt fixture holds its SSE response after the
`w040` progress witness instead of racing a finite response. Partial-line
streaming mirrors only its last 60 characters into a repainted status row.
A busy runner can miss the marker there and see it only after the completed
reply is committed, making the subsequent Ctrl+C correctly exit an idle CLI.
The held prefix keeps both the witness and running turn available until the
interrupt, without changing the alive, no-final-marker, or interruption-notice
assertions. `test_stream_partial_line_flush.py` covers real loopback SSE with
batched display observation. Retire this fixture adaptation when upstream has
an equally synchronized interrupt scenario. The live-session `w030` fixture has
the same held-response precondition, including a checked progress step before
Ctrl+C. The real-SSE/batched-display regression covers both drivers.

The shared classic CLI driver also masks spinner frames, not just digits, when
waiting for a quiet screen. An active approval or clarify modal changes its
spinner indefinitely even though the actionable UI is ready. Previously each
consumed the full, silently ignored 30-second settle bound. A native macOS
baseline reached `/quit after resume` with 294.3 seconds of successful steps
and then hit the unchanged 300-second file cap before its one-shot/cleanup.
Deadline failures now include the step, pane and gateway log, and stop further
input instead of accumulating later timeouts. A missing composer acknowledgement
never sends Enter. Composer acknowledgement requires a fresh occurrence ending
at the terminal insertion cursor, not adjacency to `❯` or a bare exact line.
After interruption the completion redraw can retain rule/answer chrome before
the typed text (`──/compress` or `As/compress` in hosted failures); neither
changes the input buffer. Cursor coordinates distinguish that buffer from a
suggestion row or auto-suggest suffix, even when either shows the full command.
The existing 10-second deadline and fresh-output requirement remain unchanged.
With that checked readiness condition, idle steps use a
0.5-second quiet period instead of a 2-second timing cushion. All output,
traceback, process and witness assertions remain. Non-TTY output is captured to
temporary files so inherited
output handles cannot hold pipe EOF open after the command exits or is killed.
Command wait and kill/reap waits remain bounded. Linux retains exact `/proc`
process matching, while macOS uses psutil's exact environment match to execute
the same suites natively. `tests/ci/test_classic_tmux_driver.py` covers animated
modals, changing content, failed synchronization and real inherited-output
descendants. It mocks the pane and needs no tmux, so it lives outside
`tests/e2e/core/cli_tmux`, where every suite must call `require_tmux()`.
Retire these driver adaptations when upstream supplies equivalent bounded,
condition-based synchronization and output capture.

Scripted CLI homes also persist `sessions.auto_prune: false`. An undecided
preference lets hosted free-disk pressure introduce a synchronous startup
question once a prior launch has cached its reclaim estimate, before resume
recap or the composer. Runs 41272803389 and 41264196401 captured that offer at
6.7 GB free of 71.6 GB while the unchanged 120-second resume-ready wait expired.
The preference answers unrelated onboarding without enabling deletion or
changing production startup. Keep both home factories decided; preserve every
tmux journey, assertion and deadline. Retire this fixture choice only when the
accepted upstream scripted homes have equivalent startup isolation.
Contract tests: `tests/ci/test_tmux_home_startup_offers.py`.

The TUI gateway drop scenario holds its first provider request until five
heartbeat RPCs have actually completed while that request is in flight. A
legal slow first RPC otherwise consumes most of a short failed turn, so elapsed
time cannot establish the sampler's count. The provider emits the partial SSE
immediately and sends empty content chunks during observation, keeping each
read/stale gap short without changing either timeout. Only then does it close
without a finish chunk. The first marked request must have served that drop to
an open peer, with no retry before release. The turn's original deadline includes observation,
and all heartbeat latency, terminal, retry-bound, history, reaping and subsequent
prompt assertions remain. Each parallel scenario owns its provider and barrier.
Retire this synchronization when upstream supplies equivalent observation-driven
fault injection.

The PM wheelhouse fixture uses the four unmodified universal wheels vendored in
`tests/pm/fixtures/runtime-wheelhouse`, not live PyPI or a host cache. It checks
the selected wheels' hashes against the current `pm/uv.lock` before copying them
into the isolated wheelhouse, and requires the fixture archives to match that
selection exactly. Missing fixtures name their lock entry. Keep the fixtures
and lock together when updating PM. The offline sealing, relocation and missing-locked-wheel rejection checks are
unchanged. Retire the vendored source if upstream provides an equally hermetic
real-wheel fixture.

Run `bin/ci` and `git diff --check`. Record the exact candidate, environment,
completed lanes and failures. Focused regression success never closes a
complete-suite gap or proves an installed runtime.
Retire fixture adaptations when the accepted release tests already cover the maintained
behavior. Retire superseded hosted orchestration after its replacement qualifies.

## API admission thread-affinity proof

The API held-writer test measures the actual blocking write's thread, not the
maximum gap between owner-loop ticks. The old 0.5-second tick budget included
unrelated callbacks and shared-runner descheduling: injecting one unrelated
0.6-second callback reproduced the failure with the already off-loop admission
driver unchanged (`gateway/session_api.py::run_steps_off_loop` and
`gateway/session_runtime_workers.py::tracked_write`). The production off-loop
fix originated in upstream commit `47b24028dd8`.

For Chat Completions, Responses and Runs, the test guards the real
`SessionDB._execute_write` against the owner thread and observes a real SQLite
busy retry while another connection retains `BEGIN IMMEDIATE`. An event must
reach the owner loop while the request remains pending; only then does the test
release the writer and require the original successful HTTP status. The event
and request watchdogs bound deadlocks, not admission latency. No production
path, skip, timeout or performance threshold is relaxed.

Contract tests: `tests/gateway/test_api_admission_off_loop.py`.

Retire this `fork-ci-reliability` adaptation when the accepted upstream test
uses equivalent causal thread-affinity and real-contention evidence rather
than a subsecond wall-clock scheduling budget.

## Portable source gate migration

The `fork-ci-reliability` implementation now has a repository-owned `bin/ci`
entrypoint. See [portable-ci.md](portable-ci.md) for invocation, exact tool pins,
worktree isolation, complete allocation of the 36 workflows, and residual native
OS/integration/release lanes. The candidate removes hosted orchestration while
remote enforcement remains until replacement qualification and cutover. A partial
lane or a Linux pass cannot establish all-platform coverage.

## Trailing-amp reader home isolation

The `fork-ci-reliability` identity covers the real-process tests in
`tests/tools/test_terminal_trailing_amp_auto_background.py`. Their reader threads
can finish after a later test changes process-global `HERMES_HOME`.
`_track_started` already copies the producer's context, but an environment-only
home has no context-local binding to copy. A delayed `_publish_finished` can then
write `processes.json` into a later test's home despite neither
acquiring an environment nor spawning a process there. Hosted run 41755656382,
attempt 1, exposed this race.

A module-local autouse fixture binds the existing temporary home with
`set_hermes_home_override` as well as `HERMES_HOME`, so real reader callbacks keep
their producer's home. An event-held real reader completion deterministically
crosses a subsequent home change and must checkpoint only in its original home.
Production behavior, timeouts, retries and checkpoint persistence stay unchanged.
Upstream guidance was checked at `29a61cb7ab509cda0c376bf3860edb87210b0755`;
[merged PR #140317](https://github.com/NousResearch/hermes-agent/pull/140317)
is related origin, not a fix for callback test isolation. Retire this adaptation
when released upstream binds these real-process tests to fixture-owned homes.

Contract tests: `tests/tools/test_terminal_trailing_amp_auto_background.py`

## Attached native-kill readiness probe

The `fork-ci-reliability` identity covers the attached-job readiness probe in
`tests/tools/test_process_registry_attached_boundary.py`. Login-shell startup
can leave a child in a psutil snapshot that is reaped before its name is read.
Only `NoSuchProcess` and `ZombieProcess` mean that candidate is gone; continue
looking for a real `sleep` before timing the native kill. Access and other probe
errors still fail. The killed-status, sub-0.5-second kill, and no-exit-receipt
assertions are unchanged. Deterministic vanished-child probes require both a
negative result without a sleeper and a positive result after a vanished child.
This is independent of the broader teardown-helper change in fork PR #1120.
Retire when released upstream carries equivalent race-safe readiness probing;
roll back the commit carrying `Fork-Patch: fork-ci-reliability` for this probe.

Contract tests: `tests/tools/test_process_registry_attached_boundary.py`

## Host terminal paste cancellation

The `fork-ci-reliability` identity covers the host terminal's real-PTY cancellation
observation in `tests/hermes_cli/test_host_terminal_viewer_ownership.py`.
The wait-for-room hook proves that a paste hit backpressure. It cannot prove
where cancellation lands: Linux may make the master writable again before the
tab's close is processed, so the write resumes and cancellation reaches its
worker-thread await instead. Observe `CancelledError` leaving `bridge.write`,
while preserving every live-shell, detach, registry and retention assertion.
Production still delivers already-received input until backpressure after close.

This adopts upstream [PR #145620](https://github.com/NousResearch/hermes-agent/pull/145620),
commit `bcc5e486cf60a6dad7345d0fb8ed26def261e034`, with contributor authorship
preserved. The fork's hosted run `42444478246` failed the narrower observation.
On the unchanged base, Linux CPython 3.14.7 reproduced it in 1/200 runs under
24 `yes` workers. An event-controlled first-wait drain reproduced it in 200/200
runs while the outer write was cancelled and the shell stayed alive and detached.
Retire this adaptation when the maintained release includes the upstream fix.
Rollback reverts this fixture change, with no runtime or stored-state migration.

Contract tests: `tests/hermes_cli/test_host_terminal_viewer_ownership.py`

## Webapp sign-out navigation

The `fork-ci-reliability` identity covers the gated sign-out journey in
`apps/desktop/e2e/core/webapp-gateway-attach.spec.ts`. After sign-out, the browser
transport navigates to `/login` when an authenticated request is refused. Observe
that navigation instead of issuing a competing reload, which can address a
Chromium target during detachment. Keep the socket-closure, command-summary,
API-401, login-URL, hidden-composer and successful-re-sign-in assertions.

Nightly run `42450734092`, job `128639191910`, failed at the competing reload
with `Page.reload: Not attached to an active page`. Its retained trace contains
only test-runner events, so it cannot establish the browser's navigation timing.
A Linux Chromium probe of the unchanged journey confirmed script-initiated
`/login` navigation after sign-out and successful re-sign-in. No renderer change
is needed. Retire this adaptation when upstream observes the same navigation
contract. Rollback reverts the test change without altering runtime state.

## Descendant reap races in test probes

Test liveness and teardown probes share `tests.waiting.process_alive` (PID or
retained Process), `kill_if_alive`, `terminate_if_alive`, `process_children`,
`process_name`, and `process_cmdline`.
A descendant can exit between any two psutil reads; NoSuchProcess and
ZombieProcess mean gone, not a test failure. Recorded creation times and retained
Process handles preserve identity checks. AccessDenied and live-system guard
refusals remain errors, never evidence of exit. The helper design extends the
four-file upstream proposal [#146926](https://github.com/NousResearch/hermes-agent/pull/146926)
(`055dd8c4914f943899bf0229735fba991a440765`) across the test suite, including the
LSP cancellation wait. Runtime liveness checks under `gateway/` and `tools/`
already catch these exceptions; no product behavior is changed.

The deterministic regression exercises both reap errors from Process.status()
after is_running() returns true. process_alive never calls pid_exists. The fresh
serve subreaper inlines its psutil probes to avoid importing tests, which exports
HERMES_TEST_ISOLATION, and checks that the serve child does not inherit that marker.
Retire this adaptation once an accepted upstream release
provides equivalent race-safe helpers and all converted probes. Roll back the
commits carrying `Fork-Patch: fork-ci-reliability` for this change together.

Contract tests: `tests/test_process_liveness.py`, `tests/gateway/test_managed_worker_launch.py`, `tests/agent/lsp/test_client_e2e.py`

## Release-sync scope

A release sync merges thousands of upstream commits. Fork policy checks classify
fork work only, so contributor attribution (`scripts/ci/portable.py`), catalog
admission (`scripts/ci/check_plugin_admission.py`) and the trailer check
(`scripts/check_fork_patches.py`) exclude history reachable from the accepted
release baseline in `MAINTENANCE.md`, read by `scripts/ci/release_baseline.py`. A
catalog entry is skipped only when byte-identical to that release; a fork edit is
still admitted. Without this the v2026.9.24 gate failed on upstream contributors
unmapped in the fork, and on an upstream catalog pin whose repository is gone.

The same sync exposed an upstream desktop build bug: `xcrun` honors an inherited
`SDKROOT` and exits 72 on a stale one even when `-isysroot` names a valid SDK, so
`macos-sysroot-native.test.mjs` failed on its stale-SDKROOT rung. The helper
builds now pass `xcrunEnv()`, which drops `SDKROOT` after the resolver has chosen
the SDK. Offer this upstream; drop the patch once upstream carries an equivalent.

## Tenancy teardown environment race

The `fork-ci-reliability` identity covers permission races in the routing case
teardown helper. Hosted run
https://github.com/0xble/hermes-agent/actions/runs/42655586734, shard 8/10, failed in
`fallback_named_after_401` when the environment recheck before termination raised
`psutil.AccessDenied`. Both termination and kill now share the ownership check.
After a permission failure, a fresh status read treats a vanished process or
zombie as stopped. A still-live or unreadable process stays in the bounded wait
without receiving a signal whose ownership cannot be proved. The discovery scan
still skips inaccessible environments. The containment assertion and final
case-owned survivor verification remain mandatory.

Contract tests: `tests/e2e/core/tenancy/test_routing_process_races.py`, `tests/e2e/core/tenancy/test_routing_process_cleanup.py`,
  `tests/acp_adapter/test_cold_catalog_socket.py`, `tests/acp_adapter/test_cold_catalog_warming.py`, `tests/acp_adapter/test_gateway_catalog_offline.py`, `tests/e2e/core/cli_tmux/test_composer_readiness.py`, `tests/hermes_cli/test_picker_registry_read_scope.py`.

This extends the fork-local `routing-test-process-cleanup` harness, with no product
runtime change. Retire when the accepted upstream case teardown handles the same
race without weakening ownership or survivor checks. Rollback reverts this helper
and its regression, with no runtime or stored-state migration.

The same identity owns the TUI routing helper's close path: it kills the exact
test-owned stdio process instead of signalling a detached process group after the
group leader has exited. The compute-host child owns its own parent-guard shutdown,
and case-owned detached gateway cleanup remains with the dedicated routing-process
regression, which carries the explicit reparented-daemon survivor proof.

It also owns the cold dashboard/session-listener test harness boundary: child
commands use the checkout interpreter's tool path and a temporary cwd, while the
listener test's HTTP client leaves the dashboard's documented lazy import to the
outer bounded probe rather than imposing a second cold-import deadline.

The SSH connection tests use the same reliability identity. Their simulated remote
shells now run with the checkout interpreter's bin directory first and with the
fixture home as cwd, so a developer `mise` shim or repository-relative path cannot
change the command's behavior. The leaked `default/`, `fixture/`, and `owned/`
directories came from the child Hermes config path, `ensure_hermes_home()` through
`initialize_home()`, materializing a relative `HERMES_HOME` in the checkout. The
fixture now keeps that home inside `tmp_path` and preserves the existing ownership
assertions.

## Classic command output synchronization

The classic PTY harness shares its existing 45-second screen poll between
`send()` and assertions for separately painted output. Bare `/title` prints
`Session ID:` before reading the session and painting `Title:`. Seeing the ID
does not prove the title line is visible. The title and retry assertions wait
for their own text without changing deadlines, command completion markers, or
the requirement to observe a new occurrence of a command acknowledgement.

`tests/hermes_cli/test_gateway_chat_title_repaint.py` holds the real CLI's
title paint behind a FIFO until the harness captures an incomplete frame.
It fails with the original immediate assertion and passes with the shared
screen wait. No runtime behavior changes. Retire this synchronization only
when the renderer supplies an atomic command-output completion boundary.

The platform-command capture helper joins the adapter's admitted session task
before returning its send mock. The inherited 40-poll window could return with
no send while an executor-backed `/stop` handler was still running. Both upstream
v0.23.0 and fork main retain that window, and their unheld command suites pass.
An event-held `/stop` with accelerated polling reproduces the same missing-send
assertion on Telegram, Discord and Slack. Joining the task preserves the real
command dispatch, response assertions and cleanup without a larger timeout.
Retire this `fork-ci-reliability` adaptation when upstream captures command
completion through an equivalent causal boundary.

Contract tests: `tests/e2e/test_platform_commands.py::TestSlashCommands::test_leading_space_stop_waits_for_dispatch`.

## Pinned tool archive caches

`.github/actions/cache-pinned-tool` restores exact SHA-pinned `actions/cache`
entries, runs the installer's unconditional SHA-256 verifier, and saves verified
archives immediately. A later failing check does not discard a successful
download. No restore prefixes permit a different pin to satisfy the key.
Keys include source, runner OS and architecture, archive architecture, tool,
pinned version, and the full expected SHA-256. Cold or evicted caches still
require the origin. Warm caches remove release-origin requests for these inputs.

`.github/actions/cache-linux-tools` applies that mechanism to all 7 components
in `ci/linux-artifacts.json` for both Linux jobs in `gate.yml` and `nightly.yml`.
The installer verifies restored bytes again before extraction or execution.
Retries, extraction validation, checks and qualification semantics are unchanged.
The image-build caller in `ci/Dockerfile` retains its existing layer cache.

The independent `setup-uv` callers in native nightly, Desktop core E2E, and live
providers use the same archive transport. After verification,
`scripts/ci/pinned_tools.py` seeds the exact `@actions/tool-cache` layout.
The unchanged `setup-uv` action finds that tool locally and keeps its normal
outputs, PATH, and dependency-cache behavior. `ci/uv-artifacts.json` pins the
[uv 0.12.13 release asset digests](https://api.github.com/repos/astral-sh/uv/releases/tags/0.12.13).
The pinned setup-uv revision's built-in table has no 0.12.13 checksums, so this
adds explicit verification. PM tools retain their existing SHA-verified archive
store and tree-digest checks through `setup-pm`. Runtime installers (`rustup`,
`uv python`, setup-node/setup-python) and npm/Cargo registry downloads retain
their own verification and cache policies.

Installer tests cover misses, offline hits, corrupt bytes, retries and checksum
failure before installation. uv seeding tests cover tar/zip, refreshing installed
bytes from verified archives, and refusing corruption. The first PR workflow run
exercises the new namespace's miss/save path. Rerun the same head for hosted
restore/hit qualification. PR caches are scoped to the PR merge ref and cannot
warm main's nightly. The first main nightly seeds its own entries.

Rollback by reverting this cache change. Retire it when the owning CI bootstrap
provides equivalent pinned, verified, outage-independent warm archive inputs.

## Owner-loop stall probes

The `fork-ci-reliability` identity covers how owner-loop stall tests decide a stall.
Tick lag against a wall-clock bound failed hosted batches with nothing blocked, and
could miss a real stall: the ticker records a gap only when it runs again, and a test
could cancel it first. The claim-read test's 4.03 s failure in Mergify run 47204482393
was a real on-loop read hidden that way. The claim's `session.info` publication reads
pending rows on the loop on purpose (`KEPT_ON_LOOP` in `tests/gateway/test_sessiondb_loop_guard.py`),
so that test now slows only the head-selection reads it covers.

`tests/loop_progress.LoopProgressProbe` runs inside the slowed call. A call on the
loop thread fails at once. An off-loop call holds its worker until the loop runs
callbacks it scheduled through `call_soon_threadsafe`, so a loop blocked behind the
call fails after its patience and a merely slow runner passes. Held-writer tests
put it on `StoreHolder._execute_write` (`slow_writes`) and wait for a measured write
instead of sleeping a fixed stall window. The thread-tracker test decides by
ordering: the worker in the rename waits for the loop's membership check. No
production behavior changes. Do not convert a probe back to a tick bound or widen
one to pass.

Retire this when upstream adopts an equivalent progress-based probe for these tests.
Roll back the commits carrying `Fork-Patch: fork-ci-reliability` for this change.

Contract tests: `tests/gateway/test_owner_loop_claim_read.py`, `tests/gateway/test_owner_loop_cron_polling.py`, `tests/gateway/test_slack_thread_watermark_off_loop.py`, `tests/gateway/test_session_mutation_model_busy.py`, `tests/gateway/test_completion_delivery.py`, `tests/gateway/test_claim_reopen_off_loop.py`, `tests/gateway/test_mutation_prepare_off_loop.py`, `tests/gateway/test_owner_loop_writes_a2a_hosted_create.py`, `tests/gateway/test_owner_loop_writes_bot_chat_create.py`, `tests/gateway/test_owner_loop_writes_cron_create.py`, `tests/gateway/test_ingress_admission_off_loop.py`, `tests/gateway/test_session_bot_retry.py`, `tests/gateway/test_thread_tracker_mark_off_loop.py`

## Windows holder pid and preflight venv write volume

The `fork-ci-reliability` identity covers two test adaptations behind nightly
failures that began after `99df548c80d` enabled the reply-anchor holder test on
Windows (hosted jobs 153181543031, 154070327042, 153181543029, 154070327106).

`tests/persistence_sqlite/core/test_reply_anchor_index.py` expected the offline-build refusal
to name `Popen.pid`. On Windows a venv `python.exe` is a launcher that starts the
real interpreter as a child, and the refusal correctly names that child, the
process that holds `state.db`. The holder now prints `os.getpid()` and the refusal
must name exactly that pid. A launcher-wrapped control reproduces the hosted
mismatch with the old assertion and passes with the new one. The refusal,
timeout-interrupt and offline-build assertions are unchanged, and no product
holder scan changes.

`tests/hermes_cli/test_release_extras_preflight.py` builds about 125 venvs. With
`EnvBuilder` defaults each copies the interpreter, about 9.5 GB of writes per run
on macOS, against about 2 MB with symlinks. In nightly shard 2 every file that
overlapped it ran 4 to 28 times slower, and the shared-metrics flush worker in
`tests/hermes_cli/test_relay_shared_metrics_runtime.py` missed its 10 s join
deadline. The likely cause is write contention starving neighbouring SQLite
commits. POSIX venvs now symlink the interpreter, while Windows keeps its
launcher. The join deadline and its assertion are unchanged. Do not raise that
deadline to pass.

Retire the holder adaptation if the test stops running through a venv launcher.
Revisit the venv setting if this file stops building real environments. Roll back
the commits carrying `Fork-Patch: fork-ci-reliability` for this change together.

Contract tests: `tests/persistence_sqlite/core/test_reply_anchor_index.py`, `tests/hermes_cli/test_release_extras_preflight.py`
