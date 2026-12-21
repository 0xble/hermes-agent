"""Execution-scoped worker operations on the ordinary authenticated authority.

Explicit local compute and ledger-fenced canonical cron workers register here. A delegated child
is reserved by the owner on its parent's receipt stream (gateway/session_worker_child.py), never registered.
"""
import asyncio
import os
import threading
from dataclasses import asdict

from persistence.authority.vocabulary import admission_fingerprint
from gateway.session_authorities import require_serving
from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal

_SCOPE = {'profile_id', 'session_id', 'execution_id', 'generation', 'pid', 'birth', 'secret'}

# worker.persist entries this owner process is applying now, by (profile, execution, generation,
# sequence). Tracked in the applying thread itself, so a commit that outlives the worker's RPC wait
# (and its dropped connection) still counts as in flight until it returns (#150588).
_IN_FLIGHT: set[tuple] = set()
_IN_FLIGHT_LOCK = threading.Lock()


def _flight_key(profile_id, params, sequence):
    return (profile_id, params['execution_id'], params['generation'], sequence)


def persist_tracked(persistence, key, **kwargs):
    """Apply one receipt with *key* marked in flight for as long as the owner works on it."""
    with _IN_FLIGHT_LOCK:
        _IN_FLIGHT.add(key)
    try:
        return persistence.worker_executions.persist_operation(**kwargs)
    finally:
        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT.discard(key)


def receipt_in_flight(key) -> bool:
    """``receipt.status``: read-only, never a receipt. Whether the owner is still applying the entry."""
    with _IN_FLIGHT_LOCK:
        return key in _IN_FLIGHT


async def _claim(connection, params):
    authority = connection.authority
    if params.get('profile_id') != authority.profile_id or connection.actor.profile_id != authority.profile_id:
        raise AuthorityRefusal('profile_mismatch')
    if not connection.actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    claim = await authority_persistence(authority).aio.call(
        worker_identity_claim, authority, params, connection.actor.subject)
    require_serving(authority)
    return claim


def worker_identity_claim(authority, params, subject):
    """The same live producer claim at RPC admission and private worker discovery."""
    import psutil
    pid, birth = params.get('pid'), params.get('birth')
    secret = params.get('secret')
    if (type(pid) is not int or pid <= 0 or pid == os.getpid()
            or type(birth) not in (int, float) or not isinstance(secret, str) or not 16 <= len(secret) <= 256):
        raise AuthorityRefusal('invalid_params')
    try:
        process = psutil.Process(pid)
        from hermes_cli.process_identity import worker_birth
        if (worker_birth(process) != birth or not process.is_running()
                or process.status() == psutil.STATUS_ZOMBIE
                or process.username() != psutil.Process().username()):
            raise AuthorityRefusal('permission_denied')
    except psutil.Error as exc:
        raise AuthorityRefusal('worker_not_live') from exc
    # Reuse the durable adoption digest as the producer claim. Changing any
    # assignment, principal, profile, PID birth or secret cannot adopt it.
    origin = authority_persistence(authority).worker_executions.claim_origin(
        execution_id=params['execution_id'], session_id=params['session_id'])
    return admission_fingerprint(canonical_target=origin, payload={
        key: params[key] for key in _SCOPE} | {'session_id': origin, 'principal': subject})


async def _verify(connection, params, claim):
    authority = connection.authority
    await authority_persistence(authority).aio.call(verify_worker_identity_claim, authority, params, claim)
    require_serving(authority)


def verify_worker_identity_claim(authority, params, claim, *, live_only=False):
    workers = authority_persistence(authority).worker_executions
    target = workers.publication_target(
        execution_id=params['execution_id'], session_id=params['session_id'], generation=params['generation'],
        sequence=params.get('sequence', 0), operation=params.get('operation', ''), payload=params.get('payload', {}))
    record = workers.verify_claim(execution_id=params['execution_id'], session_id=target,
                                  generation=params['generation'], adoption_secret=claim)
    if live_only and record.status == 'terminal':
        raise AuthorityRefusal('permission_denied')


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
        raise AuthorityRefusal('invalid_params')
    authority = connection.authority
    claim = await _claim(connection, params)
    if operation == 'register':
        require_serving(authority)
        authority._require_admission_open()
    scope = {key: params[key] for key in ('execution_id', 'session_id', 'generation')}
    if operation == 'register':
        # Only a worker-adoption ticket (what a launched worker carries): an interactive client
        # must not park a 'registered' row that nothing reaps (the FIFO would pause until restart).
        if params['kind'] == 'cron':
            # Its session belongs to the canonical cron principal, not the
            # launch ticket's local user. Authorize the exact producer claim.
            if 'worker:adopt' not in connection.actor.capabilities:
                raise AuthorityRefusal('permission_denied')
            from cron.detached_authority import register_detached
            return await register_detached(connection, ref, params, claim)
        authority.authorize(connection.actor, ref, 'worker:adopt')
        if params['kind'] != 'compute':
            raise AuthorityRefusal('unsupported_producer')
        return asdict(await authority_persistence(authority).aio.worker_executions.register(
            epoch=authority.epoch, **scope, kind='compute', adoption_secret=claim, require_idle=True))
    if 'worker:adopt' not in connection.actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    if operation == 'persist' and params['operation'] == 'receipt.status':
        # A worker whose wait for a long write ran out asks before resending: never a receipt.
        target = params['payload'].get('sequence') if isinstance(params['payload'], dict) else None
        if type(target) is not int:
            raise AuthorityRefusal('invalid_params')
        await _verify(connection, {key: params[key] for key in _SCOPE}, claim)
        return {'in_flight': receipt_in_flight(_flight_key(authority.profile_id, params, target))}
    await _verify(connection, params, claim)
    if operation == 'adopt':
        return asdict(await authority_persistence(authority).aio.worker_executions.adopt(
            epoch=authority.epoch, **scope, adoption_secret=claim)) | {'dispatch_receipts': True}

    async def persist():
        persistence = authority_persistence(authority)
        result = await persistence.aio.call(
            persist_tracked, persistence, _flight_key(authority.profile_id, params, params['sequence']),
            epoch=params['epoch'], **scope, sequence=params['sequence'], operation=params['operation'],
            payload=params['payload'])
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
