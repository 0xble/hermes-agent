# Awaited result delivery

Load when a background result Brian is waiting on never reaches his topic.

## Required behavior

A wake-only Kanban completion does not show Brian the raw status line. The wake text tells the owning session to post 1 short line with the proof link when it promised the result, or the card is work he is waiting on in that topic. Otherwise the session replies NO_REPLY. The text must not say the board delivered the result, or that he never wants the result reported.

An async completion is not delivered merely because its injection was admitted. If that internal turn is preempted by a user message, or ends with no API call and no reply, the completion is offered again. A turn the model answered, including NO_REPLY, stays acked.

## Source and adoption

Fork patch identity: `awaited-result-delivery`.

Upstream search on 2026-12-04 found no `quiet_guidance` text in NousResearch/hermes-agent. The swallow is fork guidance plus ack-on-admission. No upstream PR covers posting a promised result from a wake-only completion.

## Verification and rollback

Contract tests: `tests/gateway/test_kanban_wake_scope.py`, `tests/gateway/test_unseen_completion.py`.

Rollback is a source revert. Do not rewrite live delivery rows.
