"""A detached cron worker registers with the birth the gateway's identity fence compares.

On Linux, ``worker_birth`` is the kernel start since boot while ``process_birth`` is psutil's
wall-clock ``create_time()``. A worker that registered with the epoch birth was refused
``permission_denied`` at ``worker.register`` and every model-backed cron failed while attaching.
These tests force that split on any host, so a macOS run sees what Linux sees.
"""
import json
import threading
from types import SimpleNamespace

import pytest

BOOT_START = 1360162.74  # seconds since boot, as psutil reports with monotonic=True on Linux
EPOCH_START = 1796358280.74  # the same start as wall-clock create_time()


@pytest.fixture(autouse=True)
def real_detached_body_gate(tmp_path, monkeypatch):
    from cron import executions

    monkeypatch.setattr(executions, 'EXECUTIONS_FILE', tmp_path / 'executions.db')
    row = executions.create_execution('inert', source='test')
    with executions._transaction() as conn:
        conn.execute("UPDATE executions SET id='inert' WHERE id=?", (row['id'],))
    assert executions.mark_execution_handoff_pending('inert')
    assert executions.adopt_claimed_execution('inert')


@pytest.fixture
def linux_births(monkeypatch):
    """psutil on the Linux path, where the kernel's boot-relative start differs from the epoch one."""
    import psutil

    platform_process = type(psutil.Process()._proc)

    def create_time(self, monotonic=False, **_kwargs):
        return BOOT_START if monotonic else EPOCH_START

    monkeypatch.setattr(psutil, 'LINUX', True)
    monkeypatch.setattr(psutil, 'MACOS', False)
    monkeypatch.setattr(platform_process, 'create_time', create_time)
    from hermes_cli.process_identity import process_birth, worker_birth
    assert worker_birth(psutil.Process()) == BOOT_START
    assert process_birth(psutil.Process()) == EPOCH_START


def _gateway_fence(monkeypatch, db):
    """The gateway's real producer-claim fence, as served by another process."""
    from gateway import session_worker

    # The owner and this worker share a test process; the fence refuses its own PID.
    monkeypatch.setattr(session_worker, 'os', SimpleNamespace(getpid=lambda: -1))
    authority = SimpleNamespace(persistence=db)
    return lambda params: session_worker.worker_identity_claim(authority, params, 'cron')


def test_linux_detached_cron_registers_and_reaches_durable_receipt(tmp_path, monkeypatch, linux_births):
    from websockets.sync.server import serve

    from agent import runtime_session_store as worker
    from cron import detached_authority, scheduler
    from gateway import session_cron
    from hermes_cli import gateway_client, gateway_runtime, gateway_runtime_discovery as discovery
    import hermes_constants
    import sqlite3
    from dataclasses import asdict

    from persistence.core.errors import AuthorityRefusal
    from persistence_assembly import open_persistence, profile_scope
    from tests.fakes.runtime_owner import begin_runtime_epoch
    from tests.fixtures.storage_seed import seed_session
    import agent.subagents.worker_ledger as async_delegation_worker

    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, 's', 'cli')
    epoch = begin_runtime_epoch(db, instance_id='owner')
    claim = _gateway_fence(monkeypatch, db)
    state = SimpleNamespace(requests=[], stores=[], computes=0)
    monkeypatch.setattr(worker, '_worker_process', False)
    monkeypatch.setattr(hermes_constants, 'get_hermes_home', lambda: tmp_path)
    monkeypatch.setattr(async_delegation_worker, 'bind_worker_delegation_store', lambda store: None)
    monkeypatch.setattr(detached_authority, 'owns_detached_execution', lambda *args: True)
    real_bind = session_cron.bind_execution

    def bind(owner, *args):
        state.stores.append(owner.db)
        return real_bind(owner, *args)

    monkeypatch.setattr(session_cron, 'bind_execution', bind)

    def handler(ws):
        for raw in ws:
            request = json.loads(raw)
            method, params = request['method'], request['params']
            state.requests.append((method, params))
            assignment = {key: params[key] for key in ('execution_id', 'session_id', 'generation')}
            try:
                if method == 'worker.register':
                    result = asdict(db.worker_executions.register(epoch=epoch, **assignment,
                        kind=params['kind'], adoption_secret=claim(params)))
                elif method == 'worker.adopt':
                    result = asdict(db.worker_executions.adopt(epoch=epoch, **assignment,
                                                               adoption_secret=claim(params)))
                else:
                    result = db.worker_executions.persist_operation(**assignment,
                        **{key: params[key] for key in ('epoch', 'sequence', 'operation', 'payload')})
                response = {'result': result}
            except AuthorityRefusal as exc:
                response = {'error': {'message': exc.reason}}
            ws.send(json.dumps({'id': request['id'], **response}))

    def compute(*args, **kwargs):
        state.computes += 1
        rows = [{'role': 'assistant', 'content': 'computed once'}]
        assert state.stores[0].append_messages_batch('s', rows) == 1
        return True, 'output', 'computed once', None

    monkeypatch.setattr(scheduler, 'run_job', compute)
    try:
        with serve(handler, '127.0.0.1', 0, subprotocols=['hermes-gateway-v1']) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            endpoint = SimpleNamespace(api_origin=f'http://127.0.0.1:{server.socket.getsockname()[1]}',
                                       control_home=None)
            monkeypatch.setattr(gateway_runtime, 'discover_gateway_endpoint',
                                lambda *args, **kwargs: SimpleNamespace(state='ready', endpoint=endpoint, reason_code=None))
            monkeypatch.setattr(discovery, 'query_identify', lambda *args, **kwargs: {'pid': -1})
            monkeypatch.setattr(gateway_client, '_session_ticket', lambda *args, **kwargs: 'test-ticket')
            try:
                assert detached_authority.run_detached(
                    {'id': 'inert'}, {'session_id': 's'}, {'profile_id': str(tmp_path), 'generation': 0},
                    {}, lambda: None, execution_id='inert', extra_prompt=None,
                    cancel_event=None) == (True, 'output', 'computed once', None)
            finally:
                server.shutdown()
                serving.join(5)
        assert state.computes == 1
        registrations = [params for method, params in state.requests if method == 'worker.register']
        assert len(registrations) == 1 and registrations[0]['birth'] == BOOT_START
        assert [row.content for row in db.messages.read_conversation('s')] == ['computed once']
        with sqlite3.connect(tmp_path / 'state.db') as conn:
            assert conn.execute('SELECT COUNT(*) FROM worker_receipts').fetchone()[0] == 1
    finally:
        for store in state.stores:
            store._outbox_owner.close()
        db.close()


@pytest.mark.parametrize('birth', [EPOCH_START, BOOT_START + 0.01])
def test_linux_fence_still_refuses_a_mismatched_birth(tmp_path, monkeypatch, linux_births, birth):
    import os

    from persistence.core.errors import AuthorityRefusal
    from persistence_assembly import open_persistence, profile_scope

    db = open_persistence(profile_scope(home=tmp_path))
    try:
        claim = _gateway_fence(monkeypatch, db)
        params = dict(profile_id='p', session_id='s', execution_id='cron:inert', generation=0,
                      pid=os.getpid(), birth=birth, secret='s' * 32)
        with pytest.raises(AuthorityRefusal, match='permission_denied'):
            claim(params)
        assert claim(params | {'birth': BOOT_START})
    finally:
        db.close()
