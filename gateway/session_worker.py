"""Execution-scoped worker operations on the ordinary authenticated authority.

Explicit local compute and ledger-fenced canonical cron workers register here. A delegated child
is reserved by the owner on its parent's receipt stream (gateway/session_worker_child.py), never registered.
"""
import asyncio
import hmac
import os

from gateway.session_admission import admission_fingerprint
from gateway.session_authorities import require_serving
from gateway.session_store_async import run_store_call
from hermes_state_runtime import (
    RuntimeStoreError, _secret_digest, adopt_worker_execution,
    mutate_worker_execution, register_worker_execution,
)

_SCOPE = {'profile_id', 'session_id', 'execution_id', 'generation', 'pid', 'birth', 'secret'}


async def _claim(connection, params):
    authority = connection.authority
    if params.get('profile_id') != authority.profile_id or connection.actor.profile_id != authority.profile_id:
        raise RuntimeStoreError('profile_mismatch')
    if not connection.actor.capabilities:
        raise RuntimeStoreError('permission_denied')
    claim = await run_store_call(worker_identity_claim, authority, params, connection.actor.subject)
    require_serving(authority)
    return claim


def worker_identity_claim(authority, params, subject):
    """The same live producer claim at RPC admission and private worker discovery."""
    import psutil
    pid, birth = params.get('pid'), params.get('birth')
    secret = params.get('secret')
    if (type(pid) is not int or pid <= 0 or pid == os.getpid()
            or type(birth) not in (int, float) or not isinstance(secret, str) or not 16 <= len(secret) <= 256):
        raise RuntimeStoreError('invalid_params')
    try:
        process = psutil.Process(pid)
        from hermes_cli.process_identity import worker_birth
        if (worker_birth(process) != birth or not process.is_running()
                or process.status() == psutil.STATUS_ZOMBIE
                or process.username() != psutil.Process().username()):
            raise RuntimeStoreError('permission_denied')
    except psutil.Error as exc:
        raise RuntimeStoreError('worker_not_live') from exc
    # Reuse the durable adoption digest as the producer claim. Changing any
    # assignment, principal, profile, PID birth or secret cannot adopt it.
    from hermes_state_worker_compression import worker_claim_origin
    origin = worker_claim_origin(authority.db, params)
    return admission_fingerprint(canonical_target=origin, payload={
        key: params[key] for key in _SCOPE} | {'session_id': origin, 'principal': subject})


async def _verify(connection, params, claim):
    authority = connection.authority
    await run_store_call(verify_worker_identity_claim, authority, params, claim)
    require_serving(authority)


def verify_worker_identity_claim(authority, params, claim, *, live_only=False):
    from hermes_state_worker_compression import worker_retry_target
    target = worker_retry_target(authority.db, params)
    with authority.db._read_ctx() as conn:
        row = conn.execute('SELECT * FROM worker_executions WHERE execution_id=?',
                           (params['execution_id'],)).fetchone()
        if row is None:
            raise RuntimeStoreError('not_found')
        if row['session_id'] != target:
            raise RuntimeStoreError('permission_denied')
        if type(params['generation']) is not int or row['generation'] != params['generation']:
            raise RuntimeStoreError('stale_generation')
        if not hmac.compare_digest(row['adoption_digest'], _secret_digest(claim)):
            raise RuntimeStoreError('permission_denied')
        if live_only and row['status'] == 'terminal':
            raise RuntimeStoreError('permission_denied')


async def worker_request(connection, ref, params, *, operation):
    require_serving(connection.authority)  # adopt/persist would write with the released epoch
    if operation == "persist" and isinstance(params.get("operation"), str) and params["operation"].startswith("delegation."):
        from gateway.session_worker_delegation import worker_delegation_request
        return await worker_delegation_request(connection, ref, params)
    if operation == "persist" and params.get("operation") == "child.reserve":
        from gateway.session_worker_child import worker_child_request
        return await worker_child_request(connection, ref, params)
    extra = {'register': {'kind'}, 'adopt': set(), 'persist': {'epoch', 'sequence', 'operation', 'payload'}}[operation]
    if set(params) != _SCOPE | extra:
        raise RuntimeStoreError('invalid_params')
    claim = await _claim(connection, params)
    authority = connection.authority
    if operation == 'register':
        authority._require_admission_open()
    scope = {key: params[key] for key in ('execution_id', 'session_id', 'generation')}
    if operation == 'register':
        # Only a worker-adoption ticket (what a launched worker carries): an interactive client
        # must not park a 'registered' row that nothing reaps (the FIFO would pause until restart).
        if params['kind'] == 'cron':
            # Its session belongs to the canonical cron principal, not the
            # launch ticket's local user. Authorize the exact producer claim.
            if 'worker:adopt' not in connection.actor.capabilities:
                raise RuntimeStoreError('permission_denied')
            from cron.detached_authority import register_detached
            return await register_detached(connection, ref, params, claim)
        authority.authorize(connection.actor, ref, 'worker:adopt')
        if params['kind'] != 'compute':
            raise RuntimeStoreError('unsupported_producer')
        return await asyncio.to_thread(register_worker_execution, authority.db, epoch=authority.epoch,
            **scope, kind='compute', adoption_secret=claim, require_idle=True)
    if 'worker:adopt' not in connection.actor.capabilities:
        raise RuntimeStoreError('permission_denied')
    await _verify(connection, params, claim)
    if operation == 'adopt':
        return await asyncio.to_thread(adopt_worker_execution, authority.db, epoch=authority.epoch,
                                       **scope, adoption_secret=claim)

    async def persist():
        result = await asyncio.to_thread(mutate_worker_execution, authority.db, epoch=params['epoch'],
            **scope, sequence=params['sequence'], operation=params['operation'], payload=params['payload'])
        if params['operation'] == 'execution.finish':
            # Queued input parked behind this worker; nothing else would restart its FIFO.
            authority.wake_after_worker(params['session_id'])
        return result
    return await _single_flight(authority, params, persist)


async def _single_flight(authority, params, persist):
    """Run one write per identical persist request; a duplicate joins the write in flight.

    A worker that got no answer within its wait drops the link and resends the identical journal
    entry, while the first write still runs (or waits for the writer lock) on the executor. The
    resend awaits that same write instead of queueing another, so a slow state.db holds one
    executor thread per entry, not one per resend, and every request gets the write's answer. The
    write is shielded: a requester that disconnects does not cancel it for the others.

    The key is the entry's identity: owner epoch, execution, generation, sequence and operation.
    A request with that key but another payload (or session) never shares the write; the payload
    is compared only when a write is already in flight, never serialized or hashed on this loop.
    The owner's stored receipt still decides a resend that arrives after the write finished.
    """
    key = tuple(params[name] for name in ('epoch', 'execution_id', 'generation', 'sequence', 'operation'))
    try:
        hash(key)
    except TypeError:  # a malformed request: the owner refuses it on its own write
        return await persist()
    flights = authority.worker_persist_flights
    entry = (params['session_id'], params['payload'])
    held = flights.get(key)
    if held is not None and held[1] != entry:
        return await persist()
    if held is None:
        flight = asyncio.ensure_future(persist())
        flights[key] = (flight, entry)

        def landed(done):
            if flights.get(key, (None,))[0] is done:
                del flights[key]
            if not done.cancelled():
                done.exception()  # mark it retrieved; every requester still receives it

        flight.add_done_callback(landed)
    else:
        flight = held[0]
    return await asyncio.shield(flight)
