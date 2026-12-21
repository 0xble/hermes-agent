# Managed-worker restart survival

Fork patch identity: `managed-worker-restart-survival`.
Contract tests: `tests/persistence_sqlite/core/test_detached_worker_readopt.py`, `tests/gateway/test_managed_worker_detach_survival.py`, `tests/gateway/test_managed_worker_interrupt_abi.py`.

Use this record for detached reservations, Stop, worker reattachment and replay of an unacknowledged write.

## Required behavior

A session opts in through its frozen `gateway.managed_workers` and `gateway.detached_workers` settings.
The successor takes a reservation for the exact admission, execution and generation.
A held execution stays out of ordinary lost-turn recovery until the owner can verify it.
A verified worker resumes in its session's drain. It resends a pending `worker.persist`
under the new epoch with the same execution, sequence and digest. Whether the old owner
committed that write or missed it, the store records 1 transcript mutation and 1 receipt.

Before sending Stop, the owner records it on the current generation's reservation.
The successor restores that Stop even when an unverified hold becomes resumable later.
If the owner cannot record the Stop, it ends the worker group after confirming the
process birth. The previous owner refuses new controls after handoff with
`runtime_draining`. A legacy reservation already marked `stopped` cannot transfer.

The owner checks the peer's process ID, user ID and process birth before reattachment.
Linux supplies `SO_PEERCRED`. macOS supplies `LOCAL_PEERPID` and `getpeereid`.
The worker checks the connecting user's ID. It trusts processes running as that user
and cannot independently prove that the connector owns the current epoch.
The owner retries a socket that is still starting within `HANDSHAKE_SECONDS`.
A refusal after the handshake is terminal for that attempt.

## Upstream alignment and retirement

Use the upstream reservation, hold, resume and receipt paths. The fork retains
macOS peer verification, a fresh process birth check, bounded reconnects and
generation-specific Stop handling. Retire each addition when the upstream
implementation passes the corresponding contract on the supported hosts.

For a separately authorized live restart, verify `Re-adopted managed worker` for the
same execution, a single committed receipt and a completed admission.
