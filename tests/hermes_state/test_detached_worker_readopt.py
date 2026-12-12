"""``gateway.detached_workers``: a restarted owner keeps the turn of a managed worker that outlived
the previous owner, and only that one. Real SessionDB, real child processes."""
from contextlib import closing
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import psutil
import pytest

from hermes_cli.process_identity import worker_birth
from hermes_state import SessionDB
from hermes_state_runtime import (
    RuntimeStoreError, admit_session_input, claim_session_input, recover_session_inputs,
)
from tests.fakes.runtime_owner import begin_runtime_epoch


def _hello(process):
    return {'type': 'hello', 'pid': process.pid, 'birth': worker_birth(psutil.Process(process.pid)),
            'ancestors': [os.getpid()]}


def _reserve(tmp_path, db, *, detach):
    from gateway.session_worker_reservation import reserve_admission_worker
    db.create_session('owned', 'cli')
    epoch = begin_runtime_epoch(db, instance_id='first')
    owner = SimpleNamespace(db=db, epoch=epoch, profile_id=str(tmp_path), _require_admission_open=lambda: None)
    admit_session_input(db, epoch=epoch, principal_id='human', session_id='owned', request_id='turn', payload={})
    row = claim_session_input(db, epoch=epoch, session_id='owned')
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
    spared = spare_live_workers(db, epoch)
    recover_session_inputs(db, epoch=epoch)
    return epoch, spared


def _adopt(db, epoch, scope):
    from hermes_state_runtime import adopt_worker_execution
    from gateway.session_admission import admission_fingerprint
    identity = {k: v for k, v in scope.items() if k != 'epoch'}
    claim = admission_fingerprint(canonical_target=scope['session_id'], payload=identity | {'principal': 'uid:1'})
    return adopt_worker_execution(db, epoch=epoch, execution_id=scope['execution_id'], session_id=scope['session_id'],
                                  generation=scope['generation'], adoption_secret=claim)


@pytest.mark.platforms("linux", "macos")
def test_a_live_detached_worker_keeps_its_turn_across_an_owner_restart(tmp_path):
    from hermes_state_runtime import mutate_worker_execution
    with closing(SessionDB(tmp_path / 'state.db')) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=True)
        try:
            epoch, spared = _restart(tmp_path, db)
            assert [r['pid'] for r in spared] == [child.pid]
            assert db._read_one('SELECT status,owner_epoch FROM session_admissions')[:] == ('started', epoch)
            # The worker's own handshake with the new owner now passes, and its finish settles the execution.
            assert _adopt(db, epoch, scope)['owner_epoch'] == epoch
            mutate_worker_execution(db, epoch=epoch, execution_id=scope['execution_id'], session_id=scope['session_id'],
                                    generation=scope['generation'], sequence=1, operation='execution.finish', payload={})
            assert db._read_one('SELECT status FROM worker_executions')[0] == 'terminal'
            assert db._read_one("SELECT COUNT(*) FROM state_meta WHERE key LIKE 'gateway.detached_worker.v1.%'")[0] == 0
        finally:
            child.kill()
            child.wait(timeout=5)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize('detach', [False, True], ids=['legacy', 'detached-but-dead'])
def test_a_dead_or_undeclared_worker_is_still_unknown_after_a_restart(tmp_path, detach):
    with closing(SessionDB(tmp_path / 'state.db')) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=detach)
        if detach:
            child.kill()
            child.wait(timeout=5)
        try:
            epoch, spared = _restart(tmp_path, db)
            assert spared == []
            assert db._read_one('SELECT status FROM session_admissions')[0] == 'unknown'
            with pytest.raises(RuntimeStoreError, match='stale_epoch'):
                _adopt(db, epoch, scope)
            assert db._read_one("SELECT COUNT(*) FROM state_meta WHERE key LIKE 'gateway.detached_worker.v1.%'")[0] == 0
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
    with closing(SessionDB(tmp_path / 'state.db')) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=True)
        sent = threading.Event()

        class _Pipe(io.BytesIO):
            def flush(self):
                sent.set()

        worker = ManagedWorker(SimpleNamespace(pid=child.pid, stdin=_Pipe(), stdout=None, stderr=None,
                                               poll=lambda: None))
        worker.detachable = True
        worker.on_stop = lambda: fence_stop(db, scope['execution_id'], scope['pid'], scope['birth'])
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
            assert db._read_one('SELECT status FROM session_admissions')[0] == 'unknown'
            with pytest.raises(RuntimeStoreError, match='stale_epoch'):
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
    with closing(SessionDB(tmp_path / 'state.db')) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=True)
        worker = ManagedWorker(SimpleNamespace(pid=child.pid, stdin=open(os.devnull, 'wb'), stdout=None,
                                               stderr=None, poll=lambda: None))
        worker.worker, worker.detachable = (scope['pid'], scope['birth']), True
        worker.on_stop = lambda: fence_stop(db, scope['execution_id'], scope['pid'], scope['birth'])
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
            assert db._read_one('SELECT status FROM session_admissions')[0] == 'unknown'
            with pytest.raises(RuntimeStoreError, match='stale_epoch'):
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
    with closing(SessionDB(tmp_path / 'state.db')) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=True)
        alive = detached._worker_alive

        def alive_then_fenced(record):
            verdict = alive(record)
            db._execute_write(lambda conn: conn.execute(
                "UPDATE state_meta SET value=json_set(value,'$.stopped',json('true')) WHERE key=?",
                (detached.RECORD_PREFIX + record['execution_id'],)))
            return verdict

        monkeypatch.setattr(detached, '_worker_alive', alive_then_fenced)
        try:
            epoch, spared = _restart(tmp_path, db)
            assert spared == []
            assert db._read_one('SELECT status FROM session_admissions')[0] == 'unknown'
            with pytest.raises(RuntimeStoreError, match='stale_epoch'):
                _adopt(db, epoch, scope)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


class _Reattaching:
    """The worker's ``DetachableChannel`` as ``DetachedRPC`` sees it: the owner went away, and the
    next owner's boot ran (``_restart``) and reattached with its epoch before the resend."""

    def __init__(self, restart):
        self.restart, self.attachments, self.epoch, self.reattached_at = restart, 0, None, None

    def await_reattach(self, seen):
        if self.attachments:  # one owner restart; a second refusal is final
            return False
        self.epoch, _spared = self.restart()
        self.attachments += 1
        self.reattached_at = time.monotonic()
        return True


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize('committed', [False, True], ids=['before-commit', 'committed-unanswered'])
def test_a_persist_that_straddles_an_owner_restart_lands_once_under_the_new_owner(tmp_path, monkeypatch, committed):
    """The resend of a ``worker.persist`` cut off by an owner restart is adopted by the new owner:
    the same execution, sequence and digest, one transcript mutation and receipt, and the original
    admission settles. Without a detached record the same resend is refused ``stale_epoch``."""
    from agent.managed_worker_detach import DetachedRPC
    from agent.runtime_session_store import RuntimeSessionStore, WorkerOwnerLinkLost
    from hermes_state_runtime import get_session_admission, mutate_worker_execution, settle_session_input
    monkeypatch.setattr('agent.managed_worker_detach.REATTACH_SERVE_SECONDS', 0)
    with closing(SessionDB(tmp_path / 'state.db')) as db:
        row, child, scope = _reserve(tmp_path, db, detach=True)
        sends = []

        def owner(method, **params):
            assert method == 'worker.persist'
            sends.append((params['epoch'], params['sequence']))
            if len(sends) == 1:
                if committed:  # the old owner wrote it, then went away before answering
                    mutate_worker_execution(db, **params)
                raise WorkerOwnerLinkLost('owner_link_lost: ConnectionResetError')
            return mutate_worker_execution(db, **params)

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
        assert [m['content'] for m in db.get_messages('owned')] == ['held write']
        assert db._read_one('SELECT status,owner_epoch,last_sequence FROM worker_executions')[:] == (
            'terminal', new_epoch, 2)
        settle_session_input(db, epoch=new_epoch, admission_id=row['admission_id'], generation=row['generation'],
                             outcome='completed', result={'final_response': 'done'})
        settled = get_session_admission(db, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'completed')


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
    with closing(SessionDB(tmp_path / 'state.db')) as db:
        _row, child, scope = _reserve(tmp_path, db, detach=True)
        worker = ManagedWorker(SimpleNamespace(pid=child.pid, stdin=open(os.devnull, 'wb'), stdout=None,
                                               stderr=None, poll=lambda: None))
        worker.worker, worker.detachable = (scope['pid'], scope['birth']), True
        worker.on_stop = lambda: fence_stop(db, scope['execution_id'], scope['pid'], scope['birth'])
        worker.hand_off()
        authority = SimpleNamespace(_managed_workers={'owned': worker}, authorize=lambda *a: None,
                                    check_approval_generation=lambda *a: None)
        try:
            _epoch, spared = _restart(tmp_path, db)
            assert [r['pid'] for r in spared] == [child.pid]
            actor = SessionActor('human', 'p', frozenset({'session:control'}), 'cli')
            assert interrupt_managed(authority, actor, SessionRef('p', 'owned'), scope['generation']) is True
            assert child.poll() is not None or wait_until(lambda: child.poll() is not None, timeout=10)
            assert wait_until(lambda: db._read_one(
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
        with closing(SessionDB(tmp_path / 'state.db')) as db:
            _handshake(SimpleNamespace(epoch=2, db=db), record).close()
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
        with closing(SessionDB(tmp_path / 'state.db')) as db:
            if reused:
                with pytest.raises(RuntimeStoreError, match='permission_denied'):
                    _handshake(SimpleNamespace(epoch=2, db=db), record)
            else:
                _handshake(SimpleNamespace(epoch=2, db=db), record).close()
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
        with closing(SessionDB(tmp_path / 'state.db')) as db:
            db._execute_write(lambda conn: conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)', (
                RECORD_PREFIX + record['execution_id'], json.dumps({**record, 'stopped': True}))))
            with pytest.raises(RuntimeStoreError, match='managed_worker_stopped'):
                _handshake(SimpleNamespace(epoch=2, db=db), record)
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
    from hermes_state_runtime_workers import DETACHED_RECORD_PREFIX
    db = SessionDB(tmp_path / 'state.db')
    try:
        begin_runtime_epoch(db, instance_id='first')
        db._execute_write(lambda conn: conn.execute(
            'INSERT INTO state_meta(key,value) VALUES(?,?)', (DETACHED_RECORD_PREFIX + 'admission-worker:x', value)))
        epoch = begin_runtime_epoch(db, instance_id='second')
        assert spare_live_workers(db, epoch) == []
        assert db._read_one("SELECT COUNT(*) FROM state_meta WHERE key LIKE 'gateway.detached_worker.v1.%'")[0] == 0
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
    db = SessionDB(tmp_path / 'state.db')
    row, child, _scope = _reserve(tmp_path, db, detach=True)
    try:
        _epoch, spared = _restart(tmp_path, db)
        authority = SimpleNamespace(db=db, detached_resumes={row['admission_id']: spared[0]}, detached_resuming={})
        asyncio.run(drop_unresumed(authority, row))
        assert authority.detached_resumes == {}
        deadline = time.monotonic() + 5
        while child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert child.poll() is not None, 'the unresumed worker outlived its claim settlement'
        assert db._read_one('SELECT status FROM worker_executions')[0] == 'terminal'
        assert db._read_one('SELECT status FROM session_admissions')[0] == 'started'  # not re-verdicted
        assert db._read_one("SELECT COUNT(*) FROM state_meta WHERE key LIKE 'gateway.detached_worker.v1.%'")[0] == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        db.close()


@pytest.mark.platforms("linux", "macos")
def test_one_record_that_cannot_resume_never_strands_the_rest(tmp_path, monkeypatch):
    """``resume_live_workers`` is the only place the spared turns start: a record that raises is
    its own loss (worker ended, admission unknown) and the records after it still resume."""
    import asyncio
    import gateway.session_detached_workers as detached
    from tests.waiting import wait_until
    doomed = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    healthy = SimpleNamespace(task=None)
    resumed, lost = [], []

    def record(admission_id, child):
        return {'admission_id': admission_id, 'execution_id': 'e-' + admission_id, 'session_id': 's-' + admission_id,
                'generation': 1, 'pid': child.pid, 'birth': worker_birth(psutil.Process(child.pid)),
                'socket': str(tmp_path / (admission_id + '.sock'))}

    def admission(_db, *, admission_id):
        if admission_id == 'bad':
            raise RuntimeError('unreadable admission')
        return {'admission_id': admission_id, 'target_session_id': 's'}

    async def resume(_authority, _ref, _live, row):
        resumed.append(row['admission_id'])

    async def lose(_authority, row, rec):
        lost.append(row['admission_id'])
        await asyncio.to_thread(detached.kill_recorded, rec)
    monkeypatch.setattr(detached, 'get_session_admission', admission)
    monkeypatch.setattr(detached, '_resume', resume)
    monkeypatch.setattr(detached, 'lose_recorded', lose)
    authority = SimpleNamespace(db=None, profile_id='p', sessions={'s': healthy}, detached_resuming={})
    survivor = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    try:
        async def run():
            await detached.resume_live_workers(authority, [record('bad', doomed), record('good', survivor)])
            await healthy.task
        asyncio.run(run())
        assert lost == ['bad'] and resumed == ['good']
        assert set(authority.detached_resumes) == {'good'}
        assert wait_until(lambda: doomed.poll() is not None, timeout=10)
    finally:
        for child in (doomed, survivor):
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.asyncio
async def test_a_stop_is_acknowledged_only_after_its_fence_committed(tmp_path, monkeypatch):
    """The Stop the authority acknowledges must already be durable: an owner crash right after the
    ack otherwise lets the next owner re-adopt the turn the user stopped (the control writer, which
    used to be the only committer, had not run yet)."""
    import asyncio
    import threading
    from gateway.session_managed_worker import ManagedWorker
    from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit
    from gateway import session_finite

    db, authority = _authority(tmp_path, monkeypatch)
    fenced, release, started = threading.Event(), threading.Event(), threading.Event()
    adopted, stopped = asyncio.Event(), asyncio.Event()
    worker = ManagedWorker(SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO(), stdout=None,
                                           stderr=None, poll=lambda: None))  # control writer never started

    def fence():
        started.set()
        assert release.wait(10)
        fenced.set()
    worker.on_stop = fence

    async def execute(authority, ref, row):
        authority.adopt_agent(ref.session_id, row['generation'], worker)
        adopted.set()
        await asyncio.wait_for(stopped.wait(), 15)
        return 'done'
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    with db:
        await _submit(authority, 'turn')
        await asyncio.wait_for(adopted.wait(), 5)
        interrupt = asyncio.create_task(authority.interrupt(ACTOR, REF, authority._handle(REF).execution_generation))
        assert await asyncio.to_thread(started.wait, 10)  # the fence is mid-commit
        assert not interrupt.done() and not fenced.is_set()
        release.set()
        await asyncio.wait_for(interrupt, 10)
        assert fenced.is_set()
        stopped.set()
        await asyncio.wait_for(authority.sessions['s'].task, 5)
        worker.closed.set()


@pytest.mark.platforms("linux", "macos")
@pytest.mark.asyncio
async def test_a_stop_during_the_reservation_gap_is_acknowledged_only_after_the_fence(tmp_path, monkeypatch):
    """The detach record is durable before the worker's fence is armed (reservation, then bootstrap
    awaits). A Stop acknowledged in that gap found no fence to commit and returned at once, so an
    owner crash right after re-adopted the stopped turn: the ack must wait for the fence."""
    import asyncio
    import threading
    from gateway.session_managed_worker import ManagedWorker
    from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit
    from gateway import session_finite

    db, authority = _authority(tmp_path, monkeypatch)
    fenced = threading.Event()
    adopted, stopped = asyncio.Event(), asyncio.Event()
    worker = ManagedWorker(SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO(), stdout=None,
                                           stderr=None, poll=lambda: None))
    worker.expect_fence()  # reserved, fence not armed yet
    worker_fence = fenced.set

    async def execute(authority, ref, row):
        authority.adopt_agent(ref.session_id, row['generation'], worker)
        adopted.set()
        await asyncio.wait_for(stopped.wait(), 15)
        return 'done'
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    with db:
        await _submit(authority, 'turn')
        await asyncio.wait_for(adopted.wait(), 5)
        interrupt = asyncio.create_task(authority.interrupt(ACTOR, REF, authority._handle(REF).execution_generation))
        await asyncio.wait_for(worker.stop.wait(), 10)
        assert not interrupt.done()  # the Stop is latched but nothing durable backs it yet
        worker.arm_fence(worker_fence)
        await asyncio.wait_for(interrupt, 10)
        assert fenced.is_set()
        stopped.set()
        await asyncio.wait_for(authority.sessions['s'].task, 5)
        worker.closed.set()


@pytest.mark.platforms("linux", "macos")
def test_a_turn_that_fails_before_the_bootstrap_removes_its_fallback_socket_dir(tmp_path, monkeypatch):
    """``socket_path`` may create the ``hmw-`` mkdtemp directory before the worker records it; a
    reservation that raises afterwards must still remove it with the turn."""
    import asyncio
    import tempfile
    from pathlib import Path
    import gateway.session_detached_workers as detached
    import gateway.session_managed_worker as managed
    made = []

    def socket_path(_home, _execution_id):
        directory = Path(tempfile.mkdtemp(prefix='hmw-', dir=tmp_path))
        made.append(directory)
        return str(directory / 'w.sock')

    async def refuse(_authority, _write):
        raise RuntimeError('reservation refused')

    class Worker:
        def __init__(self, process):
            self.stop, self.stop_cause, self.handed_off, self.detach_socket = asyncio.Event(), None, False, None
            self.secrets = []

        def expect_fence(self):
            pass

        def abandon_fence(self):
            pass

        async def next_frame(self, *args, **kwargs):
            return {'type': 'hello', 'pid': 1, 'birth': 1, 'ancestors': []}

        def close(self):
            pass

    async def no_text(_authority, _row, _policy):
        return 'go', None

    async def not_stopped(*_args):
        return False
    monkeypatch.setattr(detached, 'detach_enabled', lambda policy: True)
    monkeypatch.setattr(detached, 'socket_path', socket_path)
    monkeypatch.setattr('gateway.zero_cut_handover_drain.handover_runs_followups', lambda runner: False)
    monkeypatch.setattr('gateway.session_runtime_workers.tracked_write', refuse)
    monkeypatch.setattr('gateway.session_context_refs.managed_turn_text', no_text)
    monkeypatch.setattr(managed, '_stopped_before_spawn', not_stopped)
    monkeypatch.setattr(managed, '_worker_env', lambda authority: {})
    monkeypatch.setattr(managed.subprocess, 'Popen', lambda *a, **k: object())
    monkeypatch.setattr(managed, 'ManagedWorker', Worker)

    async def lost(*_args):
        raise RuntimeError('lost')
    monkeypatch.setattr(managed, '_turn_lost', lost)
    authority = SimpleNamespace(profile_id='p', runner=None, pending_stops={}, pending_results={}, _managed_spawning={},
                                adopt_agent=lambda *a: None)
    row = {'admission_id': 'adm', 'generation': 1, 'principal_id': 'human'}
    with pytest.raises(RuntimeError, match='lost'):
        asyncio.run(managed.execute_managed(authority, SimpleNamespace(session_id='sid'), row, None))
    assert len(made) == 1 and not made[0].exists()


@pytest.mark.platforms("linux", "macos")
@pytest.mark.asyncio
async def test_a_stop_during_the_socket_path_await_waits_for_the_fence(tmp_path, monkeypatch):
    """The worker is interruptible from registration, but its detach record is only reserved after
    the socket path is made off-loop: a Stop acknowledged in that await must still wait for the
    fence that the reservation will arm, never return at once."""
    import asyncio
    import threading
    import gateway.session_detached_workers as detached
    import gateway.session_managed_worker as managed
    from gateway.session_managed_worker import ManagedWorker
    from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit
    from gateway import session_finite

    db, authority = _authority(tmp_path, monkeypatch)
    in_socket_path, release = threading.Event(), threading.Event()
    worker = ManagedWorker(SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO(), stdout=None,
                                           stderr=None, poll=lambda: None))

    def socket_path(_home, _execution_id):
        in_socket_path.set()
        assert release.wait(10)
        raise RuntimeError('socket path refused')  # the turn is lost after the Stop was acked
    monkeypatch.setattr(detached, 'detach_enabled', lambda policy: True)
    monkeypatch.setattr(detached, 'socket_path', socket_path)
    monkeypatch.setattr('gateway.zero_cut_handover_drain.handover_runs_followups', lambda runner: False)

    async def hello(*_args, **_kwargs):
        return {'type': 'hello', 'pid': 1, 'birth': 1, 'ancestors': []}
    worker.next_frame = hello
    worker.close = lambda: None  # the fake handle is this very process: never signal it

    async def no_text(_authority, _row, _policy):
        return 'go', None

    async def not_stopped(*_args):
        return False

    async def spawned(_authority, ref, _row, _policy):
        authority._managed_workers = {ref.session_id: worker}
        return worker, worker.process

    async def lost(*_args):
        return 'lost'
    monkeypatch.setattr('gateway.session_context_refs.managed_turn_text', no_text)
    monkeypatch.setattr(managed, '_stopped_before_spawn', not_stopped)
    monkeypatch.setattr(managed, '_spawn_registered_worker', spawned)
    monkeypatch.setattr(managed, '_turn_lost', lost)

    async def execute(authority, ref, row):
        return await managed.execute_managed(authority, ref, row, SimpleNamespace())
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    with db:
        await _submit(authority, 'turn')
        assert await asyncio.to_thread(in_socket_path.wait, 10)
        interrupt = asyncio.create_task(authority.interrupt(ACTOR, REF, authority._handle(REF).execution_generation))
        await asyncio.wait_for(worker.stop.wait(), 10)
        assert not interrupt.done()  # latched, but nothing durable backs it yet
        release.set()
        await asyncio.wait_for(interrupt, 10)  # the lost turn abandons the fence it expected
        await asyncio.wait_for(authority.sessions['s'].task, 5)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.asyncio
async def test_a_stop_during_the_reattach_handshake_fences_the_spared_record(tmp_path, monkeypatch):
    """A spared worker has no agent to take a Stop until its handshake returns. A Stop the
    authority acknowledges in that gap must already have fenced the record, or an owner crash right
    after re-adopts the turn the user stopped."""
    import asyncio
    import threading
    import gateway.session_detached_workers as detached
    import gateway.session_managed_worker as managed
    from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit
    from gateway import session_finite

    db, authority = _authority(tmp_path, monkeypatch)
    authority.runner._cached_agent_for = lambda _key: None  # no cached agent: only the handshake holds the turn
    in_handshake, release = threading.Event(), threading.Event()
    record = {'admission_id': 'a', 'execution_id': 'e1', 'session_id': 's', 'generation': 1, 'pid': 99999,
              'birth': 1.0, 'socket': str(tmp_path / 'w.sock')}
    fenced = []
    monkeypatch.setattr(detached, 'fence_stop', lambda _db, execution_id, pid, birth: fenced.append(execution_id))
    monkeypatch.setattr(detached, 'resume_scope', lambda _authority, rec: {'pid': rec['pid']})
    monkeypatch.setattr(detached, 'cleanup_socket_dir', lambda _path: None)

    async def reattach(*_args):
        in_handshake.set()
        assert await asyncio.to_thread(release.wait, 10)
        raise RuntimeStoreError('managed_worker_lost')
    monkeypatch.setattr(detached, 'reattach', reattach)
    monkeypatch.setattr(detached, 'kill_recorded', lambda _record: None)

    async def lost(*_args):
        return 'lost'
    monkeypatch.setattr(managed, '_turn_lost', lost)

    async def execute(authority, ref, row):
        authority.detached_resuming[ref.session_id] = record  # armed by resume_live_workers
        return await managed._resume_managed(authority, ref, row, SimpleNamespace(), record)
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    with db:
        await _submit(authority, 'turn')
        assert await asyncio.to_thread(in_handshake.wait, 10)
        await asyncio.wait_for(authority.interrupt(ACTOR, REF, authority._handle(REF).execution_generation), 10)
        assert fenced == ['e1']  # durable before the acknowledgment returned
        release.set()
        await asyncio.wait_for(authority.sessions['s'].task, 5)
        assert 's' not in authority.detached_resuming


@pytest.mark.platforms("linux", "macos")
@pytest.mark.asyncio
async def test_a_turn_cancelled_while_its_socket_path_is_made_removes_the_fallback_dir(tmp_path, monkeypatch):
    """The mkdtemp fallback directory is created by a thread that cannot be cancelled: a turn lost
    during that await never receives the path, so the directory is removed once the thread ends."""
    import asyncio
    import tempfile
    import threading
    from pathlib import Path
    import gateway.session_detached_workers as detached
    import gateway.session_managed_worker as managed
    made, entered, release = [], threading.Event(), threading.Event()

    def socket_path(_home, _execution_id):
        entered.set()
        assert release.wait(10)
        directory = Path(tempfile.mkdtemp(prefix='hmw-', dir=tmp_path))
        made.append(directory)
        return str(directory / 'w.sock')
    monkeypatch.setattr(detached, 'socket_path', socket_path)
    task = asyncio.ensure_future(managed._make_socket_path(SimpleNamespace(profile_id='p'), {'admission_id': 'adm'}))
    await asyncio.get_running_loop().run_in_executor(None, entered.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    from tests.waiting import async_wait_until
    assert await async_wait_until(lambda: len(made) == 1 and not made[0].exists(), timeout=10)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.asyncio
async def test_a_stop_during_a_committing_reservation_fences_before_the_ack(tmp_path, monkeypatch):
    """The reservation write is shielded, so cancelling the turn while it commits does not stop it:
    the write itself must arm the Stop fence before the Stop's acknowledgment returns, not the
    cancelled turn (whose abandon would unblock the ack with nothing durable behind it)."""
    import asyncio
    import threading
    import gateway.session_detached_workers as detached
    import gateway.session_managed_worker as managed
    from gateway.session_managed_worker import ManagedWorker
    from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit
    from gateway import session_finite

    db, authority = _authority(tmp_path, monkeypatch)
    in_reserve, release = threading.Event(), threading.Event()
    worker = ManagedWorker(SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO(), stdout=None,
                                           stderr=None, poll=lambda: None))

    def reserve(authority, **_kwargs):
        in_reserve.set()
        assert release.wait(10)
        return {'execution_id': 'e1', 'pid': os.getpid(), 'birth': 1.0}
    fenced = []
    monkeypatch.setattr(detached, 'detach_enabled', lambda policy: True)
    monkeypatch.setattr(detached, 'socket_path', lambda home, execution_id: str(tmp_path / 'w.sock'))
    monkeypatch.setattr(detached, 'fence_stop', lambda _db, execution_id, pid, birth: fenced.append(execution_id))
    monkeypatch.setattr(managed, 'reserve_admission_worker', reserve)
    monkeypatch.setattr('gateway.zero_cut_handover_drain.handover_runs_followups', lambda runner: False)

    async def hello(*_args, **_kwargs):
        return {'type': 'hello', 'pid': 1, 'birth': 1, 'ancestors': []}
    worker.next_frame = hello
    worker.close = lambda: None  # the fake handle is this very process: never signal it

    async def no_text(_authority, _row, _policy):
        return 'go', None

    async def not_stopped(*_args):
        return False

    async def spawned(_authority, ref, _row, _policy):
        authority.__dict__['_managed_workers'] = {ref.session_id: worker}
        return worker, worker.process

    async def lost(*_args):
        return 'lost'
    monkeypatch.setattr('gateway.session_context_refs.managed_turn_text', no_text)
    monkeypatch.setattr(managed, '_stopped_before_spawn', not_stopped)
    monkeypatch.setattr(managed, '_spawn_registered_worker', spawned)
    monkeypatch.setattr(managed, '_turn_lost', lost)

    async def execute(authority, ref, row):
        return await managed.execute_managed(authority, ref, row, SimpleNamespace())
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    with db:
        await _submit(authority, 'turn')
        assert await asyncio.to_thread(in_reserve.wait, 10)
        interrupt = asyncio.create_task(authority.interrupt(ACTOR, REF, authority._handle(REF).execution_generation))
        await asyncio.wait_for(worker.stop.wait(), 10)
        # The reservation write is shielded, so the turn's cancellation does not stop it: the
        # write must arm the fence before it returns. The old code arms it only after the await,
        # which a cancellation never reaches, so the ack leaves and the record stays unfenced.
        authority.sessions['s'].task.cancel()
        await asyncio.wait_for(authority.sessions['s'].task, 10)  # the turn is lost while the write commits
        release.set()
        await asyncio.wait_for(interrupt, 10)
        assert fenced == ['e1'] and worker.on_stop is None
        await asyncio.wait_for(authority.sessions['s'].task, 5)
        worker.closed.set()


@pytest.mark.platforms("linux", "macos")
def test_a_spared_record_is_fenceable_from_the_moment_its_resume_is_scheduled(tmp_path, monkeypatch):
    """The window a Stop can be acknowledged in opens when ``resume_live_workers`` schedules the
    drain, not when the handshake starts: the session already reads 'running' from its started
    admission, so the record must be armed for ``interrupt`` to fence before then."""
    import asyncio
    import gateway.session_detached_workers as detached
    record = {'admission_id': 'a', 'execution_id': 'e-a', 'session_id': 's', 'generation': 1, 'pid': 1,
              'birth': 1.0, 'socket': str(tmp_path / 'a.sock')}
    live, armed = SimpleNamespace(task=None), []
    authority = SimpleNamespace(db=None, profile_id='p', sessions={'s': live}, detached_resuming={})
    monkeypatch.setattr(detached, 'get_session_admission', lambda _db, *, admission_id: {'target_session_id': 's'})

    async def resume(authority, _ref, _live, _row):
        armed.append(dict(authority.detached_resuming))
    monkeypatch.setattr(detached, '_resume', resume)

    async def run():
        await detached.resume_live_workers(authority, [record])
        await live.task
    asyncio.run(run())
    assert armed == [{'s': record}]


@pytest.mark.platforms("linux", "macos")
def test_a_cancelled_boot_loses_the_records_it_has_not_resumed(tmp_path, monkeypatch):
    """A cancellation is not an ``Exception``: without its own arm, it strands every record after
    the one it interrupts, running their tools with no owner."""
    import asyncio
    import gateway.session_detached_workers as detached
    records = [{'admission_id': name, 'execution_id': 'e-' + name, 'session_id': 's-' + name, 'generation': 1,
                'pid': 1, 'birth': 1.0, 'socket': str(tmp_path / (name + '.sock'))} for name in ('first', 'second')]
    lost = []
    authority = SimpleNamespace(db=None, profile_id='p', sessions={}, detached_resuming={})

    async def resume_record(_authority, record):
        if record['admission_id'] == 'first':
            raise asyncio.CancelledError

    async def lose(_authority, row, _record):
        lost.append(row['admission_id'])
    monkeypatch.setattr(detached, '_resume_record', resume_record)
    monkeypatch.setattr(detached, 'lose_recorded', lose)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(detached.resume_live_workers(authority, records))
    assert lost == ['first', 'second']


@pytest.mark.platforms("linux", "macos")
@pytest.mark.asyncio
async def test_a_stop_waiting_for_the_fence_never_starves_the_write_that_arms_it(tmp_path):
    """The reservation write that arms the fence runs on the loop's default executor. A Stop parked
    on that executor until the fence is armed would hold the thread the arming needs."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from gateway.session_managed_worker import ManagedWorker
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
    worker = ManagedWorker(SimpleNamespace(pid=os.getpid(), stdin=io.BytesIO(), stdout=None,
                                           stderr=None, poll=lambda: None))
    fenced = []
    worker.expect_fence()
    worker.fence_requested = True
    waiting = asyncio.create_task(worker.fenced())
    try:
        await asyncio.sleep(0)  # the Stop is parked on the fence before the write below is queued
        await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(
            None, worker.arm_fence, lambda: fenced.append(True)), 10)
        await asyncio.wait_for(waiting, 10)
        assert fenced == [True]
    finally:
        worker.fence_armed.set()  # a red run must not leave its thread parked
        worker.closed.set()


@pytest.mark.platforms("linux", "macos")
def test_a_cancellation_while_a_failed_record_is_lost_still_loses_the_rest(tmp_path, monkeypatch):
    """The per-record failure arm awaits ``_lose_unresumed``; a cancellation landing there is not
    caught by the sibling cancellation arm and would strand every record after it."""
    import asyncio
    import gateway.session_detached_workers as detached
    records = [{'admission_id': name, 'execution_id': 'e-' + name, 'session_id': 's-' + name, 'generation': 1,
                'pid': 1, 'birth': 1.0, 'socket': str(tmp_path / (name + '.sock'))} for name in ('first', 'second')]
    lost = []
    authority = SimpleNamespace(db=None, profile_id='p', sessions={}, detached_resuming={})

    async def resume_record(_authority, record):
        raise RuntimeError('cannot resume')

    async def lose(_authority, row, _record):
        if row['admission_id'] == 'first' and 'first' not in lost:
            lost.append('first')
            raise asyncio.CancelledError
        lost.append(row['admission_id'])
    monkeypatch.setattr(detached, '_resume_record', resume_record)
    monkeypatch.setattr(detached, 'lose_recorded', lose)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(detached.resume_live_workers(authority, records))
    assert 'second' in lost
