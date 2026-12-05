# Awaited result delivery

Load when an awaited background result never reaches its topic.

## Required behavior

A wake-only Kanban completion does not show the subscriber the raw status line. The wake tells the owning session to post 1 short line with the result when it promised it or the user is waiting for it, with a proof link when available. It also surfaces a blocker requiring the user's action or an unrecoverable failure. Routine status still calls for NO_REPLY. The card template must not claim the board always posts the result.

Producer acknowledgment proves a durable delegation result was queued, not that the model saw it. The queue retries the same admission if it made no API calls and was either preempted by a user turn or returned no reply. Do not reopen the producer event: its identity deduplicates to the original admission. A turn that called the model, including a turn that returned NO_REPLY, is not automatically replayed. Explicit Stop still wins.

## Source and adoption

Fork patch identity: `awaited-result-delivery`.

Upstream search on 2026-12-04 found no `quiet_guidance` text in NousResearch/hermes-agent. The swallow is fork guidance plus ack-on-admission. No upstream PR covers posting a promised result from a wake-only completion.

## Verification and rollback

Contract tests: `tests/gateway/test_kanban_wake_scope.py`, `tests/gateway/test_unseen_completion.py`, and `tests/gateway/test_automation_runtime_retry.py`.

The gateway logs `Requeued unseen delegation completion` with the admission ID. Check that admission's terminal outcome and the destination's delivery receipt separately.

Rollback is a source revert. Do not rewrite live delivery rows.
