# Managed-worker restart survival

Fork patch identity: `managed-worker-restart-survival`.
Contract tests: `tests/hermes_state/test_detached_worker_readopt.py`, `tests/gateway/test_managed_worker_detach_survival.py`, `tests/gateway/test_managed_worker_interrupt_abi.py`.

Load when changing managed-worker detach or re-adoption, `spare_live_workers`, the cross-epoch `admission-worker:` fence in `worker.adopt`, the worker's `DetachedRPC` persist resend, or socket peer-identity checks.

## Required behavior

- A managed-worker turn whose `worker.persist` straddles a gateway owner restart is adopted by the next owner. The resend carries the same execution, sequence and digest under the new epoch. That gives 1 transcript mutation and 1 receipt, and the original admission settles. This holds whether the old owner had committed the write or not, and no work is replayed.
- Re-adoption reattaches a verified live producer. The cross-epoch `admission-worker:` fence in `adopt_worker_execution` stays. The next owner "spares" the live execution into its epoch (`spare_live_workers`) before `recover_session_inputs` marks older-epoch admissions `unknown`. A dead, revoked, user-stopped or unverifiable worker stays fenced and settles `unknown` as before. A Stop lives only in the owner's memory, so before the first Stop reaches a detachable worker the owner marks its durable record `stopped` (`fence_stop`). The next owner's boot ends that worker's group instead of sparing it, even if the old owner crashed before the worker finished. The boot re-reads the fence inside its spare transaction, so a fence the still-serving predecessor writes during boot still wins. A fence that cannot be written ends the worker instead. A person's Stop that reaches a worker after hand-off (it can no longer travel as a frame) fences the record and ends the group. A system stop leaves the handed-off worker to the successor.
- Peer identity is the kernel's, not the record's. The owner accepts a worker's private socket only when the peer pid matches the recorded pid and the peer uid is its own, and the kernel's birth for that pid still equals the recorded birth (the hello's birth is only the peer's claim, so a process that reused the pid is refused). Upstream #163990 still trusts the hello's birth. On Linux this is `SO_PEERCRED`. On macOS it is `LOCAL_PEERPID` and `getpeereid` (`hermes_cli.gateway_runtime_discovery.socket_peer_pid` / `socket_peer_uid`). A platform with neither cannot re-adopt. The worker's side is weaker: it accepts the first same-uid connector on its 0600 socket, without proof that the connector holds the new epoch. Same-user processes, including the turn's own tool children during the orphan window, are inside that trust boundary. This matches upstream and is a known limitation, not a guarantee.
- The feature is opt-in behind `gateway.managed_workers` and `gateway.detached_workers`, both read from the session's frozen config, and only where the kernel names a unix socket's peer. Under launchd the worker already runs in its own session (`start_new_session`), outside the gateway job's process group. Under systemd it runs in a transient user scope.
- Zero-cut promotion re-adopts too. The predecessor hands its running detachable workers off when it releases ownership (`hand_off_workers`), and the successor's handshake retries a missing or refusing socket within `HANDSHAKE_SECONDS`, because a handed-off worker binds its socket only after it reads the old owner's EOF. A turn the predecessor starts after releasing the handover is never detachable, and a live worker the boot fence will not run is ended instead of left orphaned until its adopt grace expires.
- Fork divergences from the upstream port are kept: `interrupt_source="system"` on owner loss and malformed controls, the zero-cut split claim/publish, and lost-attempt `owner_stop` accounting.

## Upstream alignment and retirement

Ported from NousResearch/hermes-agent #157093 (base `aaec1339aa32`). Follow-ups #159159 and #163990 add Linux-specific hardening. The macOS peer-identity path is fork-local.

Retire when the accepted upstream release carries detached re-adoption with macOS peer identity, and the contract tests pass without the fork change.

Live proof is outstanding until an independently approved gateway restart re-adopts a real detached worker. `gateway.log` shows `Re-adopted managed worker` and the admission settles `completed`.
