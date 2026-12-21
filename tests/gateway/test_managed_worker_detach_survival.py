"""``gateway.detached_workers``, worker side: a detachable managed worker outlives its owner, buffers
its frames and hands them to the next same-user owner over its private socket (real processes).
Without ``detach_v1`` it still dies with its owner: test_managed_worker_parent_death.py."""
import contextlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import shutil
import time

import psutil
import pytest

ROOT = Path(__file__).resolve().parents[2]

# A worker past bootstrap whose turn keeps producing frames after its owner is gone.
WORKER = textwrap.dedent('''
    import os, sys, threading, time
    import agent.managed_worker as mw
    from agent.managed_worker_detach.channel import DetachableChannel
    pipe = os.fdopen(os.dup(sys.stdout.fileno()), 'wb', buffering=0)
    channel = DetachableChannel(pipe, sys.argv[1], {'pid': os.getpid(), 'birth': 1.5,
                                                    'execution_id': 'admission-worker:x', 'generation': 3})
    controls = mw.WorkerControls(channel, route='r')
    controls.agent = type('Agent', (), {'interrupt': lambda self, *a, **k: None})()
    channel.send('ready', pid=os.getpid())
    for n in range(40):
        time.sleep(.25)
        channel.send('delta', text=f'tick-{n}')
    channel.send('result', result={'final_response': 'SURVIVED'})
    controls.finish.wait(60)
    channel.send('finished')
''')

OWNER = textwrap.dedent('''
    import subprocess, sys
    from gateway.session_managed_worker import WORKER_POPEN
    worker = subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, **WORKER_POPEN)
    print(worker.pid, worker.stdout.readline().decode().strip(), flush=True)
    worker.wait()
''')


def _alive(pid):
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _frames(reader):
    while True:
        line = reader.readline()
        if not line:
            return
        yield json.loads(line)


@pytest.mark.platforms("linux", "macos")
@pytest.mark.live_system_guard_bypass  # cleanup may signal our own descendant after init adopted it
def test_detached_worker_outlives_its_owner_and_reattaches_to_the_next_one():
    import agent.managed_worker as mw
    from gateway.control_socket import _private_runtime_dir
    short = tempfile.mkdtemp(prefix='hmw-', dir=_private_runtime_dir() or tempfile.gettempdir())  # sun_path limit
    path = os.path.join(short, 'w.sock')
    env = {**os.environ, 'PYTHONPATH': str(ROOT)}
    owner = subprocess.Popen([sys.executable, '-c', OWNER, WORKER, path], cwd=ROOT, env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    worker_pid = None
    try:
        first = owner.stdout.readline().split(maxsplit=1)
        worker_pid = int(first[0])
        assert json.loads(first[1]) == {'type': 'ready', 'pid': worker_pid}
        owner.kill()
        owner.wait(timeout=5)
        time.sleep(mw.ORPHAN_GRACE_SECONDS + 2)  # health: allow HX013 -- outliving the legacy grace IS the behaviour
        assert _alive(worker_pid), 'the detachable worker died with its owner'
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(30)
            conn.connect(path)
            reader = conn.makefile('rb')
            frames = _frames(reader)
            assert next(frames) == {'type': 'hello', 'pid': worker_pid, 'birth': 1.5,
                                    'execution_id': 'admission-worker:x', 'generation': 3}
            conn.sendall(b'{"type":"reattached","epoch":2}\n')
            seen = []
            for frame in frames:
                seen.append(frame)
                if frame['type'] == 'result':
                    conn.sendall(b'{"type":"finish"}\n')
                if frame['type'] == 'finished':
                    break
        ticks = [f['text'] for f in seen if f['type'] == 'delta']
        assert ticks and ticks[-1] == 'tick-39'  # buffered while orphaned, then live, none lost at the end
        assert {'type': 'result', 'result': {'final_response': 'SURVIVED'}} in seen
        assert seen[-1] == {'type': 'finished'}
    finally:
        owner.stdout.close()
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=5)
        if worker_pid is not None and _alive(worker_pid):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(worker_pid, signal.SIGKILL)  # windows-footgun: ok — POSIX-only test
        shutil.rmtree(short, ignore_errors=True)


def _channel():
    import io
    from agent.managed_worker_detach.channel import DetachableChannel
    stream = io.BytesIO()
    channel = DetachableChannel(stream, '/tmp/hmw-test.sock', {'pid': 1, 'birth': 1.0,
                                                               'execution_id': 'admission-worker:x', 'generation': 1})
    return channel, stream


@pytest.mark.platforms("linux", "macos")
def test_a_settled_approval_leaves_no_prompt_to_replay(monkeypatch):
    """Every settled approval used to stay in the channel's prompts forever, so reattach
    replayed them all to the new owner (re-asking answered prompts, and tripping the owner's
    control-backpressure cap past 16). The settle observer pops it for every wait outcome."""
    import agent.managed_worker as mw
    channel, _stream = _channel()
    observers = {}
    monkeypatch.setattr('approval.gate.observe_gateway_settle',
                        lambda route, prompt_id, observer: observers.setdefault(prompt_id, observer) or True)
    controls = object.__new__(mw.WorkerControls)
    controls.channel, controls.route = channel, 'route'
    for number in range(20):
        prompt_id = f'p{number}'
        controls.approval({'request_id': prompt_id, 'command': 'ls'})
        assert prompt_id in channel.prompts
        observers[prompt_id]('resolved')
        assert prompt_id not in channel.prompts
    assert channel.prompts == {}


@pytest.mark.platforms("linux", "macos")
def test_an_orphaned_prompt_that_settles_is_scrubbed_from_the_buffer():
    """A prompt sent while orphaned lives in the replay buffer; settling before any owner
    reattaches removes it there too, so the next owner is never asked it at all."""
    channel, _stream = _channel()
    channel.orphaned = True
    channel.send('approval', data={'request_id': 'p1', 'command': 'ls'})
    assert len(channel.buffer) == 1 and 'p1' in channel.prompts
    channel.send('prompt_settled', prompt_id='p1')
    assert channel.prompts == {} and not channel.buffer and channel.buffered == 0


class _FakeChannel:
    def __init__(self):
        self.lock = threading.RLock()
        self.orphaned, self.reattached_at = False, None
        self.attachments, self.epoch, self.reattaches = 0, None, 0

    def await_reattach(self, seen):
        self.reattaches += 1
        if self.reattaches > 1:
            return False
        self.attachments, self.epoch = seen + 1, 2
        self.reattached_at = time.monotonic()
        return True


def _detached_rpc(monkeypatch, outcomes):
    import types as _types
    import agent.managed_worker_detach.channel as detach
    calls = []

    def rpc(method, *, _attachment, **params):
        assert _attachment == int(bool(calls))
        calls.append(params.get('epoch'))
        outcome = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(detach, 'REATTACH_SERVE_SECONDS', 5)
    monkeypatch.setattr(detach, 'time', _types.SimpleNamespace(monotonic=time.monotonic, sleep=lambda _s: None))
    return detach.DetachedRPC(rpc, _FakeChannel()), calls


@pytest.mark.platforms("linux", "macos")
def test_a_definitive_refusal_after_reattach_fails_at_once(monkeypatch):
    """Post-reattach the retry window covers a link still coming up, not the new owner's
    verdict: its stale_epoch (a plain WorkerPersistenceError) ends the persist immediately
    instead of spinning a doomed write for the whole window."""
    from agent.runtime_session_store import WorkerOwnerLinkLost, WorkerPersistenceError
    rpc, calls = _detached_rpc(monkeypatch, [WorkerOwnerLinkLost('owner_link_lost'),
                                             WorkerPersistenceError('stale_epoch')])
    with pytest.raises(WorkerPersistenceError, match='stale_epoch'):
        rpc('worker.persist', epoch=1)
    assert calls == [1, 2]  # resent once under the new owner's epoch, then refused for good


@pytest.mark.platforms("linux", "macos")
def test_a_link_still_coming_up_after_reattach_keeps_retrying(monkeypatch):
    from agent.runtime_session_store import WorkerOwnerLinkLost, WorkerOwnerUnreachable
    rpc, calls = _detached_rpc(monkeypatch, [WorkerOwnerLinkLost('owner_link_lost'),
                                             WorkerOwnerUnreachable('owner_unavailable'),
                                             WorkerOwnerUnreachable('owner_unavailable'), {'ok': True}])
    assert rpc('worker.persist', epoch=1) == {'ok': True}
    assert calls == [1, 2, 2, 2]


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize('with_resume', [True, False], ids=['resumed', 'fresh'])
def test_the_pre_spawn_gates_never_settle_a_resumed_claim(monkeypatch, with_resume):
    """admit_managed's workspace/command gates settle a never-run result, which is false for a
    turn already running in its spared worker: a resumed claim goes straight to reattach,
    while a fresh claim keeps the gate verdict."""
    import asyncio
    from types import SimpleNamespace
    import gateway.session_managed_worker as managed

    from unittest.mock import AsyncMock
    from gateway.session_authority import LiveSession, SessionAuthority

    record = {'execution_id': 'admission-worker:x'} if with_resume else None

    async def resumed(_authority, _ref, _row, actual):
        assert actual is record and actual is not None
        return 'reattached'

    async def fresh(authority, ref, row):
        return await managed.admit_managed(authority, ref, row, SimpleNamespace(cwd='/nope-hmw'))

    monkeypatch.setattr(managed, 'resume_managed', resumed)
    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', fresh)
    monkeypatch.setattr('gateway.session_open.settled', AsyncMock())
    monkeypatch.setattr('gateway.session_policy.workspace_ready', lambda _policy: False)
    monkeypatch.setattr('gateway.session_policy.recover_workspace', lambda *_: None)
    authority = SimpleNamespace(pending_results={}, executing={'s': {}})
    live = LiveSession(SimpleNamespace(platform=None), 'route')
    row = {'admission_id': 'a1', 'payload': {}}
    result, outcome = asyncio.run(SessionAuthority._execute_claimed(
        authority, SimpleNamespace(session_id='s'), live, row, resume=record))
    assert outcome == 'completed' and not authority.executing
    assert (result == 'reattached') is with_resume
    assert ('a1' in authority.pending_results) is not with_resume
