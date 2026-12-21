"""Lease and persist an ordered worker outbox without truncating receipt payloads."""
import gzip
import io
import json
import zlib

from agent.runtime_session_store import WorkerPersistenceError


class OutboxCapacityError(WorkerPersistenceError):
    """A definitely-unsent operation did not fit; the prior journal is intact."""


# Bound the encoded journal and request by the owner listener cap.
from agent.runtime_session_store import _OWNER_REPLY_MAX_BYTES as MAX_WORKER_FRAME_BYTES


def encode_journal(journal, max_bytes):
    encoded = json.dumps(journal, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode()
    if len(encoded) > min(2 * max_bytes, MAX_WORKER_FRAME_BYTES):
        raise OutboxCapacityError('outbox_full')
    if len(encoded) > max_bytes:
        encoded = gzip.compress(encoded, mtime=0)
    if len(encoded) > max_bytes:
        raise OutboxCapacityError('outbox_full')
    return encoded


def read_journal(path, max_bytes):
    with path.open('rb') as source:
        encoded = source.read(max_bytes + 1)
    if len(encoded) > max_bytes:
        raise WorkerPersistenceError('outbox_full')
    if encoded.startswith(b'\x1f\x8b'):
        limit = min(2 * max_bytes, MAX_WORKER_FRAME_BYTES)
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(encoded)) as source:
                encoded = source.read(limit + 1)
        except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
            raise WorkerPersistenceError('outbox_corrupt') from exc
        if len(encoded) > limit:
            raise WorkerPersistenceError('outbox_full')
    try:
        return json.loads(encoded.decode('utf-8-sig'))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise WorkerPersistenceError('outbox_corrupt') from exc


def check_worker_frame(scope, entry):
    from agent.runtime_session_store import RECEIPT_PAYLOAD_MAX_BYTES
    # The canonical owner separately caps the UTF-8 payload. Do not
    # journal something its receipt transaction is guaranteed to refuse.
    payload = json.dumps(entry['payload'], ensure_ascii=False, sort_keys=True,
                         separators=(',', ':'), allow_nan=False)
    if len(payload.encode('utf-8', errors='surrogatepass')) > RECEIPT_PAYLOAD_MAX_BYTES:
        raise OutboxCapacityError('outbox_full')
    # WorkerRPC uses json.dumps' default spacing. Reserve a request id larger
    # than any practical run rather than assuming compact journal bytes = wire bytes.
    frame = {'jsonrpc': '2.0', 'id': 10 ** 64, 'method': 'worker.persist',
             'params': dict(scope, **entry)}
    if len(json.dumps(frame, allow_nan=False).encode()) > MAX_WORKER_FRAME_BYTES:
        raise OutboxCapacityError('outbox_full')


def save_journal(store, journal):
    if store._outbox_owner.closed:
        raise WorkerPersistenceError('outbox_closed')
    encoded = encode_journal(journal, store.max_bytes)
    from utils import atomic_write_bytes
    # Owner-only journal (the directory is 0700 too); rename and directory entry are durable.
    atomic_write_bytes(store.path, encoded, tmp_prefix='.pending-', mode=0o600, fsync_dir=True)


def open_outbox(store):
    from gateway.status import _try_acquire_file_lock
    from hermes_dir_acl import make_user_dir
    import os
    make_user_dir(store.path.parent, mode=0o700, parents=True, exist_ok=True)
    if store.path.parent.is_symlink() or store.path.is_symlink():
        raise WorkerPersistenceError('unsafe_outbox')
    os.chmod(store.path.parent, 0o700)
    lock_path = store.path.parent / 'owner.lock'
    if lock_path.is_symlink():
        raise WorkerPersistenceError('unsafe_outbox')
    owner = lock_path.open('a+', encoding='utf-8')
    try:
        os.chmod(lock_path, 0o600)
        if not _try_acquire_file_lock(owner):
            raise WorkerPersistenceError('outbox_in_use')
    except BaseException:
        owner.close()
        raise
    return owner


def discard_refused_entry(store, entry):
    # The owner explicitly refused BEFORE commit. This is not an ambiguous transport
    # failure: the same sequence remains available for the next operation.
    candidate = dict(store.journal, pending=store.journal['pending'][1:], next_sequence=entry['sequence'])
    store._save(candidate)
    store.journal = candidate
    store.failure = None


def queue_entry(store, operation, payload, *, best_effort):
    if store.failure:
        raise WorkerPersistenceError(store.failure)
    if store.journal['pending']:
        raise WorkerPersistenceError('pending_receipt')
    entry = {'sequence': store.journal['next_sequence'], 'operation': operation, 'payload': payload}
    candidate = json.loads(json.dumps(store.journal))
    candidate['pending'].append(json.loads(json.dumps(entry, allow_nan=False)))
    candidate['next_sequence'] += 1
    try:
        check_worker_frame(store.scope, candidate['pending'][-1])
        store._save(candidate)
    except OutboxCapacityError:
        # Optional archives may skip an unsent capacity rejection. Mandatory
        # append callers can swallow errors: retain failure for flush/finish.
        if not best_effort:
            store.failure = 'outbox_full'
        raise
    except Exception as exc:
        store.failure = str(exc)
        raise
    store.journal = candidate


def check_receipt(scope, operation, payload):
    from persistence.authority.vocabulary import worker_owners
    from persistence.core.errors import AuthorityRefusal
    try:
        return worker_owners(scope['session_id'], operation, payload)
    except AuthorityRefusal as exc:
        raise WorkerPersistenceError(exc.reason) from None
