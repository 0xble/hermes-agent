# Telegram delivery: flood recovery, split sends, and emphasis

Load this unit when changing Telegram send, edit, or typing paths, the delivery ledger,
flood handling, or legacy-emphasis rendering. Rich rendering modes and paragraph spacing
are owned by [Telegram rendering](telegram-rendering.md).

## Required behavior

- Telegram shares a flood window per chat for text, edits, typing, uploads,
  drafts, controls and deletion. A refused draft skips the frame. The next
  frame or final can replace it. A rich 429 must never cause a plain retry.
- Single deletes wait or defer. A caller that requires confirmed deletion
  keeps ownership until success. Controls and batch deletes check the window
  under the send lock. A failed batch keeps its IDs for cleanup.
- Keep the server deadline across adapter replacement and gateway restart.
  Split sends resume after a refusal. A partially delivered answer must not
  trigger another copy. Media attachments have no durable redelivery queue.
- Nested and multiline legacy emphasis is preserved.
- Synthetic gateway event IDs may identify notifications but never become Telegram reply
  anchors. Numeric Telegram message IDs still anchor ordinary DM-topic replies.

## Reply anchor lookup on existing stores

`SessionDB.reply_anchor_binding` needs `idx_messages_reply_anchor` to prove
which receipt an anchor names without scanning history. Without the index it
logs a warning naming the database path and the build command below, and returns
no binding. A writable open creates the index for an empty store or a message
rowid range spanning at most 2,000 slots. On a larger store it logs the same
warning and leaves the index for an offline build.

The binding rules live in `gateway.reply_anchor.bind_reply_anchor`, shared by
every storage reader. A binding needs an active, non-summary assistant row with
a decimal Telegram message ID, a string Telegram chat ID, and an existing
`telegram` session whose `chat_id` is unset or equal. Any malformed or foreign
candidate denies. Copies of 1 receipt bind only along 1 compression chain, and
the newest segment's copy wins because that is the row the conversation shows.
A copy in a reset, branch or other sibling conversation denies.

For larger stores, stop every holder of the database (gateway, desktop app,
dashboard, cron and any reader) and run this once per database from the
release checkout with its Python interpreter and the absolute database path:

```sh
python -c 'from pathlib import Path; import sys; from hermes_state_schema import build_reply_anchor_index; build_reply_anchor_index(Path(sys.argv[1]))' /absolute/path/to/state.db
```

The helper refuses while any process, this one included, holds the database
or its `-wal`/`-shm` sidecars, or when it cannot inspect them, and names the
holders. SQLite then holds the writer lock for 1 pass over `messages`, checked
against a 600-second budget every 1,000 SQLite instructions. Pass
`budget_seconds=` to fit the downtime window. An interrupted build leaves no
partial index, so retry offline after resolving the cause. Rollback needs no
schema change: older releases ignore the index. Verify a known binding through
a read-only `SessionDB` before restarting holders. SQLite maintains the index on
later writes, including compaction.

## Root fallback is not topic recovery

Fork patch identity: `telegram-delivery`.
Contract tests: `tests/gateway/test_telegram_thread_fallback.py`.

The 2026-11-09 investigation of https://github.com/NousResearch/hermes-agent/issues/152148 found that this fork's text retry ladder already returned `raw_response.thread_fallback`, and `cron/scheduler_delivery.py` already read it. The delivery-obligation finalizer, cancellation settlement, and recovered-obligation replay discarded it: `mark_delivered` unconditionally cleared `last_error`. Media anchor retries and control sends also removed routing without carrying the distinction into their results. Upstream `telegram_dm_topic_send.py` owns route classification. The adapter carries the fork fallback receipt into delivery settlement.

Successful root fallbacks retain `success=True` and report `thread_fallback=True` with `requested_thread_id`. Delivery obligations retain `state=delivered`, their requested `thread_id`, and their existing attempt count, with `last_error=thread_fallback_root`. This records receipt without claiming topic recovery or scheduling duplicate delivery. Anchored and newly created topic text sends retain their existing fail-closed contract, and so does recovered-obligation replay (`gateway/delivery_recovery.py::_recovered_reply_route`): recovered text and copy parts go only to their original topic and fail rather than land in the DM root. Each fallback logs a content-free WARNING naming the requested thread. Per-send context keeps media albums and control results honest without leaking a fallback into a later or concurrent send.

The regression uses the fake Telegram transport and an explicitly selected temporary ledger database. It covers normal, cancellation, and recovered-obligation settlement, successful in-topic sends, native media, albums, and controls. No live Telegram call or live state database is needed. Retire when upstream carries equivalent result propagation and settlement. Roll back this logical change without a schema or data migration.

## Copy Block Delivery

Canonical FIFO replies (`gateway/session_ingress.py::deliver_response`) send extracted
copy bodies through the same `_send_copy_blocks` entry point as ordinary and streamed
finals. Text delivery must keep the crash marker while copy bodies or attachments remain
owed. Pass thread routing, ephemeral TTL, and delivery accounting through that handoff.
The shared implementation lives in `gateway/platforms/base_copy_delivery.py` so the
already oversized adapter base does not grow.

In the 2026-10-29 incident a reply of prose plus 1 top-level copy body opening with an
@mention lost its copy body: FIFO delivery omitted the block sender entirely, so neither an
attempted send nor a failed delivery existed to log or recover. `tests/gateway/test_copy_blocks.py::test_fifo_delivery_sends_exact_incident_copy_block`
reproduces that omission through real extraction and delivery with a fake transport.
The returned-failure and raised-exception cases of
`test_copy_send_failure_logs_session_count_and_notifies` require an ERROR containing
the session and unsent/total count plus a visible incomplete-reply notice. Notice
failures also log at ERROR. Existing ledger ordering and ambiguity rules still own
recovery, so the notice never resends the failed body under a different payload.

This repair belongs to `telegram-delivery`. Retire it when released upstream provides
the same FIFO copy handoff and shared failure visibility. Roll back the commit carrying
that repair without changing persisted replies or delivery rows.

## Literal inline copy context

Patch identity: `telegram-inline-copy-quotes` (fork-authored). Preserve the existing
separate-copy ledger identity, byte-exact bodies, ordered refusals and TTS exclusion
while adding inline literal context. Display-only sentinels distinguish an inline
main-reply ledger row from a raw-wrapped separate-copy row; replay must never promote
the former into additional copy sends, or give the latter an extra inline message.
No schema migration is involved. A downgrade should drain pending display-sentinel
reply rows before reverting, because older renderers do not understand them.

Rich-eligible copy-bearing replies retain native footnotes, details and tables on
sends, rich drafts and final edits. Copy bodies are protected before all rich
normalization and restored as HTML-escaped literal `<blockquote>` content, with
`expandable` after six lines. Telegram's Rich Markdown does not parse Markdown
inside HTML blockquotes; HTML escaping prevents tags/entities in the body from
becoming markup. Literal details/math inside copy text cannot trigger the rich
crash-shape guard; actual prose retains that guard and the CJK safety check.
Rich-disabled, over-cap and unsupported-rich replies retain the MarkdownV2 quote
fallback. Fences inside a body remain literal text, not nested pre entities.
Large legacy bodies may create extra main-reply overflow messages; all use
existing admission, pacing, flood and ambiguity handling, without a new producer
or retry loop. The shared source chunk budget counts quote-line prefixes as
well as MarkdownV2 escaping, including CR/CRLF bodies, so short source lines
cannot overflow a legacy send or streamed preview after encoding.

Media captions render display-only sentinels to marker-free inline text before
plain-caption truncation. Voice captions still try formatted quotes first; both
over-cap and rejected-entity fallbacks use the same caption boundary as audio,
documents, photos, video, animation and albums. Auto-TTS speech excludes the copy
body independently of its visible caption. `tests/gateway/test_telegram_copy_captions.py`
covers real extraction, synthesis dispatch and caption transport with fake media.

Source: `gateway/copy_blocks.py`, stream filtering/fence/overflow owners, extraction,
reconcile and recovery, and `plugins/platforms/telegram/copy_quotes.py`. Proof:
`tests/gateway/test_copy_inline_quotes.py` and `test_copy_quote_wire.py` plus
copy/stream/ledger regressions. Wire coverage includes interim/final edits,
rich-enabled drafts, overflow continuations, parse fallbacks and ledger replay.
`tests/gateway/test_telegram_rich_copy_quotes.py` additionally drives raw and
stream-display content through rich sends/drafts/final edits (including copies
inside details), preserves surrounding rich constructs and literal bodies, and
covers rich-to-legacy rejection plus escaped-payload size limits and exact plain
copies. This rich follow-up inspected upstream guidance at
`8bee456a5a161010bd08b49095c5f3b86cca48ad` and the existing rich renderer/tests;
upstream quote PRs concern general Markdown syntax, not this paired copy feature.
The implementation extends the existing adapter owner without dependencies.
Upstream inspected at `a5f20c5c04d52dd92a55c01e58dcc004896b52c2`; open PRs
[#89997](https://github.com/NousResearch/hermes-agent/pull/89997) and
[#145608](https://github.com/NousResearch/hermes-agent/pull/145608) concern generic
expandable-quote syntax, not this fork's paired inline/plain copy contract. No
released equivalent was found. Retire only when the paired delivery and literal
body tests pass on an accepted upstream release. Roll back this logical patch
with its hint and regenerated prompt fixtures, after handling pending rows above.

## Cancelled Final Settlement

A captured successful final stays delivered when its turn is cancelled. A cancelled
refusal or an interrupted transport stays attempting for the existing ambiguous-send
recovery, without running refusal callbacks or submitting a failure write first.
Cancellation is delivered at a real suspension, not at a coroutine return. The send
wrapper therefore settles a known success synchronously, then returns through
`records_delivery` so the captured result is counted exactly once. After resetting
the settlement ContextVar, `send_final_ledgered` yields through `asyncio.sleep(0)`
only when cancellation is pending, before refusal callbacks or failure finalization.

This repairs the fork-local settlement introduced by #704. Current upstream guidance
was checked at `dd5bc7ee13f12c6fbf70ca47d05135f63e76258a`. Related upstream
[#107135](https://github.com/NousResearch/hermes-agent/pull/107135) owns replay
claim/send/refund cancellation, and
[#105810](https://github.com/NousResearch/hermes-agent/pull/105810) owns polling
recovery, not this final-producer checkpoint. Reuse the existing ContextVar and
ledger state machine rather than importing another recovery lifecycle.

`test_cancel_after_captured_send_preserves_accounting_and_settlement` forces a real worker
to finish before cancellation is delivered and drains that worker before observing
the row. Both captured success and refusal count exactly 1 delivery metric. The test
also proves no failure writer or non-suspending refusal callback ran.
The adjacent success, interrupted-send and concurrent-obligation tests retain their
contracts. Retire this adaptation when released upstream provides equivalent
final-producer cancellation ordering. Roll back only this checkpoint and its test
adaptation, without rewriting ledger rows.

## 2026-09-28 rich egress flood incident: independent diagnosis

At 21:30 PDT the live Telegram API returned a roughly five-hour `RetryAfter` while inbound
events and response generation continued. The rich final-send route returns a transient
`SendResult` carrying that wait but never arms the adapter's shared per-chat flood window.
Repeated rich sends therefore make more API calls during the known penalty. The existing
window also caps enforcement at 300 seconds and exists only in memory, so other routes
would resume too early or immediately after a gateway restart. The exact request that
first crossed Telegram's quota is not established by the logs.

**Patch boundary:** A structured flood refusal from rich send, rich edit, typing,
legacy final edit, or overflow continuation must arm the same per-chat window as
legacy sends, drafts, and media. No formatting fallback may spend another request
inside a known penalty. The guard must enforce
the complete server deadline across adapter replacement and gateway restart. A refusal
must return `flood_control:<remaining seconds>` so the delivery ledger defers final
reply recovery. Read timeouts and ambiguous network failures retain the no-resend rule.
An accepted rich send must never trigger a legacy fallback.

**Alternatives:** Reducing progress output lowers load but cannot enforce a published
deadline. Falling back to MarkdownV2 immediately after a 429 spends another request
inside the penalty. Keeping only an in-memory cooldown still loses the deadline on
restart. A new generic retry framework is unnecessary for this adapter-owned contract.
The narrow solution is a durable, profile-scoped deadline and reuse of the existing
fail-closed result across every guarded egress path.

**Upstream comparison (2026-09-28):** [#46762](https://github.com/NousResearch/hermes-agent/issues/46762)
reported the rich-send retry gap and is closed. [PR #47307](https://github.com/NousResearch/hermes-agent/pull/47307)
is open and proposes immediate Markdown fallback after a rich 429. That addresses a
rendering symptom but conflicts with the server's multi-hour wait in this incident.
[#107612](https://github.com/NousResearch/hermes-agent/issues/107612) tracks the wider
outbound budget gap and remains open. No released equivalent to this full-deadline,
restart-surviving guard was found in the inspected current fork/upstream paths.

**Regression:** A rich 429 with a long wait must prevent another rich or plain send,
including from a newly constructed adapter using the same profile; an unrelated chat
must remain usable, and a completed deadline must expire. Failed rich edits must
enforce the same window. No extra Bot API call is necessary. Telegram may
also limit a whole bot. The observed evidence supports a per-chat guard.

**Patch identity:** `telegram-retry-after-egress`. The native
`plugins/platforms/telegram/telegram_flood_cooldown.py` saves per-chat
deadlines in the profile's `telegram_flood_cooldown_<bot-id>.json` and drains
pending writes on disconnect. A failed write leaves only the in-process wait.
The gateway warning includes the deadline so the existing flood monitor can
route an alert before that write completes. The released 300-second clamp
undercuts measured multi-hour refusals. Respect
waits up to 24 hours, keep the later deadline for overlapping refusals and
use the native short clamp for implausible dates restored from disk.
Compare [upstream PR 125839](https://github.com/NousResearch/hermes-agent/pull/125839).
Retire this change when a release passes `test_telegram_flood_coherence.py`,
`test_telegram_flood_cooldown_restart.py` and the split-send and media cases.
Check for outstanding waits before switching between releases that read
different stores. Preserve the older profile database for rollback.

## Rate Boundary

**Patch identity:** `telegram-chat-budget` (re-expresses archived-fork HERMES-137, HERMES-084,
the HERMES-004 coverage gaps and HERMES-005's producer rule on this fork's adapter).

**Incident (2026-10-04).** The personal DM took a 5464s ban at 01:10 and a 24237s ban at
20:14:48 (an `editMessageText` refused through `flood_guard`, which recorded the deadline
without logging it). The chat carried ~28-56 concurrent topic sessions a day, double the
prior days. The old limiters were a 1.0s send+interim-edit slot (60/min, the whole private
ceiling by itself) beside one 2.0s typing loop per active session (30/min each, skipped only
while a send held the lock), with final edits, drafts, deletions, topic edits and reactions
unmetered. With 5-10 concurrent turns the typing loops alone could reach 150-300/min
(estimate from turn durations: successes log only at debug).

**Independent hypothesis (frozen before upstream search).** Every Bot API call to a chat
spends one Telegram allowance, but the fork metered a subset with a limiter sized at the full
ceiling. Fan-out multiplies the unmetered per-session typing loops. The correction belongs at
the one point every request crosses, PTB's request layer (`ExtBot._do_post` passes every
endpoint except `getUpdates`, raw `do_api_request` included, through `rate_limiter`), with one
per-chat clock sized below the class ceiling and cosmetic traffic shed rather than queued.
Weaker alternatives: per-path throttles (the sum stays unbounded, the original defect); PTB's
`AIORateLimiter` (queues instead of shedding, needs `aiolimiter`, and has no notion of
superseded previews or the durable deadline); config changes such as disabling typing or
progress (degrade the product without bounding the sum).

**Current behavior.** Use the native shared chat slot for sends and edits,
the native draft allowance and the native flood window for drafts and deletes.
The personal profile disables typing while leaving visible tool progress and
cleanup enabled. No daily counter, volume-based shedding, delayed typing re-arm
or extra Bot API rate limiter runs in the adapter. Standalone senders do not
share the in-process slot. Keep the gateway's delivery ledger for final replies
and the bounded retry for short refusals.

**Proof.** `tests/gateway/test_telegram_chat_outbound_budget.py` exercises
concurrent topics in one chat at scaled and normal rates using a fake transport. It checks
progress and separate replies, cleanup batching and refusal.
`tests/gateway/test_telegram_shared_outbound_budget.py` covers the shared
slot. Check the private chat separately after activation. Reintroduce a
narrower guard only if observed traffic demonstrates a gap.

## Deferred Outbound-Class Isolation

**Patch identity:** `telegram-outbound-class`. Durable outbox rows record
their outbound class. Replay restores that class even if a notice or progress
send scheduled the sweep. Legacy rows default to final unless interim metadata
identifies progress. See `gateway/outbox.py` and
`tests/gateway/test_outbox_coalesced_sweep.py`.
Retire when the durable delivery owner records and restores outbound classes through an equivalent
released upstream mechanism.

## Provenance and patches

- Fork patch identities: `slice-10-flood-coherence`, `slice-10-telegram-delivery`,
  `slice-10-telegram-delivery-followup`, `slice-10-delivery-ledger`,
  `slice-11-telegram-emphasis`, `telegram-delivery` (synthetic reply-anchor guard).
- Adopted upstream commits: split-send recovery `595f3a289c7`, partial-delivery suppression
  `969898d4ff4`, redelivery backoff `c961e5bb691` and `807435ac1ec`. All four are
  ancestors of upstream release v2026.9.24 (`f97608f178d1ffeca59860195ab7da295f7c8e5f`),
  verified on 2026-09-26. They are released native behavior, not pending borrowed
  changes. Separate local flood-coherence and ledger deltas remain. Flood coherence
  is tracked in [issue #107612](https://github.com/NousResearch/hermes-agent/issues/107612).
- Emphasis is an own contribution: [upstream PR 106906](https://github.com/NousResearch/hermes-agent/pull/106906),
  open at `37f872bad1706c6c50ccdccb825fc4d5ffd2c246` on 2026-09-19. On 2026-10-10 it was
  converted back to draft to free an open-PR slot for PR 133834 (the slot was still
  refused). Mark it ready again once the author's open ready PR count is under the limit.

## Reconnect Teardown During Text Sends

**Patch identity:** `telegram-send-teardown`. A text send can pass admission,
then wait for its chat lock, pacing slot, or retry while disconnect fences the
adapter and clears its bot. Recheck before starting each Markdown/plain request
and after lock/pacing waits. Return the existing retryable, pre-send refusal so
the delivery owner keeps the reply. Preserve delivered split chunks and their
certain remainder. If a previous transport request had an uncertain outcome,
preserve its error instead of converting it into a certain pre-send refusal.

Source: `plugins/platforms/telegram/adapter.py`. Proof:
`tests/gateway/test_telegram_send_teardown.py`, plus reconnect, split-send and
send-path health tests. No new calls, retries, shorter pacing, or longer turns
are introduced. The inherited shared-rate limitations in Rate Boundary remain
unresolved. Retire after an accepted upstream release passes these behavioral
tests without this patch. Roll back this patch's adapter and tests together.
There are no configuration or persistent-state changes.

## Standalone Chunk Indicators

**Patch identity:** `telegram-standalone-chunk-indicator`. When cron delivery
falls back from the live adapter to the standalone sender (flood control,
timeout, `send_path_degraded`), a long message is split and each chunk ends with
a ` (n/m)` indicator. Those parentheses are reserved in MarkdownV2, so Telegram
rejected every chunk with `Can't parse entities` and each one arrived as plain
text. The live adapter already escapes the indicator, but the standalone sender
did not. On 2026-10-01 standalone fallbacks rose from about 2 a day to 41, which
made the problem visible across many crons.

The adopted fix is upstream salvage PR
[#126100](https://github.com/NousResearch/hermes-agent/pull/126100), for issue
[#74004](https://github.com/NousResearch/hermes-agent/issues/74004). It is
cherry-picked with original authorship. It escapes the indicator and separates
it from a closing code fence, reusing `_separate_chunk_indicator_from_fence`.
Source: `plugins/platforms/telegram/standalone.py` after v0.23.1 adoption. Proof:
`tests/tools/test_telegram_send_message_chunk_mdv2.py`, which fails on the
unpatched sender. v0.23.1 contains the indicator escaping and fence separation, so
that part is retired against upstream. The fork retains the UTF-16 indicator reserve
under `telegram-rendering`; eligible standalone text now follows the shared rich policy.

Retire after an accepted upstream release contains #126100, or an equivalent,
and the proof test passes without this patch. Roll back by reverting the two
commits. There are no configuration or persistent-state changes.

## Cron Short Flood Wait

**Patch identity:** `cron-short-flood-wait`. The standalone lane sends legacy
MarkdownV2 only, so a cron that falls back there loses Rich Message features:
`[^n]` footnotes arrive as literal text, and tables and `<details>` flatten. On
2026-10-03 a personal-alerts delivery fell back because the live adapter refused
it locally with `flood_control:3.59` while four alert monitors and active chats
shared one DM. The standalone sender then sent 0.8s later, inside the window.

The live lane now sits out a `flood_control:<seconds>` refusal and retries on the
live adapter, as long as the cumulative wait for that target stays within
`_LIVE_FLOOD_WAIT_BUDGET_SECS` (15s). Every other error still falls back to
standalone. A flood refusal past that budget fails closed instead (see
[Cron Flood Fail-Closed](#cron-flood-fail-closed)). Source:
`cron/scheduler_delivery.py` (`_short_flood_wait`, `_live_send_text`). Proof:
`TestShortFloodWaitStaysOnTheLiveLane` in
`tests/cron/test_cron_live_delivery_confirmation.py`, which fails without the patch.

Rate budget: no new calls. A refused live attempt during a known window makes
no API call. The retry replaces the standalone send that would otherwise have
followed, and moves it after the published window instead of inside it. The
worker thread blocks for at most 15s per target. Cron output is not
latency-sensitive. No upstream issue or PR covered this on 2026-10-03. Retire
when the standalone lane can send Rich Messages, or upstream retries short live
floods equivalently. Roll back by reverting the commit. There are no
configuration or persistent-state changes.

## Cron Flood Fail-Closed

**Patch identity:** `cron-flood-fail-closed`. Once a Telegram live send is refused with an
active flood-control deadline that the short wait above cannot sit out, cron delivery
records the target as deferred and does not enter the standalone sender. A second
sender during the same penalty can extend or obscure the ban, and the standalone lane
also drops Rich Message features. Relay targets and non-Telegram platforms are
unchanged, and non-flood errors still fall back to standalone. Source:
`cron/scheduler_delivery.py` (`_live_flood_held`, `_deliver_standalone`,
`_warn_live_lane_failure`). Proof: `test_long_flood_fails_closed_without_standalone`
and `test_repeated_floods_stop_at_the_budget` in
`tests/cron/test_cron_live_delivery_confirmation.py`.

Landed as [#335](https://github.com/0xble/hermes-agent/pull/335), commit
`90fdfcecf4f5`, without a `Fork-Patch` trailer. The backfill line below records its
stable patch ID, so `main` keeps passing the trailer check without rewriting
published history.

Fork-Patch-Backfill: 3b2042b08305abd280088b719767fdec1cc3ed92; cron-flood-fail-closed

Retire when upstream cron delivery stops falling back to a second sender during an
active Telegram flood deadline. Roll back by reverting `90fdfcecf4f5` and restoring the
`Cron Short Flood Wait` fallback text. There are no configuration or persistent-state
changes.

## Replacement Adapter Egress

**Patch identity:** `telegram-replacement-adapter-egress`. When polling recovery
rebuilds the adapter, a turn already in flight keeps the retired instance, whose
`_bot` is gone. `send()` already forwards to the live adapter in `runner.adapters`.
`edit_message()`, `delete_message()` and `send_typing()` did not. Their refusal was
not retryable, so the progress loop stopped editing and sent every later tool line
as its own reply. Observed 2026-10-03 in the Booking Analytics topic after the
12:33 PDT adapter rebuild. These three calls now forward to the live adapter. Replacement resolution uses
the runner's profile-scoped adapter resolver (or an exact owner map for legacy
runners), never the primary-only `runner.adapters` as a secondary fallback.
`send`, `edit_message`, `delete_message`, `delete_messages` and `send_typing` are
covered across default/named primary and secondary profiles, including missing
replacements, by `test_retired_adapter_egress_is_profile_scoped_and_fail_closed`
in `tests/gateway/test_telegram_multiplex_reconnect_isolation.py`. This adapts
[upstream PR #117691](https://github.com/NousResearch/hermes-agent/pull/117691)
to the current runner. With no live adapter, an edit returns a retryable
`Not connected` unless the failure is permanently fatal.

Source: `plugins/platforms/telegram/adapter.py`. Proof:
`tests/gateway/test_telegram_replacement_adapter_egress.py`, red on the base. No new
request types: a forwarded call replaces one that would otherwise have been a
fresh send. Media sends (`send_image`, `send_voice`, `send_multiple_images`, local
files) still refuse on a retired instance and remain a follow-up. Upstream has the
same gap at `343500b354`. Retire when an upstream release forwards these calls.
Roll back by reverting this patch's adapter and test changes. No state changes.

## Transient Rich Delivery Recovery and Capability Latch

**Patch identity:** `telegram-rich-delivery-recovery`. Cron delivery keeps a Telegram
live-adapter send on the Rich Message path for a bounded 120-second exponential-backoff
window after `send_path_degraded` or a short flood refusal. Only after that window does
it use the legacy standalone sender. If that fallback succeeds after a transient live
failure, the job records `last_delivery_formatting_degraded` with the affected target
and emits a WARNING; non-Telegram targets are unchanged. The existing delivery ledger
remains the recovery path when fallback cannot send. A standalone timeout,
including the thread-fallback timeout, is ambiguous and must never be queued
from an earlier reconnect-only live error: the Bot API call may still deliver.
The typed local timeout verdict preserves the existing two-value result seam;
`test_ambiguous_standalone_timeout_is_not_replayed` exercises both execution
lanes. Only the ambiguous payload is excluded: later, never-attempted copy
blocks retain failed ledger rows, and trailing media is passed through the
existing attachment-loss reporting path. Attachments remain outside the text-only
ledger. `test_timeout_preserves_only_unattempted_payloads` covers each payload
position in a text/copy/copy/media delivery. Contract borrowed from
[upstream PR #127188](https://github.com/NousResearch/hermes-agent/pull/127188),
without its older scheduler or the unrelated retry-verdict changes.

Rich capability rejection is WARNING-logged with the existing redaction helper and the
adapter latch resets at the next polling generation. The latch still suppresses retries
within one generation, so a genuine unsupported endpoint cannot create a retry storm.
The current fork already contains the currency protection from `f9a4ab8558`; a direct
payload reproduction for `costs $500 and $1,200` produces ``costs `$500` and `$1,200` ``
and does not reproduce the reported LaTeX defect, so no currency source change is made.

Source: `cron/scheduler_delivery.py` and `plugins/platforms/telegram/adapter.py`.
Proof: `tests/cron/test_cron_reconnect_only_rejection.py` and
`tests/gateway/test_telegram_rich_messages.py`. Upstream search on 2026-10-04 found no
matching issue or pull request for these exact symbols. Retire when an upstream release
keeps transient cron delivery on the rich live lane and resets capability latches by
polling generation. Roll back the two source files and their regression tests together;
there are no configuration or persistent-state migrations.

## Delivery Verification

`scripts/run_tests.sh` on `tests/gateway/test_telegram_flood_coherence.py`,
`tests/gateway/test_telegram_split_send_flood.py`,
`tests/gateway/test_delivery_flood_invariants.py`, the `test_delivery_ledger*.py` files,
and `tests/gateway/test_telegram_emphasis.py`. The synthetic anchor regression is
`tests/gateway/test_telegram_thread_fallback.py`; boot auto-resume injection and
numeric normal replies must both reach the Telegram fake transport.

## Retirement and rollback

The four adopted commits are already contained in v2026.9.24. Retire only their
redundant adaptation after checking the selected release against the regressions,
while preserving the independently required local deltas. Retire flood
coherence when upstream classifies media floods and shares one per-chat window. Retire
emphasis when PR 106906 merges and the candidate tag includes it. Roll back by reverting
the logical patch; no persistent data changes.

## Historical call-volume evidence

**Evidence (2026-10-06).** The last two bans were each a single 429 with a multi-hour wait:
`editMessageText` at 2026-10-04 20:35 (23019s) and at 2026-10-05 17:23:52 PDT
(`retry_after=34507.0s`, the first 429 that day). Both ended near 02:59 PDT (09:59 UTC). In the
24 minutes before the second one the log shows only progress edits, a few `deleteMessages`
bubble cleanups and sends, about 1 call every 4-6s, within the former 45/min budget. So the
per-minute budget cannot be the binding limit. The fixed end time points to a volume window.
Its size, and whether it applies per chat or per bot, were not known because successful calls
were only logged at debug level.

The retired counter measured endpoint and trigger activity. Existing SQLite
counts are historical. Use observed refusals and the bot-specific deadlines
to assess current delivery. Preserve the old database across rollback.
