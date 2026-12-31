# First-Reply Latency Metrics

## Provenance And Adoption

Patch identity: `reply-latency-metrics`. The local responsiveness reader consumes
per-message receipt and confirmed-send records, not the opt-in shared-telemetry
histogram. Upstream `NousResearch/hermes-agent` main at
`1ae3c55e4bb16f495ebf0536a5672782d903e15e` has `start_reply_clock`,
`stop_reply_clock`, and `stops_reply_clock` in
[`shared_metrics_gateway.py`](../hermes_cli/observability/shared_metrics_gateway.py),
but its execution-start, chat-keyed clock does not include pre-execution wait.

Contribution route: keep this local log contract until upstream offers an
unconditional receipt-to-confirmed-text event pair with message-level identity.
Upstream disposition: not submitted. Fork delivery: source patch only, runtime
activation remains a separate decision. The gateway now owns a local JSONL
reader, `python -m gateway.reply_latency_report --since 7d`. The KPI reader in
`0xble/scripts` consumes the same JSONL records.

## Update Boundary

Review `gateway/reply_latency.py` before changing receipt classification.
Read [stream preview crash ownership](stream-crash-visible-persist.md)
before moving transport acknowledgements. Keep the classification, original
receipt timestamp and successful-send meaning owned by their existing helpers.
Do not replace a confirmed send with the optimistic pre-send journal, an outbox
admission timestamp, an empty native seed frame or an inherited chat clock.

The immutable inbound key is profile, platform, chat, thread and inbound message ID.
`turn_id` remains diagnostic, because rehydration changes it from the transport
identity to the durable admission identity. The reader folds append-only
observations into 1 record per inbound. Missing transport identities stay nullable.
The process-owned writer appends receipt, durable admission, agent start, first
visible delivery kind and final-delivery confirmations to the launch home's daily
`logs/reply-latency/` JSONL files. Profile labels share the process sequence and
sink, including when a routed profile's context-local home is bound. Progress
sends, status cards and edits count only
after transport success. Deferred outbox acceptance is not delivery, but the later redelivery is: a durable text
send carries the inbound identity of an input with no first reply, and recovery records
`first_reply` for it at redelivery time without touching the dead turn's live receipt. Telegram
split sends stamp each acknowledged chunk before outbox/bookkeeping waits.
Adapter confirmations require an explicit delivery scope and matching chat/thread
identity. An inherited turn receipt alone never authorizes attribution. Deferred
outbox sweeps clear the scheduling turn's delivery scope, including when an older
row targets the same chat and thread. Log directory creation is cached per path,
while each row remains a small single append write. If the directory disappears,
the append recreates it and retries once.

The `gateway.log` contract remains exactly `received`, `agent_start` and
`first_reply`, where `first_reply` means confirmed assistant text. Progress never
ends that clock. Only JSONL receives `admitted`, `first_visible`, `final_delivery`,
`no_reply`, `instrumentation_start` and `coverage`. Both outputs keep text-only
`first_reply` semantics. [The local reader](../gateway/reply_latency_report.py)
groups deliveries by platform message ID. Inputs without an ID and intentional
silence are traceable in the raw JSONL by `receipt_id`. The report excludes
ID-less inputs and records no final delivery for silence.

`gateway.log` also carries 1 `gateway_turn_timing` JSON line per human turn,
emitted at final delivery or intentional silence. It names the turn by profile,
platform, chat, thread and inbound message ID. `marks` holds offsets in seconds from
receipt for `admitted`, `agent_start`, `executor_entry`, `agent_ready`,
`lease_admitted`, `prompt_built`, `context_loaded`, `turn_start_persisted`,
`history_loaded`, the first `api_dispatch` and `api_first_response`,
`response_ready`, `send_enqueue`, `first_reply` and `final_delivery`. `waits` sums
state.db writer-mutex and token-flush waits under the mark that preceded them.
`startup_s` is `agent_start` to `api_dispatch`, and `delivery_s` is
`response_ready` to `final_delivery`. A mark records only its first occurrence. The
timing lives on the receipt in memory and reaches executor and tool threads through
copied context ([`agent/turn_timing.py`](../agent/turn_timing.py)), so instrumented
paths add no disk write. The `gateway_reply_latency` parsers do not read this line.

Every JSONL row has `schema: 1`, `process_id`, `profile`, a positive process
`sequence`, `observed_at` and `started_at`. The first use writes an
`instrumentation_start`. Confirmations and the existing 60-second housekeeping
tick append `coverage` intervals from the preceding successful checkpoint.
Failed appends reserve their sequence so missing evidence remains detectable.
Receipts also carry `inbound_identity` and a unique `receipt_id` for inputs
without a platform message ID, preserved in the FIFO's receipt metadata. Native
final delivery is observed only after the
finalize acknowledgement, independently of optimistic suppression flags.
The local logging must stay independent of the shared-telemetry opt-in. Stamp
arrival before buffering, but emit `received` only after authorization. Diagnostic
identity or log failures must not interrupt intake. Recursive queued follow-ups
bind their own receipt and restore the head's context on exit. Their terminal
receipt owns the outer final send without replacing the head's original receipt.
A machine opener or event-less input binds a silent carrier receipt that logs
nothing, never the head's receipt. The session's turn keeps the receipt bound for
the execution running now. A human input steered or redirected into that execution
joins it when the agent absorbs the input: it logs `agent_start` with
`start_kind: joined_turn`, then shares that receipt's later transport
confirmations as its own `first_visible`, `first_reply` and `final_delivery`. A
confirmation stamped before the join never answers it. A steer accepted but never
absorbed runs as an event-less follow-up and stays unpaired, as does a joined input
whose answer only reaches the chat through outbox recovery.

## Proof And Retirement

[`test_reply_latency_logs.py`](../tests/gateway/test_reply_latency_logs.py)
exercises the confirmed transport boundaries and cross-event isolation.
[`test_reply_latency_followups.py`](../tests/gateway/test_reply_latency_followups.py)
drives the real in-band drain through queued, interrupting and nested turns,
including streaming, final-send attribution, failure and cancellation. It also
covers unauthorized DMs and diagnostic failures during admission. The delivery
tests also cover progress/status sends and edits, admission rehydration, skipped
and deferred sends, split Telegram confirmations, fresh streamed finals and
fallback continuation chunks. [`test_reply_latency_joined_turn.py`](../tests/gateway/test_reply_latency_joined_turn.py)
drives steers and redirects into machine, human and drained follow-up executions. Run these
alongside [`test_reply_latency_attribution.py`](../tests/gateway/test_reply_latency_attribution.py),
which covers copied worker context, unrelated destinations, inherited outbox
sweeps and matching scoped replies across Telegram send and overflow paths. Run them
with the existing shared-metrics, stream-consumer and busy receipt tests
when these lifecycles move. A native-frame or adapter-internal split cannot
claim delivery before its actual transport acknowledgement.

Retire this patch and its companion reader contract only after the upstream
replacement proves original-receipt coverage and confirmed-send semantics for
queued messages and simultaneous threads. Remove the log wiring together with
its helper if rolling back, leaving native receipt provenance and shared telemetry intact.


Contract tests: `tests/gateway/test_reply_latency_attribution.py`, `tests/gateway/test_reply_latency_consumers.py`, `tests/gateway/test_reply_latency_delivery.py`, `tests/gateway/test_reply_latency_joined_turn.py`, `tests/gateway/test_reply_latency_logs.py`, `tests/gateway/test_reply_latency_report.py`.

Contract tests: `tests/gateway/test_attended_busy_activity.py`, `tests/gateway/test_attended_shared_busy_activity.py`.
