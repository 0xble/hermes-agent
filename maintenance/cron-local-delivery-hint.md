# Cron local delivery hint

Load when changing the cron run preamble (`cron/scheduler_prompt.py::_CRON_HINT`),
how `deliver` is resolved, or script-only delivery defaults and validation.

Fork patch identity: `cron-local-delivery-hint`.

## Required behavior

Every cron run is prefixed with the cron hint. Its DELIVERY sentence must match the
job's real delivery lane:

- When every comma-separated `deliver` token is `local`, the run is told its final
  response is saved to local output only and is not sent to anyone. If the job's own
  instructions require a relay or send, the run does that itself with the named tool.
  A missing or empty `deliver` resolves to `local`, matching
  `cron/scheduler_delivery.py::_delivery_lane_value` and `_normalize_deliver_value`.
- Any other value, including mixed `local,origin`, keeps the upstream hint byte-for-byte.
- SILENT, FAILURE and RECURSION text is shared byte-for-byte. `_CRON_HINT_LOCAL` is
  derived from `_CRON_HINT` by replacing only the DELIVERY sentence, and import fails
  if that sentence drifts.

## Authored lane fields

`keep_pinned_lane` and `output_local_only` are authored job-definition fields in
`cron/job_definition.py::JOB_DEFINITION_FIELDS`. The external lane converter in the scripts
repository reads them, and live jobs set both. Distribution imports preserve them on new jobs
and replace either boolean on updates without touching scheduler-owned state.
`hermes cron create/edit --keep-pinned-lane/--no-keep-pinned-lane` and the cron tool's
`keep_pinned_lane` argument go through the shared job API. Omitting the flag on edit keeps the
current value.

`cron.wrap_response: false` also drops the pre-agent provider fallback notice from the
delivered report, so raw output stays exact. Default wrapping still prepends the notice, and
fallback resolution and its scheduler log records are unchanged. Silence, empty output and
failure markers stay unmodified in either mode.

These behaviors moved here from the retired [reviewed cron delivery](reviewed-cron-delivery.md)
unit on 2026-11-27.

## Script-only delivery

CLI and `cronjob` creates default `no_agent` jobs to `local`, even inside a cron
turn with a chat destination. An omitted failure route follows the ordinary route.
Creating or editing delivery to a chat on either lane, including converting an
agent job with an existing chat route, requires a nonblank `user_delivery_reason`
(`--user-delivery-reason` in the CLI). Local output and the job's own Bot Chat
do not require a reason. Another profile's Bot Chat does, because the output lands
in that transcript before any agent reads it. The reason is an explicit override on
the operation, not a stored job field. Tool updates recheck the merged record under
the store lock. Existing definitions are not migrated. Retired one-shot notices keep
their origin backstop. Missed recurring runs on a local failure lane record a
`detected` incident for the cron failure router instead (see
[cron admission](cron-admission.md)).

## Upstream

Upstream `main` still prepends the unconditional "automatically delivered" hint.
Closed, unmerged NousResearch/hermes-agent#44042 proposed a local-only variant against
the pre-split `cron/scheduler.py`. It also discouraged `send_message` unless the prompt
asked to notify a separate destination. Open #127174 and #127185 let jobs skip the hint
instead. Open issue #69495 asks for a customizable preamble.

## Verification and retirement

Run `scripts/run_tests.sh tests/cron/test_cron_local_delivery_hint.py tests/cron/test_scheduler.py tests/agent/test_synthetic_prompt.py`.
The focused regression fails on the pre-patch base for local, missing, empty, list,
repeated-local and padded-local `deliver` values. The system-level `PLATFORM_HINTS["cron"]`
sentence in `agent/prompt_builder.py` defers to the run's DELIVERY note, so both surfaces agree.
Failure notices still follow `failure_deliver`; the local sentence covers successful output.

Retire when released upstream preserves the local hint and self-relay behavior,
authored lane fields, raw fallback output and the script-only delivery guard.
Rollback: revert the affected commit carrying `Fork-Patch: cron-local-delivery-hint`.
No state or config migration is involved.

Contract tests: `tests/cron/test_cron_local_delivery_hint.py`, `tests/hermes_cli/test_cron_pinned_lane.py`, `tests/cron/test_cron_pre_agent_fallback_notice.py`.
Script-only guard tests: `tests/tools/test_cronjob_tools.py::TestNoAgentOwnerDelivery`,
`tests/hermes_cli/test_cron.py::test_cli_no_agent_requires_reason_for_chat`.
