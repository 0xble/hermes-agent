# Worker outbox capacity

Patch identity: `worker-outbox-capacity`.

## Journal and receipt limits

A worker keeps 1 outstanding operation until the owner acknowledges the exact
execution, sequence and digest. The journal records the full operation so a
restart can replay it without truncating the conversation or its comparison
snapshot.

The owner accepts a canonical UTF-8 payload up to 64 MiB. The worker also
checks the encoded RPC frame against 384 MiB before journaling. JSON escaping
and the request envelope can make a wire frame larger than its payload.

The default journal allows 193 MiB on disk. The worker uses gzip only when
the JSON representation exceeds that budget. Both encoding and decoding bound
the expanded representation to the smaller of twice the disk budget and
384 MiB. Malformed and truncated streams report `outbox_corrupt`.
Existing plain JSON and compressed journals remain readable. Replay pending
operations with compatible readers before rolling back.

## Verification and lifecycle

Verify with `scripts/run_tests.sh tests/agent/test_worker_outbox_capacity.py
tests/agent/test_runtime_session_store.py tests/agent/test_worker_outbox_reopen.py
tests/agent/test_worker_outbox_adoption.py tests/agent/test_worker_prune_capacity.py`.

Keep the bounded codec and the distinction between optional and mandatory
writes until upstream handles both without changing receipt identity.

## Capacity policy by call site

By default, `_apply(..., best_effort=False)` remembers a capacity failure
even if the caller catches it. A worker can keep the original transcript
after a refused prune. Both `archive_and_compact_best_effort` and
`rewrite_pruned_rows` request that behavior explicitly.

The native worker also recognizes a prune when `archive_and_compact` receives
`held_for_cas` without a lock holder. Reserve that combination for optional
work. A mandatory handoff must supply the holder or omit the comparison rows.
[The long transcript test](../tests/persistence_sqlite/workers/test_runtime_worker_long_prune.py)
checks that refusing such a prune leaves the journal and transcript unchanged.
These exceptions apply only to capacity refusals before sending. Pending writes,
filesystem failures and uncertain RPC outcomes still block later writes.

| Call site | Class | Capacity behavior |
| --- | --- | --- |
| `context_compressor_prune.prune_tool_results_only` archive fallback | Best effort | Explicit capability; retain original transcript and prune state, cool down on `archive_capacity`, continue |
| `micro_compaction._sync_micro_compact_to_db` archive | Best effort | Explicit capability; return `archive_capacity` so caller discards tentative compaction, reports the real outcome and backs off |
| `conversation_compression_publication._commit_compaction` in-place archive and rotated `publish_compression_child` | Mandatory | Default sticky; do not report successful publication |
| `conversation_compression._adopt_grown_durable_parent` preflush and `_publish_rotated_compaction` follow-up | Mandatory | Transcript append stays sticky |
| `turn_context._persist_turn_start` / `_ensure_and_persist`; `build_turn_context` flush | Mandatory | Turn-start user row stays sticky |
| `turn_tool_round.run_tool_round`; `tool_executor._flush_session_db_after_tool_progress`; `turn_stop_gates._append_interim_answer` | Mandatory | Tool/interim transcript rows stay sticky |
| `turn_final_response.finish_text_response` persist and flush; `codex_runtime._persist_projected_messages` | Mandatory | Final assistant/provider transcript stays sticky |
| `conversation_loop._close_durable_failed_turn`, `_preflight_hard_window_result`, `_provider_overflow_exhausted_result`; `session_persistence._persist_session` | Mandatory | All flushes/appends retain failure for token-count flush |
| `runtime_session_store.append_messages_batch`; `runtime_session_compression._append_compression_messages` | Mandatory | `transcript.append` and compression-scoped append stay sticky |
| `runtime_session_store.queue_token_counts`, `record_auxiliary_usage`, turn/compression lease acquire/renew/release; session metadata and history writes | Mandatory | Default sticky, no opt-in |
| `managed_worker.execute`: `flush_token_counts` before result and `store.finish`; `runtime_session_store.finish` | Mandatory | Latched failure raises before successful result/final receipt; `execution.finish` rejection also latches |

Call-site inventory includes the indirect `retry_publication` in-place archive;
it is not an optional prune. Any new worker call is mandatory unless it explicitly
uses the optional capability and has an original-transcript rollback path.

Review regression: on the previous PR head, the final assistant append logged an
`outbox_full` warning but `_persist_session` and the managed-worker flush barrier
both returned normally. RED: all ten mandatory-capacity cases failed; two optional
micro-compaction rollback cases failed, while both proactive-prune cases passed.
The fix preserves mandatory failure visibility while retaining the incident fix.

Prior art: upstream open PR #146198 addresses the unrelated on-loop refusal
poisoning boundary and deliberately retains outbox_full as sticky. No upstream
outbox-capacity fix or fork PR was found by exact-term search on 2026-11-04.

Contract tests: `tests/agent/test_worker_outbox_capacity.py`, `tests/agent/test_worker_outbox_codec.py`, `tests/agent/test_worker_outbox_io_failure.py`, `tests/agent/test_worker_prune_capacity.py`, `tests/agent/test_worker_mandatory_capacity.py`, `tests/agent/test_worker_archive_followups.py`, `tests/agent/test_worker_archive_cooldown.py`

Verification: RED on the unchanged baseline raised `outbox_full` on both large
snapshot paths and proved the failure latched; 3 tests failed. GREEN exercises
real-owner receipt deduplication after lost ack, compressed reopen, resource-bound
refusals, malformed journals, owner lock release, disk/ack-save errors and the
actual proactive-prune fallback followed by usage/lease persistence. This is
source delivery only; live incident data was read but never changed.

## Review follow-ups

`read_journal` reports `outbox_corrupt` for malformed deflate bodies, JSON and
UTF-8 in either the plain or gzip representation, preserving the original
exception as its cause. Resource overflows stay `outbox_full`; filesystem errors
and sticky mandatory-write behavior are unchanged.

The shared `optional_archive_method` statically checks for a declared best-effort
capability before binding it. Dynamic mock children and `__getattr__` proxies do
not advertise a capability, while explicitly assigned and real store methods do.
Both optional archive paths use this helper; mandatory callers still use their
original method.

Micro-compaction distinguishes `archive_capacity` from `stale_generation`, undoes
all tentative changes, and records a capacity failure instead of crediting a
successful summary. Proactive prune reports `prune:archive_capacity`. Both use a
separate `_optional_archive_cooldown_until` deadline and capacity-only streak,
reusing only the ladder's 60/300/900-second durations. This state is local: a
mandatory cooldown write could itself fill the bounded outbox. Only proactive
prune and micro-compaction read this deadline. Optional refusal never changes
`_summary_failure_cooldown_until`, `_last_summary_error`, the full-compaction
preflight warning, or eligibility for proactive full compaction. Conversely,
unrelated summary timeout/stall cooldowns do not suspend micro-compaction.
Capacity refusal must not spend an LLM call again on the next turn, increment
summary-poison strikes, skip healthy material, or poison mandatory
usage/lease/finalization. Capacity state resets with the session and successful
recovery; full-attempt rollback restores it with other attempt bookkeeping.
Growth or diagnostic-text changes alone do not lift this cooldown. A
stale-generation refusal remains an immediate no-op without a capacity strike.
`compaction_events.failure_class` preserves `archive_capacity` rather than
collapsing it into `other`.

RED on `5ef030d5e9e36dacb5a6aa13e5711c00fe663864`: 12 failures (five codec cases,
three optional caller capacity/retry cases, and four dynamic capability cases),
with nine existing/explicit-capability cases passing. The follow-up regressions
also exercise cumulative-marker rollback, mixed failure classes and session reset.
GREEN: 24 files, 330 tests passed, 0 failed through `scripts/run_tests.sh` under
heavy-slot with isolated HOME/HERMES_HOME/HERMES_RUNTIME_DIR; worker/store,
proactive pruning, micro-compaction, owner compaction, restart safety, concurrent
fork, rotation-state and progress-timeout suites included.

Cooldown-separation RED on PR #1084 head
`3bb42b564c5941f55e8b685ebcdc677f027551a1`: four behavioral failures — both
optional paths incorrectly changed full-compaction eligibility to
`(False, "cooldown:60")`, a summary timeout suppressed micro-compaction, and
`archive_capacity` became `other`. The new regression also runs the unforced
full-compaction pipeline and checks cross-caller retry suppression independent
of diagnostic text.

Upstream guidance refresh: root/subsystem instructions and contribution guide
at `ed1afb082eb3e46cf2edae9d8f68fb67b09ee4df`. The independent hypothesis is
a fork-introduced coupling, best fixed by extending the existing capacity-only
streak with its own local deadline rather than changing summary backoff. Exact
`archive_capacity` open/closed PR searches found no upstream equivalent; an
`optional archive` issue search found only unrelated workflow orchestration.
The selected fix preserves upstream summary behavior and introduces no service,
configuration, or public API.

## Compaction handoffs

New workers send `compression.archive` or `compression.publish` as a single
receipt under the native byte limit. A large transcript can contain more than
1,000 rows. A mandatory write that exceeds the limit fails before publication
and latches the failure. A refused best-effort prune keeps the original history.

Older workers can have `compression.stage` operations pending in their journals.
The owner still accepts these receipts for recovery. The stage token binds the
execution, assigned session, consuming operation and owner set. The reader
rejects missing chunks and checks the limits of 128 chunks and 32 MiB before
decoding their bodies. It rejoins and removes the chunks inside the consuming
transaction. Finishing the execution removes its unconsumed chunks.

Keep this reader until no supported rollback or pending worker can require
staged replay. Verify both paths with
`tests/persistence_sqlite/core/test_runtime_worker_compression_staging.py`.
