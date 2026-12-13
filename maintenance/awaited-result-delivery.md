# Awaited result delivery

Load when an awaited background result never reaches its topic.

## Required behavior

A wake-only Kanban completion does not show the subscriber the raw status line. The wake tells the owning session to post 1 short line with the result when it promised it or the user is waiting for it, with a proof link when available. It also surfaces a blocker requiring the user's action or an unrecoverable failure. Routine status still calls for NO_REPLY. The card template must not claim the board always posts the result.

Producer acknowledgment proves a durable delegation result was queued, not that the model saw it. The queue retries the same admission if it made no API calls and was either preempted by a user turn or returned no reply. Do not reopen the producer event: its identity deduplicates to the original admission. A turn that called the model, including a turn that returned NO_REPLY, is not automatically replayed. Explicit Stop still wins.

A card created by `hermes kanban create` from a topic's terminal subscribes that topic (`notify+wake`) exactly as the `kanban_create` tool does, gated by the same `kanban.auto_subscribe_on_create` setting. A card with no calling topic subscribes nobody, and a worker-created card inherits its creator's subscriptions. Both paths insert the card and the subscription in one write transaction: a subscription written after the card commits starts past a completion that lands in between, so that completion is never delivered. An idempotent retry from another topic subscribes that topic but leaves ask ownership with the topic that created the card.

A queued cron delivery waits on the gateway's housekeeping tick, so a chore that holds that tick past 30 seconds logs a warning naming it. On 2026-12-12 the spillover reference scan held the tick from about 3:44 PM to 4:04 PM PT, and a finished one-shot's send sat queued from 3:52 PM to 4:04 PM. The scan now runs on its own worker (see `state-write-lock-hold-indexes.md`).

A cron result send the queue terminalizes `failed` or `unknown` queues one owner notice per execution through `cron/owner_alerts.py` (`queue_delivery_failure`), so a dropped result is never visible only in `hermes cron list`. That covers a gateway that died mid-send and a worker wait that fenced the send. The obligation commits with the terminal row and is retried until the notice is queued. The notice carries the stored, redacted error and names the job output directory. A result held in the reconnect ledger for redelivery is a deferral and does not alert. A failure-notice send never alerts about itself. Contract tests: `tests/cron/test_delivery_queue.py`, `tests/cron/test_cron_reconnect_only_rejection.py`.

## Source and adoption

Fork patch identity: `awaited-result-delivery`.

Upstream search on 2026-12-04 found no `quiet_guidance` text in NousResearch/hermes-agent. The swallow is fork guidance plus ack-on-admission. No upstream PR covers posting a promised result from a wake-only completion.

## Verification and rollback

Contract tests: `tests/gateway/test_kanban_wake_scope.py`, `tests/gateway/test_unseen_completion.py`, `tests/gateway/test_automation_runtime_retry.py`, `tests/hermes_cli/test_kanban_cli_topic_subscription.py`, `tests/tools/test_kanban_tools.py`, and `tests/gateway/housekeeping/test_chore.py`.

The gateway logs `Requeued unseen delegation completion` with the admission ID. Check that admission's terminal outcome and the destination's delivery receipt separately.

Rollback is a source revert. Do not rewrite live delivery rows.
