"""Owner side of ``gateway.detached_workers``: managed-worker turns that survive a gateway restart.

With ``gateway.managed_workers`` and ``gateway.detached_workers`` both true (POSIX only), a turn's
worker is told a private unix socket at bootstrap and the reservation writes a durable record of
it (``RECORD_PREFIX`` + execution id in ``state_meta``, deleted when the execution goes terminal).
The worker no longer dies with its owner's pipe (``agent/managed_worker_detach.py``); a stopping
gateway hands its turns over instead of interrupting them (``stop_authority_turns``).

At boot, before ``recover_session_inputs`` turns every older-epoch ``started`` admission into
``unknown``, ``spare_live_workers`` moves the executions whose recorded worker is still alive (same
pid, kernel birth and user) and their admissions to the new epoch. ``resume_live_workers`` then
runs each one as that session's drain: the claim is stamped as if just claimed, and
``execute_managed`` reattaches over the socket (``reattach``) instead of spawning, so the rest of
the turn's frames reach the same settlement path a never-interrupted turn takes. A record whose
worker is gone, or that fails its handshake, keeps today's verdict: the admission is ``unknown``.
"""
import asyncio
import contextlib
import functools
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

from agent.managed_worker import encode_frame, outbox_dir, read_frame
from gateway.session_contract import SessionRef
from hermes_state_runtime import RuntimeStoreError, get_session_admission
from hermes_state_runtime_workers import DETACHED_RECORD_PREFIX as RECORD_PREFIX, descendant_range

logger = logging.getLogger(__name__)

HANDSHAKE_SECONDS = 15
_MAX_UNIX_PATH = 100  # sun_path is 104 bytes on macOS/BSD, 108 on Linux


#: SO_PEERCRED (Linux) or LOCAL_PEERPID/getpeereid (macOS): ``socket_peer_pid``/``socket_peer_uid``.
_PEER_CREDENTIALS = hasattr(socket, 'SO_PEERCRED') or sys.platform == 'darwin'


def detach_enabled(policy):
    """The frozen session config opts in (with ``managed_workers``, which routed it here), on a host
    whose kernel names a unix socket's peer (``_handshake``): elsewhere no owner could re-adopt the
    worker, so it keeps dying with its owner."""
    gateway = policy.config().get('gateway', {})
    return (_PEER_CREDENTIALS and isinstance(gateway, dict) and gateway.get('detached_workers') is True)


def socket_path(home, execution_id):
    """The worker's private listener: in its 0700 outbox directory when that fits ``sun_path``,
    else in a fresh 0700 ``mkdtemp`` directory (a long profile home)."""
    direct = outbox_dir(home, execution_id) / 'control.sock'
    if len(str(direct).encode()) <= _MAX_UNIX_PATH:
        direct.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return str(direct)
    from gateway.control_socket import _private_runtime_dir
    root = _private_runtime_dir() or Path(tempfile.gettempdir())
    return str(Path(tempfile.mkdtemp(prefix='hmw-', dir=root)) / 'w.sock')


def write_record(conn, scope, admission_id, path):
    """Inside the reservation's transaction: what the next owner needs to find and verify it."""
    record = {'pid': scope['pid'], 'birth': scope['birth'], 'execution_id': scope['execution_id'],
              'generation': scope['generation'], 'session_id': scope['session_id'],
              'admission_id': admission_id, 'socket': path}
    conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',
                 (RECORD_PREFIX + scope['execution_id'], json.dumps(record)))


def drop_record(conn, execution_id):
    """A record whose worker is gone (``compact_terminal_receipts`` drops it at every terminal
    transition too)."""
    conn.execute('DELETE FROM state_meta WHERE key=?', (RECORD_PREFIX + execution_id,))


def fence_stop(db, execution_id, pid, birth):
    """A Stop reached this worker: mark its record so no later owner re-adopts the turn (the Stop
    itself lives only in this owner's memory, which a crash loses). An UPDATE, never an insert: a
    record the terminal transition already dropped stays gone. A fence that cannot be written
    ends the worker's group instead, so a later owner finds it dead rather than spares it."""
    try:
        db._execute_write(lambda conn: conn.execute(
            "UPDATE state_meta SET value=json_set(value,'$.stopped',json('true')) WHERE key=?",
            (RECORD_PREFIX + execution_id,)))
    except Exception:  # health: allow BLE001 -- any failed fence write ends the worker instead
        logger.warning('Could not record Stop for detached managed worker %s; ending it', execution_id,
                       exc_info=True)
        kill_recorded({'pid': pid, 'birth': birth})


def _worker_alive(record):
    import psutil
    from hermes_cli.process_identity import worker_birth
    try:
        proc = psutil.Process(record['pid'])
        return (worker_birth(proc) == record['birth'] and proc.status() != psutil.STATUS_ZOMBIE
                and proc.username() == psutil.Process().username())
    except psutil.Error:
        return False


def _fenced(conn, execution_id):
    row = conn.execute("SELECT json_extract(value,'$.stopped') FROM state_meta WHERE key=?",
                       (RECORD_PREFIX + execution_id,)).fetchone()
    return row is not None and row[0] == 1


def _record_shape(value):
    """A detached record as ``write_record`` wrote it, or None: a malformed row (a partial or
    hand-edited ``state_meta`` value) is dropped, never a boot failure for every later owner."""
    try:
        record = json.loads(value)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    if any(not isinstance(record.get(key), str) or not record[key]
           for key in ('execution_id', 'session_id', 'admission_id', 'socket')):
        return None
    if type(record.get('pid')) is not int or type(record.get('generation')) is not int:
        return None
    if not isinstance(record.get('birth'), (int, float)) or isinstance(record.get('birth'), bool):
        return None
    return record


def cleanup_socket_dir(path):
    """Remove a fallback socket's ``mkdtemp`` directory (``socket_path``) once no owner will
    listen on it again. The outbox-directory socket's parent is the worker's outbox and stays."""
    parent = Path(path).parent
    if parent.name.startswith('hmw-'):
        import shutil
        shutil.rmtree(parent, ignore_errors=True)


def spare_live_workers(db, epoch):
    """Boot fence, before ``recover_session_inputs``: move each live recorded worker's execution,
    its delegated children and its still-started admission to ``epoch``; forget dead records. A
    worker a Stop reached (``fence_stop``) is never spared: its group is ended and its admission
    recovers ``unknown``. Returns the spared records."""
    with db._read_ctx() as conn:
        rows = conn.execute(
            'SELECT key,value FROM state_meta WHERE key>=? AND key<?', (RECORD_PREFIX, RECORD_PREFIX[:-1] + '/')).fetchall()
    records, malformed = [], []
    for key, value in rows:
        record = _record_shape(value)
        if record is None:
            malformed.append(key)
            logger.warning('Dropping malformed detached managed-worker record %s', key)
        else:
            records.append(record)
    if malformed:
        db._execute_write(lambda conn: conn.executemany(
            'DELETE FROM state_meta WHERE key=?', [(key,) for key in malformed]))
    for record in records:
        if record.get('stopped') is True:
            kill_recorded(record)
    alive = {record['execution_id']: record.get('stopped') is not True and _worker_alive(record)
             for record in records}

    def write(conn):
        spared = []
        for record in records:
            execution_id = record['execution_id']
            # A Stop fence the still-serving predecessor wrote after the read above still wins.
            moved = alive[execution_id] and not _fenced(conn, execution_id) and conn.execute(
                "UPDATE worker_executions SET owner_epoch=? WHERE execution_id=? AND generation=? "
                "AND status IN ('registered','running')", (epoch, execution_id, record['generation'])).rowcount
            admitted = moved and conn.execute(
                "UPDATE session_admissions SET owner_epoch=? WHERE admission_id=? AND generation=? AND status='started'",
                (epoch, record['admission_id'], record['generation'])).rowcount
            if not admitted:
                drop_record(conn, execution_id)
                if moved:  # its admission settled without it: recovery decides as before
                    conn.execute("UPDATE worker_executions SET status='unknown' WHERE execution_id=?", (execution_id,))
                continue
            conn.execute("UPDATE worker_executions SET owner_epoch=? WHERE execution_id>=? AND execution_id<? "
                         "AND status!='terminal'", (epoch, *descendant_range(execution_id)))
            spared.append(record)
        return spared
    spared = db._execute_write(write) if records else []
    # A live worker this owner will not run has no owner left: end it now rather than let it run
    # its tools, every write refused, until its adopt grace runs out.
    kept = {record['execution_id'] for record in spared}
    for record in records:
        if record['execution_id'] not in kept:
            if alive[record['execution_id']]:
                kill_recorded(record)
            cleanup_socket_dir(record['socket'])
    return spared


def hand_off_workers(runner):
    """A zero-cut handover, before it releases ownership: hand every running detachable worker to
    the successor, as a stopping owner does (``stop_authority_turns``). The successor claims the
    epoch while this slot still finishes its other turns, and a worker still on this slot's pipe is
    not listening when the successor reattaches. A worker a Stop reached is left to settle here."""
    from gateway.session_authorities import all_authorities
    for authority in all_authorities(runner):
        for worker in list(getattr(authority, '_managed_workers', {}).values()):
            if (getattr(worker, 'detachable', False) and not worker.handed_off
                    and not worker.closed.is_set() and not worker.stop.is_set()):
                worker.hand_off()


async def resume_live_workers(authority, records):
    """Run each spared turn as its session's drain (after ``recover_local_sessions``). A turn with
    no restored session to run in, or whose resume fails, is lost as before: ``unknown``, and its
    worker ended. One record's failure never strands the rest, and a cancelled boot loses the
    records it has not started rather than leaving them running with no owner."""
    authority.detached_resumes = {}
    for index, record in enumerate(records):
        try:
            try:
                await _resume_record(authority, record)
            except Exception:  # health: allow BLE001 -- one record's failure is its own loss, never the rest's
                logger.exception('Detached managed worker %s could not be resumed', record['execution_id'])
                await _lose_unresumed(authority, record)
        except asyncio.CancelledError:
            # Shielded: a second cancellation must not strand the records still waiting. The one
            # the cancel interrupted is lost again (idempotent), whichever await it was in.
            await asyncio.shield(asyncio.ensure_future(_lose_all(authority, records[index:])))
            raise


async def _lose_all(authority, records):
    for record in records:
        await _lose_unresumed(authority, record)


async def _lose_unresumed(authority, record):
    authority.detached_resumes.pop(record['admission_id'], None)
    _forget_resuming(authority, record)
    try:
        await lose_recorded(authority, {'admission_id': record['admission_id']}, record)
    except Exception:  # health: allow BLE001 -- the worker must still end
        logger.exception('Detached managed worker %s could not be recorded lost', record['execution_id'])
        await asyncio.to_thread(kill_recorded, record)


def _forget_resuming(authority, record):
    for session_id, resuming in list(authority.detached_resuming.items()):
        if resuming is record:
            authority.detached_resuming.pop(session_id, None)


async def _resume_record(authority, record):
    from gateway.session_authority import _log_drain_failure
    from gateway.session_runtime_workers import persist_work_count
    row = await asyncio.to_thread(get_session_admission, authority.db, admission_id=record['admission_id'])
    live = authority.sessions.get(row['target_session_id'])
    if live is None or (live.task is not None and not live.task.done()):
        logger.warning('Detached managed worker %s has no session to resume into', record['execution_id'])
        await lose_recorded(authority, row, record)
        return
    authority.detached_resumes[record['admission_id']] = record
    # From here the record is durable but no worker answers a Stop: ``interrupt`` fences it itself
    # for any Stop acknowledged before the reattach handshake returns.
    authority.detached_resuming[row['target_session_id']] = record
    ref = SessionRef(authority.profile_id, row['target_session_id'])
    live.task = asyncio.create_task(_resume(authority, ref, live, row))
    live.task.add_done_callback(_log_drain_failure)
    live.task.add_done_callback(lambda task: persist_work_count(authority, task))


async def lose_recorded(authority, row, record):
    """Today's verdict for a spared turn this owner cannot run: ``unknown``, worker group ended."""
    from gateway.session_worker_reservation import lose_admission_worker
    with contextlib.suppress(RuntimeStoreError):
        await asyncio.to_thread(lose_admission_worker, authority, row, resume_scope(authority, record))
    await asyncio.to_thread(kill_recorded, record)


def kill_recorded(record):
    """SIGKILL the recorded worker's process group, only while its pid still carries its birth.
    The group signal goes only to a group this worker leads (it was spawned ``start_new_session``):
    a pid that is not its group leader is killed alone, never as another group's id."""
    import signal
    if not _worker_alive(record):
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if os.getpgid(record['pid']) == record['pid']:
            os.killpg(record['pid'], signal.SIGKILL)  # windows-footgun: ok — POSIX only (detach_enabled)
        else:
            os.kill(record['pid'], signal.SIGKILL)  # windows-footgun: ok — POSIX only (detach_enabled)


async def _resume(authority, ref, live, row):
    authority._stamp_claim(ref, live, row)
    if await authority._run_claimed(ref, live, row):
        await authority._drain(ref)


def take_resume(authority, row):
    """The spared record ``execute_managed`` reattaches to for this claim, or None (spawn)."""
    return getattr(authority, 'detached_resumes', {}).pop(row['admission_id'], None)


def has_resume(authority, row):
    """A spared worker is still waiting to resume this claim: its turn already started, so the
    gates that decide whether to start one (a removed workspace, a refused command, no viewer)
    do not re-decide it and settle the admission out from under the running worker."""
    return row['admission_id'] in getattr(authority, 'detached_resumes', {})


async def drop_unresumed(authority, row):
    """Safety net at the settlement boundary: a claim that settled without consuming its spared
    record (a route that never reaches ``execute_managed``) ends that worker instead of leaving
    it running its tools, every write refused, into a settled session. The admission keeps the
    verdict the settling route gave it; only the worker's execution is closed out."""
    record = take_resume(authority, row)
    if record is None:
        return
    _forget_resuming(authority, record)
    await asyncio.to_thread(kill_recorded, record)
    cleanup_socket_dir(record['socket'])

    def write(conn):
        conn.execute("UPDATE worker_executions SET status='terminal' WHERE execution_id=? AND status!='terminal'",
                     (record['execution_id'],))
        from hermes_state_runtime_workers import compact_terminal_receipts
        compact_terminal_receipts(conn, record['execution_id'])

    await asyncio.to_thread(authority.db._execute_write, write)


def resume_scope(authority, record):
    return {key: record[key] for key in ('session_id', 'execution_id', 'generation', 'pid', 'birth')} | {
        'epoch': authority.epoch}


class AdoptedProcess:
    """The ``subprocess.Popen`` surface ``ManagedWorker`` uses, over a reattached worker's socket.
    The worker is not this process's child: liveness and signals go through its verified birth."""

    def __init__(self, sock, record):
        self.sock, self.pid, self.birth = sock, record['pid'], record['birth']
        self.stdout, self.stdin, self.stderr = sock.makefile('rb'), sock.makefile('wb'), None
        sock.close()  # the two files keep the descriptor until both close
        self.returncode = None

    def _proc(self):
        import psutil
        from hermes_cli.process_identity import worker_birth
        try:
            proc = psutil.Process(self.pid)
            return proc if worker_birth(proc) == self.birth and proc.status() != psutil.STATUS_ZOMBIE else None
        except psutil.Error:
            return None

    def poll(self):
        if self.returncode is None and self._proc() is None:
            self.returncode = -1
        return self.returncode

    def wait(self, timeout=None):
        import psutil
        proc = self._proc()
        if proc is not None:
            try:
                proc.wait(timeout)
            except psutil.TimeoutExpired as exc:
                raise subprocess.TimeoutExpired(str(self.pid), timeout) from exc
            except psutil.Error:
                pass
        self.returncode = -1 if self.returncode is None else self.returncode
        return self.returncode

    def _signal(self, method):
        proc = self._proc()
        if proc is not None:
            with contextlib.suppress(Exception):  # health: allow BLE001 -- gone between the check and the signal
                getattr(proc, method)()

    def terminate(self):
        self._signal('terminate')

    def kill(self):
        self._signal('kill')

    def hangup(self):
        """Hand the worker to the next owner: end this side's writes; the worker reads EOF."""
        with contextlib.suppress(OSError):
            self.stdin.flush()
        with contextlib.suppress(OSError, ValueError):
            fd = os.dup(self.stdin.fileno())
            try:
                sock = socket.socket(fileno=fd)
            except OSError:
                os.close(fd)
                raise
            with sock:
                sock.shutdown(socket.SHUT_WR)


def _connect(path):
    """The worker's listener. A worker handed off a moment ago binds it only once it reads its old
    owner's EOF, so a missing or refusing socket is retried within ``HANDSHAKE_SECONDS``."""
    deadline = time.monotonic() + HANDSHAKE_SECONDS
    while True:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(HANDSHAKE_SECONDS)
        try:
            sock.connect(path)
            return sock
        except (FileNotFoundError, ConnectionRefusedError):
            sock.close()
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)  # health: allow HX013 -- bounded wait for the worker's own bind
        except BaseException:
            sock.close()
            raise


def _handshake(authority, record):
    """Connect, check the listener is the recorded worker (kernel peer pid, then its hello), and
    tell it this owner's epoch. Returns the connected socket."""
    sock = _connect(record['socket'])
    try:
        from hermes_cli.gateway_runtime_discovery import socket_peer_pid, socket_peer_uid
        # A platform without kernel peer credentials cannot prove the listener is the worker. The
        # hello's birth is the peer's own claim, so the kernel's birth for the peer pid is re-read
        # here: a process that reused the recorded pid after the boot fence is refused.
        if (socket_peer_pid(sock) != record['pid']
                or socket_peer_uid(sock) != os.getuid()  # windows-footgun: ok — POSIX only (detach_enabled)
                or not _worker_alive(record)):
            raise RuntimeStoreError('permission_denied')
        # A Stop the predecessor fenced after this owner spared the record still wins.
        with authority.db._read_ctx() as conn:
            if _fenced(conn, record['execution_id']):
                raise RuntimeStoreError('managed_worker_stopped')
        reader = sock.makefile('rb', buffering=0)  # unbuffered: nothing past the hello is consumed here
        hello = read_frame(reader)
        reader.close()
        expected = {k: record[k] for k in ('pid', 'birth', 'execution_id', 'generation')}
        if hello != {'type': 'hello', **expected}:
            raise RuntimeStoreError('permission_denied')
        sock.sendall(encode_frame({'type': 'reattached', 'epoch': authority.epoch}))
        sock.settimeout(None)
        return sock
    except BaseException:
        sock.close()
        raise


async def reattach(authority, ref, row, record, worker_class):
    """The ``ManagedWorker`` for a spared turn, registered for Stops like a spawned one."""
    try:
        sock = await asyncio.to_thread(_handshake, authority, record)
    except (OSError, ValueError, EOFError) as exc:
        raise RuntimeStoreError('managed_worker_lost') from exc
    worker = worker_class(AdoptedProcess(sock, record))
    worker.worker, worker.detachable = (record['pid'], record['birth']), True
    worker.on_stop = functools.partial(fence_stop, authority.db, record['execution_id'], record['pid'], record['birth'])
    workers = getattr(authority, '_managed_workers', None)
    if workers is None:
        workers = authority._managed_workers = {}
    workers[ref.session_id] = worker
    logger.info('Re-adopted managed worker %s pid %s (epoch %s)', record['execution_id'], record['pid'],
                authority.epoch)
    return worker
