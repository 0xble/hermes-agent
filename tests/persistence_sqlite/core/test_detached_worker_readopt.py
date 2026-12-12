"""``gateway.detached_workers``: a restarted owner keeps the turn of a managed worker that outlived
the previous owner, and only that one. A real store, real child processes."""
from contextlib import closing
import json
import os
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import psutil
import pytest

from gateway.session_authority import admission_row
from hermes_cli.process_identity import worker_birth
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.workers._receipt import mutate_worker_execution
from persistence_assembly import open_persistence, profile_scope
from tests.fakes.runtime_owner import begin_runtime_epoch
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_session


def _open(tmp_path):
    return open_persistence(profile_scope(home=tmp_path))


def _owner(store, **fields):
    """The authority surface the detached-worker functions read: its storage handle and epoch."""
    return SimpleNamespace(persistence=store, **fields)


def _hello(process):
    return {'type': 'hello', 'pid': process.pid, 'birth': worker_birth(psutil.Process(process.pid)),
            'ancestors': [os.getpid()]}


def _reserve(tmp_path, db, *, detach):
    from gateway.session_worker_reservation import reserve_admission_worker
    seed_session(db, 'owned', 'cli')
    epoch = begin_runtime_epoch(db, instance_id='first')
    owner = _owner(db, epoch=epoch, profile_id=str(tmp_path), _require_admission_open=lambda: None)
    db.admissions.admit(epoch=epoch, principal_id='human', session_id='owned', request_id='turn', payload={})
    row = admission_row(db.admissions.claim(epoch=epoch, session_id='owned'))
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    scope = reserve_admission_worker(owner, admission_id=row['admission_id'], process=child, principal_id='human',
                                     hello=_hello(child), worker_subject='uid:1',
                                     detach_socket=str(tmp_path / 'w.sock') if detach else None)
    return row, child, scope


def _restart(tmp_path, db):
    """What the next owner's boot does (``initialize_session_authority``) before any FIFO runs."""
    from gateway.session_detached_workers import spare_live_workers
    epoch = begin_runtime_epoch(db, instance_id='second')
    spared = spare_live_workers(_owner(db), epoch)
    db.admissions.recover(epoch=epoch)
    return epoch, spared


def _adopt(db, epoch, scope):
    from persistence.authority.vocabulary import admission_fingerprint
    identity = {k: v for k, v in scope.items() if k != 'epoch'}
    claim = admission_fingerprint(canonical_target=scope['session_id'], payload=identity | {'principal': 'uid:1'})
    return db.worker_executions.adopt(epoch=epoch, execution_id=scope['execution_id'], session_id=scope['session_id'],
                                      generation=scope['generation'], adoption_secret=claim)


def _read_one(db, sql, params=()):
    return raw_holder(db)._read_one(sql, params)


@pytest.mark.platforms("linux", "macos")
def test_a_live_detached_worker_keeps_its_turn_across_an_owner_restart(tmp_path):
    with closing(_open(tmp_path)) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=True)
        try:
            epoch, spared = _restart(tmp_path, db)
            assert [r['pid'] for r in spared] == [child.pid]
            assert _read_one(db, 'SELECT status,owner_epoch FROM session_admissions')[:] == ('started', epoch)
            # The worker's own handshake with the new owner now passes, and its finish settles the execution.
            assert _adopt(db, epoch, scope).owner_epoch == epoch
            mutate_worker_execution(raw_holder(db), epoch=epoch, execution_id=scope['execution_id'],
                                    session_id=scope['session_id'], generation=scope['generation'], sequence=1, operation='execution.finish', payload={})
            assert _read_one(db, 'SELECT status FROM worker_executions')[0] == 'terminal'
            assert _read_one(db, "SELECT COUNT(*) FROM state_meta WHERE key LIKE 'gateway.detached_worker.v1.%'")[0] == 0
        finally:
            child.kill()
            child.wait(timeout=5)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize('detach', [False, True], ids=['legacy', 'detached-but-dead'])
def test_a_dead_or_undeclared_worker_is_still_unknown_after_a_restart(tmp_path, detach):
    with closing(_open(tmp_path)) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=detach)
        if detach:
            child.kill()
            child.wait(timeout=5)
        try:
            epoch, spared = _restart(tmp_path, db)
            assert spared == []
            assert _read_one(db, 'SELECT status FROM session_admissions')[0] == 'unknown'
            with pytest.raises(AuthorityRefusal, match='stale_epoch'):
                _adopt(db, epoch, scope)
            assert _read_one(db, "SELECT COUNT(*) FROM state_meta WHERE key LIKE 'gateway.detached_worker.v1.%'")[0] == 0
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize('stopped', [False, True], ids=['running', 'user-stopped'])
def test_a_stop_the_old_owner_sent_survives_its_crash(tmp_path, stopped):
    """A Stop lives in the owner's memory. When that owner crashes before the stopped worker ends,
    the next owner must not re-adopt the turn: the worker group ends and the admission is
    ``unknown``. A worker nobody stopped is still re-adopted."""
    import io
    import threading
    from gateway.session_detached_workers import fence_stop
    from gateway.session_managed_worker import ManagedWorker
    from tests.waiting import wait_until
    with closing(_open(tmp_path)) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=True)
        sent = threading.Event()

        class _Pipe(io.BytesIO):
            def flush(self):
                sent.set()

        worker = ManagedWorker(SimpleNamespace(pid=child.pid, stdin=_Pipe(), stdout=None, stderr=None,
                                               poll=lambda: None))
        worker.detachable = True
        worker.on_stop = lambda: fence_stop(_owner(db), scope['execution_id'], scope['pid'], scope['birth'])
        worker.writer.start()
        try:
            if stopped:
                worker.interrupt('user Stop')
                assert sent.wait(10)  # the Stop went out, and the old owner then dies with it unsettled
            worker.closed.set()
            worker.writer.join(timeout=5)
            epoch, spared = _restart(tmp_path, db)
            if not stopped:
                assert [r['pid'] for r in spared] == [child.pid]
                return
            assert spared == []
            assert _read_one(db, 'SELECT status FROM session_admissions')[0] == 'unknown'
            with pytest.raises(AuthorityRefusal, match='stale_epoch'):
                _adopt(db, epoch, scope)
            assert wait_until(lambda: child.poll() is not None, timeout=10)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize('source', ['user', 'system'])
def test_a_user_stop_after_hand_off_still_fences_the_worker(tmp_path, source):
    """A handed-off worker stays adopted on the predecessor until its drain settles, so a person's
    Stop can still resolve it as the turn's agent. That Stop cannot travel as a frame any more: the
    record is fenced and the group ended, so the successor never re-adopts the stopped turn. A
    system stop (the predecessor's own shutdown) leaves the handed-off worker to the successor."""
    from agent.interrupt_compat import request_hard_interrupt
    from gateway.session_detached_workers import fence_stop
    from gateway.session_managed_worker import ManagedWorker
    from tests.waiting import wait_until
    with closing(_open(tmp_path)) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=True)
        worker = ManagedWorker(SimpleNamespace(pid=child.pid, stdin=open(os.devnull, 'wb'), stdout=None,
                                               stderr=None, poll=lambda: None))
        worker.worker, worker.detachable = (scope['pid'], scope['birth']), True
        worker.on_stop = lambda: fence_stop(_owner(db), scope['execution_id'], scope['pid'], scope['birth'])
        worker.hand_off()
        try:
            if source == 'user':
                assert request_hard_interrupt(worker) is True
                assert wait_until(lambda: child.poll() is not None, timeout=10)
            else:
                assert request_hard_interrupt(worker, 'Profile stopping', tool_reason='gateway shutdown',
                                              interrupt_source='system') is True
            epoch, spared = _restart(tmp_path, db)
            if source == 'system':
                assert [r['pid'] for r in spared] == [child.pid]
                return
            assert spared == []
            assert _read_one(db, 'SELECT status FROM session_admissions')[0] == 'unknown'
            with pytest.raises(AuthorityRefusal, match='stale_epoch'):
                _adopt(db, epoch, scope)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


@pytest.mark.platforms("linux", "macos")
def test_a_stop_fence_written_during_boot_still_fences(tmp_path, monkeypatch):
    """The zero-cut predecessor still serves while the successor boots: a fence landing after the
    boot fence read its records, but before it spares them, still keeps the worker from the
    successor."""
    import gateway.session_detached_workers as detached
    with closing(_open(tmp_path)) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=True)
        alive = detached._worker_alive

        def alive_then_fenced(record):
            verdict = alive(record)
            raw_holder(db)._execute_write(lambda conn: conn.execute(
                "UPDATE state_meta SET value=json_set(value,'$.stopped',json('true')) WHERE key=?",
                (detached.RECORD_PREFIX + record['execution_id'],)))
            return verdict

        monkeypatch.setattr(detached, '_worker_alive', alive_then_fenced)
        try:
            epoch, spared = _restart(tmp_path, db)
            assert spared == []
            assert _read_one(db, 'SELECT status FROM session_admissions')[0] == 'unknown'
            with pytest.raises(AuthorityRefusal, match='stale_epoch'):
                _adopt(db, epoch, scope)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


class _Reattaching:
    """The worker's ``DetachableChannel`` as ``DetachedRPC`` sees it: the owner went away, and the
    next owner's boot ran (``_restart``) and reattached with its epoch before the resend."""

    def __init__(self, restart):
        self.restart, self.attachments, self.epoch = restart, 0, None

    def await_reattach(self, seen):
        if self.attachments:  # one owner restart; a second refusal is final
            return False
        self.epoch, _spared = self.restart()
        self.attachments += 1
        return True


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize('committed', [False, True], ids=['before-commit', 'committed-unanswered'])
def test_a_persist_that_straddles_an_owner_restart_lands_once_under_the_new_owner(tmp_path, monkeypatch, committed):
    """The resend of a ``worker.persist`` cut off by an owner restart is adopted by the new owner:
    the same execution, sequence and digest, one transcript mutation and receipt, and the original
    admission settles. Without a detached record the same resend is refused ``stale_epoch``."""
    from agent.managed_worker_detach import DetachedRPC
    from agent.runtime_session_store import RuntimeSessionStore, WorkerOwnerLinkLost
    monkeypatch.setattr('agent.managed_worker_detach.REATTACH_SERVE_SECONDS', 0)
    with closing(_open(tmp_path)) as db:
        row, child, scope = _reserve(tmp_path, db, detach=True)
        sends = []

        def owner(method, **params):
            assert method == 'worker.persist'
            sends.append((params['epoch'], params['sequence']))
            if len(sends) == 1:
                if committed:  # the old owner wrote it, then went away before answering
                    mutate_worker_execution(raw_holder(db), **params)
                raise WorkerOwnerLinkLost('owner_link_lost: ConnectionResetError')
            return mutate_worker_execution(raw_holder(db), **params)

        channel = _Reattaching(lambda: _restart(tmp_path, db))
        worker_scope = {key: scope[key] for key in ('epoch', 'session_id', 'execution_id', 'generation')}
        store = RuntimeSessionStore(DetachedRPC(owner, channel), worker_scope, tmp_path / 'outbox')
        try:
            assert store.append_messages_batch('owned', [{'role': 'assistant', 'content': 'held write'}]) == 1
            store.finish()
        finally:
            store.close()
            child.kill()
            child.wait(timeout=5)
        new_epoch = channel.epoch
        assert sends == [(scope['epoch'], 1), (new_epoch, 1), (new_epoch, 2)]
        assert [m['content'] for m in transcript_rows(db, 'owned')] == ['held write']
        assert _read_one(db, 'SELECT status,owner_epoch,last_sequence FROM worker_executions')[:] == (
            'terminal', new_epoch, 2)
        db.admissions.settle(epoch=new_epoch, admission_id=row['admission_id'], generation=row['generation'],
                             outcome='completed', result={'final_response': 'done'})
        settled = db.admissions.get(admission_id=row['admission_id'])
        assert (settled.status, settled.outcome) == ('terminal', 'completed')


@pytest.mark.platforms("linux", "macos")
def test_a_session_interrupt_on_a_handed_off_worker_ends_it_after_the_spare(tmp_path):
    """``session.interrupt`` tries ``interrupt_managed`` first, and a handed-off worker stays
    registered there until its drain settles. Once the successor has already spared it, a Stop
    frame into the closed stream would reach nobody: the worker is ended before the Stop is
    acknowledged, and its record is fenced."""
    from gateway.session_contract import SessionActor, SessionRef
    from gateway.session_detached_workers import RECORD_PREFIX, fence_stop
    from gateway.session_managed_worker import ManagedWorker, interrupt_managed
    from tests.waiting import wait_until
    with closing(_open(tmp_path)) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=True)
        worker = ManagedWorker(SimpleNamespace(pid=child.pid, stdin=open(os.devnull, 'wb'), stdout=None,
                                               stderr=None, poll=lambda: None))
        worker.worker, worker.detachable = (scope['pid'], scope['birth']), True
        worker.on_stop = lambda: fence_stop(_owner(db), scope['execution_id'], scope['pid'], scope['birth'])
        worker.hand_off()
        authority = SimpleNamespace(_managed_workers={'owned': worker}, authorize=lambda *a: None,
                                    check_approval_generation=lambda *a: None)
        try:
            _epoch, spared = _restart(tmp_path, db)
            assert [r['pid'] for r in spared] == [child.pid]
            actor = SessionActor('human', 'p', frozenset({'session:control'}), 'cli')
            assert interrupt_managed(authority, actor, SessionRef('p', 'owned'), scope['generation']) is True
            assert child.poll() is not None or wait_until(lambda: child.poll() is not None, timeout=10)
            assert wait_until(lambda: _read_one(db,
                "SELECT json_extract(value,'$.stopped') FROM state_meta WHERE key=?",
                (RECORD_PREFIX + scope['execution_id'],))[0] == 1, timeout=10)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


# A listener on the recorded socket that claims, in its hello, the identity it reads from stdin.
_CLAIMANT = r"""
import json, os, socket, sys
claim = json.loads(sys.stdin.readline())
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(sys.argv[1])
server.listen(1)
print('ready', flush=True)
conn, _ = server.accept()
conn.sendall(json.dumps({'type': 'hello', 'pid': os.getpid(), **claim}).encode() + b'\n')
conn.recv(4096)
"""


@pytest.mark.platforms("linux", "macos")
def test_handshake_retries_until_a_handed_off_worker_is_listening(tmp_path, monkeypatch):
    """Zero-cut promotion: the successor claims the epoch while the predecessor's worker is still
    on its pipe and not yet listening. A single connect fails ENOENT and the live worker would be
    killed as lost, so the handshake retries within its window until the worker binds."""
    import socket as socket_module
    import threading
    from gateway.control_socket import _private_runtime_dir
    from gateway.session_detached_workers import _handshake
    short = tempfile.mkdtemp(prefix='hmw-', dir=_private_runtime_dir() or tempfile.gettempdir())
    path = os.path.join(short, 'w.sock')
    child = subprocess.Popen([sys.executable, '-c', _CLAIMANT, path], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    missed = threading.Event()
    real_socket = socket_module.socket

    class _NotYetListening(real_socket):
        def connect(self, address):
            if not missed.is_set():
                missed.set()
                raise FileNotFoundError(address)  # the worker has not bound its socket yet
            return super().connect(address)

    try:
        birth = worker_birth(psutil.Process(child.pid))
        record = {'pid': child.pid, 'birth': birth, 'execution_id': 'admission-worker:x',
                  'generation': 1, 'socket': path}
        child.stdin.write(json.dumps({k: record[k] for k in ('birth', 'execution_id', 'generation')}).encode() + b'\n')
        child.stdin.close()
        assert child.stdout.readline() == b'ready\n'
        monkeypatch.setattr(socket_module, 'socket', _NotYetListening)
        with closing(_open(tmp_path)) as db:
            _handshake(_owner(db, epoch=2), record).close()
        assert missed.is_set()
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        shutil.rmtree(short, ignore_errors=True)


def test_a_zero_cut_handover_hands_off_only_running_detachable_workers():
    """The predecessor hands every running detachable worker to the successor before the
    successor reattaches at its epoch claim. A worker a Stop reached, one already handed off,
    a closed one and a non-detachable one stay with the predecessor."""
    import asyncio
    import threading
    from gateway.session_detached_workers import hand_off_workers
    handed = []

    def fake_worker(name, **overrides):
        worker = SimpleNamespace(detachable=True, handed_off=False, closed=threading.Event(),
                                 stop=asyncio.Event(), hand_off=lambda: handed.append(name))
        for key, value in overrides.items():
            setattr(worker, key, value)
        return worker

    stopped = fake_worker('stopped')
    stopped.stop.set()
    closed = fake_worker('closed')
    closed.closed.set()
    authority = SimpleNamespace(_managed_workers={
        'a': fake_worker('running'), 'b': stopped, 'c': closed,
        'd': fake_worker('already', handed_off=True), 'e': fake_worker('plain', detachable=False)})
    hand_off_workers(SimpleNamespace(session_authority=authority))
    assert handed == ['running']


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize('reused', [False, True], ids=['original', 'pid-reused'])
def test_reattach_proves_the_peer_is_the_recorded_process_not_just_its_pid(tmp_path, reused):
    """The hello's birth is the peer's own word. A process holding the recorded pid under another
    kernel birth (the recorded worker died and its pid was reused) is refused even when its hello
    echoes the recorded identity; the recorded process itself is reattached."""
    from gateway.control_socket import _private_runtime_dir
    from gateway.session_detached_workers import _handshake
    short = tempfile.mkdtemp(prefix='hmw-', dir=_private_runtime_dir() or tempfile.gettempdir())  # sun_path limit
    path = os.path.join(short, 'w.sock')
    child = subprocess.Popen([sys.executable, '-c', _CLAIMANT, path], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        birth = worker_birth(psutil.Process(child.pid))
        record = {'pid': child.pid, 'birth': birth - 3600 if reused else birth,
                  'execution_id': 'admission-worker:x', 'generation': 1, 'socket': path}
        child.stdin.write(json.dumps({k: record[k] for k in ('birth', 'execution_id', 'generation')}).encode() + b'\n')
        child.stdin.close()
        assert child.stdout.readline() == b'ready\n'
        with closing(_open(tmp_path)) as db:
            if reused:
                with pytest.raises(AuthorityRefusal, match='permission_denied'):
                    _handshake(_owner(db, epoch=2), record)
            else:
                _handshake(_owner(db, epoch=2), record).close()
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        shutil.rmtree(short, ignore_errors=True)


@pytest.mark.platforms("linux", "macos")
def test_reattach_refuses_a_worker_fenced_after_it_was_spared(tmp_path):
    """The predecessor keeps serving while the successor boots: a Stop fence it writes after the
    spare transaction is still read at the handshake, so the stopped turn is never reattached."""
    from gateway.control_socket import _private_runtime_dir
    from gateway.session_detached_workers import RECORD_PREFIX, _handshake
    short = tempfile.mkdtemp(prefix='hmw-', dir=_private_runtime_dir() or tempfile.gettempdir())
    path = os.path.join(short, 'w.sock')
    child = subprocess.Popen([sys.executable, '-c', _CLAIMANT, path], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        record = {'pid': child.pid, 'birth': worker_birth(psutil.Process(child.pid)),
                  'execution_id': 'admission-worker:x', 'generation': 1, 'socket': path}
        child.stdin.write(json.dumps({k: record[k] for k in ('birth', 'execution_id', 'generation')}).encode() + b'\n')
        child.stdin.close()
        assert child.stdout.readline() == b'ready\n'
        with closing(_open(tmp_path)) as db:
            raw_holder(db)._execute_write(lambda conn: conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)', (
                RECORD_PREFIX + record['execution_id'], json.dumps({**record, 'stopped': True}))))
            with pytest.raises(AuthorityRefusal, match='managed_worker_stopped'):
                _handshake(_owner(db, epoch=2), record)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        shutil.rmtree(short, ignore_errors=True)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize('value', ['not json', '[]', '{"pid": 1}', '{"execution_id": "x"}'],
                         ids=['bad-json', 'not-a-dict', 'missing-fields', 'wrong-types'])
def test_a_malformed_detached_record_is_dropped_never_a_boot_failure(tmp_path, value):
    """The epoch claim runs spare_live_workers over a row a bug or a hand edit could corrupt:
    it is dropped, the claim proceeds, and it does not brick every later owner."""
    from gateway.session_detached_workers import spare_live_workers
    from persistence.sqlite.workers._runtime_workers import DETACHED_RECORD_PREFIX
    db = _open(tmp_path)
    try:
        begin_runtime_epoch(db, instance_id='first')
        raw_holder(db)._execute_write(lambda conn: conn.execute(
            'INSERT INTO state_meta(key,value) VALUES(?,?)', (DETACHED_RECORD_PREFIX + 'admission-worker:x', value)))
        epoch = begin_runtime_epoch(db, instance_id='second')
        assert spare_live_workers(_owner(db), epoch) == []
        assert _read_one(db, "SELECT COUNT(*) FROM state_meta WHERE key LIKE 'gateway.detached_worker.v1.%'")[0] == 0
    finally:
        db.close()


@pytest.mark.platforms("linux", "macos")
def test_kill_recorded_ends_a_worker_that_does_not_lead_its_group():
    """killpg(recorded pid) assumes pid == pgid; a worker that is not its group leader is
    killed alone, so the signal can neither miss it nor land on an unrelated group."""
    from gateway.session_detached_workers import kill_recorded
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert os.getpgid(child.pid) != child.pid
        kill_recorded({'pid': child.pid, 'birth': worker_birth(psutil.Process(child.pid))})
        child.wait(timeout=5)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


@pytest.mark.platforms("linux", "macos")
def test_a_claim_that_settles_without_its_spared_worker_ends_it(tmp_path):
    """drop_unresumed is the settlement-boundary net: the worker is ended and its execution
    closed out, while the admission keeps the verdict the settling route gives it."""
    import asyncio
    import time
    from gateway.session_detached_workers import drop_unresumed
    db = _open(tmp_path)
    row, child, _scope = _reserve(tmp_path, db, detach=True)
    try:
        _epoch, spared = _restart(tmp_path, db)
        authority = _owner(db, detached_resumes={row['admission_id']: spared[0]})
        asyncio.run(drop_unresumed(authority, row))
        assert authority.detached_resumes == {}
        deadline = time.monotonic() + 5
        while child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert child.poll() is not None, 'the unresumed worker outlived its claim settlement'
        assert _read_one(db, 'SELECT status FROM worker_executions')[0] == 'terminal'
        assert _read_one(db, 'SELECT status FROM session_admissions')[0] == 'started'  # not re-verdicted
        assert _read_one(db, "SELECT COUNT(*) FROM state_meta WHERE key LIKE 'gateway.detached_worker.v1.%'")[0] == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        db.close()
