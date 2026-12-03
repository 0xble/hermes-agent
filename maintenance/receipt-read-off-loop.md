# Receipt Reads Off the Owner Loop

Load this unit when changing `SessionAuthority.receipt`, `AuthorityConnection.receipt`, or the `prompt.receipt` RPC.

## Required behavior

- `gateway/session_authority.py` `receipt` reads its admission row with `asyncio.to_thread(get_session_admission, ...)`. Receipt pollers call it once per poll, so a synchronous read there blocks every session on the owner loop whenever the state.db writer or a prune pass holds the file.
- The row is read before `live.event_stream.lock` is taken, then replaced by `live.settling` when present, so a terminal row whose completion is not yet published still reads as its started claim. The live entry is captured before the awaited read, after `authorize` proved it live.
- `gateway/session_controls.py` `AuthorityConnection.receipt` reads the saved result for `include_result` with `asyncio.to_thread(admission_result, ...)`.
- Cancellation verifies the persisted claim off-loop, both when an admission already reads started and when cancellation loses a race to the drain.
- The worker's answer timeout outlasts the owner transcript-write patience by 15 seconds. Preserve the fork's replay of the identical persistence journal entry, not a new execution. Active receipt polling runs at 1 Hz per worker instead of 5 Hz.

## Provenance

- Patch identity: `receipt-read-off-loop`.
- Incident: on 2026-12-02 a 30 s py-spy record of the running gateway showed the event loop busy in 71% of samples, 29% of loop time self-time in `get_session_admission` reached from `tui_gateway/ws.py` dispatch through the receipt path. Workers' persist answers timed out behind it and Kanban workers exited with "couldn't save this conversation".
- Upstream: [#157896](https://github.com/NousResearch/hermes-agent/pull/157896) ([issue #145022](https://github.com/NousResearch/hermes-agent/issues/145022)). The fork uses `SessionDB` directly instead of the upstream persistence assembly, and retains its settling-claim override.

## Retirement

Retire each adaptation when released upstream supplies the same behavior and preserves the fork's settlement and retry guarantees.

## Rollback

Revert the commit carrying `Fork-Patch: receipt-read-off-loop`.

Contract tests: `tests/gateway/test_receipt_read_off_loop.py`, `tests/agent/test_worker_answer_patience.py`, `tests/hermes_cli/test_kanban_worker_owner_wait.py`.
