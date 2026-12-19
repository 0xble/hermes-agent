# Receipt Reads Off the Owner Loop

Load this unit when changing `SessionAuthority.receipt`, `AuthorityConnection.receipt`, or the `prompt.receipt` RPC.

## Required behavior

- `SessionAuthority.receipt` reads the admission through `store.aio.admissions.get`. Use the same store executor for worker claim verification and for the saved result requested by `AuthorityConnection.receipt`. A blocked default executor must not delay receipt polling or the final reply.
- Capture any result already shown to the viewer before the awaited read. After the read, recheck the live session under the event stream lock. An unpublished completion reads as its started claim. A committed terminal row wins over its temporary in-memory copy.
- For `include_result`, keep the in-memory result across the read. A settlement that finishes between the read and publication can clear the in-memory copy.
- Cancellation verifies the persisted claim off-loop, both when an admission already reads started and when cancellation loses a race to the drain.
- The worker's answer timeout outlasts the owner transcript-write patience by 15 seconds. Preserve the fork's replay of the identical persistence journal entry, not a new execution. Active receipt polling runs at 1 Hz per worker instead of 5 Hz.

## Provenance

- Patch identity: `receipt-read-off-loop`.
- Incident: on 2026-12-02 a 30 s py-spy record of the running gateway showed the event loop busy in 71% of samples, 29% of loop time self-time in `get_session_admission` reached from `tui_gateway/ws.py` dispatch through the receipt path. Workers' persist answers timed out behind it and Kanban workers exited with "couldn't save this conversation".
- Upstream: [#157896](https://github.com/NousResearch/hermes-agent/pull/157896) ([issue #145022](https://github.com/NousResearch/hermes-agent/issues/145022)). The fork uses the upstream persistence assembly and retains the settlement and retry guarantees.

## Retirement

Retire each adaptation when released upstream supplies the same behavior and preserves the fork's settlement and retry guarantees.

## Rollback

Revert the commit carrying `Fork-Patch: receipt-read-off-loop`.

Contract tests: `tests/gateway/test_authority_store_pool.py`, `tests/gateway/test_worker_persist_single_flight.py`, `tests/gateway/test_receipt_read_off_loop.py`, `tests/agent/test_worker_answer_patience.py`, `tests/hermes_cli/test_kanban_worker_owner_wait.py`.
