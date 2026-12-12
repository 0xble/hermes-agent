"""The retry budget distinguishes provably unstarted attempts from lost execution (#147629)."""

import asyncio
from contextlib import asynccontextmanager
import io
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from agent import managed_worker
from agent.runtime_session_store import WorkerAnswerTimeout
from gateway.session_kanban import record_worker_loss
from hermes_cli import gateway_client, kanban_db as kb, kanban_db_dispatch as kbd, kanban_worker_client
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
from hermes_cli.turn_exit import KANBAN_OWNER_SILENT_EXIT_CODE
from tests.hermes_cli import test_kanban_managed_worker_loss as managed_loss_tests

board = managed_loss_tests.board


def _attempt(board, *, admitted):
    tid = 't_budget'
    run_id = board.running(tid, owner=admitted, admission=('unknown', None))
    # One more charged attempt would trip the breaker.
    board.conn.execute('UPDATE tasks SET consecutive_failures=? WHERE id=?',
                       (kbd.DEFAULT_FAILURE_LIMIT - 1, tid))
    board.conn.commit()
    params: dict[str, Any] = dict(task_id=tid, run_id=run_id, claim_lock=board.state(tid)['claim_lock'])
    return params, str(kb.kanban_db_path())


def _book_exit(board, params, code, *, infrastructure):
    tid = params['task_id']
    pid = board.state(tid)['worker_pid']
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f'{KANBAN_WORKER_EXIT_TRAILER}{code} pid={pid}\n', encoding='utf-8')
    board.tick()
    task = board.state(tid)
    run = board.run(params['run_id'])
    assert run['outcome'] == 'crashed'
    gave_up = board.conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='gave_up'", (tid,)).fetchone()
    if infrastructure:
        assert (task['status'], task['consecutive_failures']) == ('ready', kbd.DEFAULT_FAILURE_LIMIT - 1)
        assert gave_up is None
        assert json.loads(run['metadata'])['infrastructure'] is True
        assert kbd.check_respawn_guard(board.conn, tid) == 'infrastructure_cooldown'
        board.conn.execute('UPDATE task_runs SET ended_at=0 WHERE id=?', (params['run_id'],))
        board.conn.commit()
        assert kbd.check_respawn_guard(board.conn, tid) is None
    else:
        assert (task['status'], task['consecutive_failures']) == ('blocked', kbd.DEFAULT_FAILURE_LIMIT)
        assert gave_up is not None
        assert not json.loads(run['metadata']).get('infrastructure')


@pytest.mark.parametrize('phase', ['mcp-discovery', 'after-model', 'ambiguous-eof', 'wrong-interpreter'])
def test_lost_managed_attempt_retry_budget(board, monkeypatch, phase):
    params, db = _attempt(board, admitted=True)
    policy = SimpleNamespace(source='kanban', kanban_json=json.dumps(dict(params, db=db)))
    interpreter = board.state(params['task_id'])['worker_pid'] + 10000
    with board.conn:
        kb._append_event(board.conn, params['task_id'], 'worker_bound',
                         {'pid': interpreter, 'claim_lock': params['claim_lock']}, run_id=params['run_id'])

    def execute(*_):
        if phase in {'mcp-discovery', 'wrong-interpreter'}:
            # Kanban discovery no longer raises this, but recovery must still
            # honor the recorded startup reason from the matching interpreter.
            raise managed_worker._MCPDiscoveryTimeout
        model_call()
        raise WorkerAnswerTimeout('worker.persist phase=answer timeout=20s')

    model_call = Mock()
    channel = SimpleNamespace(stream=io.BytesIO(), send=Mock())
    monkeypatch.setattr(managed_worker, 'WorkerChannel', lambda _: channel)
    monkeypatch.setattr(managed_worker, 'os', SimpleNamespace(fdopen=Mock(), dup=Mock(), dup2=Mock()))
    monkeypatch.setattr(managed_worker, 'sys', SimpleNamespace(
        stdin=SimpleNamespace(buffer=io.BytesIO(), fileno=Mock(return_value=0)),
        stdout=Mock(), stderr=Mock()))
    monkeypatch.setattr(managed_worker, 'logger', Mock())
    monkeypatch.setattr(managed_worker, '_claim_stdin_control', lambda: object())
    monkeypatch.setattr(managed_worker, 'hello', dict)
    monkeypatch.setattr(managed_worker, 'read_frame', lambda _: {})
    monkeypatch.setattr(managed_worker, 'validate_bootstrap', lambda frame: frame)
    monkeypatch.setattr(managed_worker, 'execute', execute)
    reason = 'EOFError'
    if phase != 'ambiguous-eof':
        assert managed_worker.main() == 1
        args, fields = channel.send.call_args
        assert args == ('error',)
        reason = fields['reason']
    assert model_call.call_count == (phase == 'after-model')
    record_worker_loss(policy, reason, pid=interpreter + (phase == 'wrong-interpreter'), bound=True)
    with pytest.raises(gateway_client.GatewayClientError, match='execution unknown'):
        kanban_worker_client._exit_code({'status': 'unknown'}, params, db)
    _book_exit(board, params, 1, infrastructure=phase == 'mcp-discovery')


@pytest.mark.parametrize('admitted', [False, True], ids=['never-admitted', 'admission-answer-lost'])
def test_owner_stall_requires_proof_of_no_admission(board, monkeypatch, admitted):
    params, db = _attempt(board, admitted=admitted)
    monkeypatch.delenv('HERMES_TUI_GATEWAY_URL', raising=False)
    monkeypatch.setattr(kanban_worker_client, 'OWNER_WAIT_S', 0)

    @asynccontextmanager
    async def silent_owner():
        # Text alone is not an owner drain verdict.
        raise gateway_client.GatewayClientError('Gateway draining: update_paused')
        yield

    monkeypatch.setattr(gateway_client, 'connect_gateway', silent_owner)
    code = asyncio.run(kanban_worker_client.run(params, db))
    assert code == KANBAN_OWNER_SILENT_EXIT_CODE
    # The lost RPC reply doesn't tell the client whether the owner committed the admission.
    if admitted:
        _settle_lost_reply(board, params)
    _book_exit(board, params, code, infrastructure=not admitted)


@pytest.mark.parametrize('result_pid', [None, 'same', 'foreign'])
def test_unknown_receipt_uses_only_the_bound_interpreters_result(board, result_pid):
    params, db = _attempt(board, admitted=True)
    with board.conn:
        kb._append_event(board.conn, params['task_id'], 'worker_bound',
                         {'pid': 4000001, 'claim_lock': params['claim_lock']}, run_id=params['run_id'])
        if result_pid is not None:
            kb._append_event(board.conn, params['task_id'], 'worker_result',
                             {'pid': 4000001 if result_pid == 'same' else 4000002,
                              'claim_lock': params['claim_lock'], 'exit_code': 78}, run_id=params['run_id'])
    receipt = {'status': 'unknown'}
    if result_pid == 'same':
        assert kanban_worker_client._exit_code(receipt, params, db) == 78
    else:
        with pytest.raises(gateway_client.GatewayClientError, match='execution unknown'):
            kanban_worker_client._exit_code(receipt, params, db)


def _diagnostic_kinds(board, tid):
    from hermes_cli import kanban_diagnostics as kd
    row = board.conn.execute('SELECT * FROM tasks WHERE id=?', (tid,)).fetchone()
    events = board.conn.execute('SELECT * FROM task_events WHERE task_id=? ORDER BY id', (tid,)).fetchall()
    runs = board.conn.execute('SELECT * FROM task_runs WHERE task_id=? ORDER BY id', (tid,)).fetchall()
    return [d.kind for d in kd.compute_task_diagnostics(row, events, runs, config={'crash_threshold': 1})]


def _settle_lost_reply(board, params, *, failures=kbd.DEFAULT_FAILURE_LIMIT - 1):
    """An unresolved receipt still protects against duplicate execution; once the owner settles it, the loss is a
    charged failure, not a free startup retry."""
    from tests.fakes.runtime_owner import begin_runtime_epoch

    board.tick()
    assert board.run(params['run_id'])['outcome'] is None
    task = board.state(params['task_id'])
    assert (task['status'], task['consecutive_failures']) == ('running', failures)
    unknown, = board.store.admissions.list(session_id='sess-1')
    assert unknown.status == 'unknown'
    epoch = begin_runtime_epoch(board.store, instance_id='settled-after-lost-reply')
    board.store.admissions.resolve_unknown(epoch=epoch, admission_id=unknown.admission_id,
                                           generation=unknown.generation, require_unknown=True)


@pytest.mark.parametrize('infrastructure', [True, False], ids=['infrastructure-loss', 'proven-crash'])
def test_infrastructure_loss_stays_out_of_crash_diagnostics(board, monkeypatch, infrastructure):
    params, db = _attempt(board, admitted=not infrastructure)
    # Below the failure limit, so the unified repeated_failures rule cannot mask the crash rule.
    board.conn.execute('UPDATE tasks SET consecutive_failures=0 WHERE id=?', (params['task_id'],))
    board.conn.commit()
    monkeypatch.delenv('HERMES_TUI_GATEWAY_URL', raising=False)
    monkeypatch.setattr(kanban_worker_client, 'OWNER_WAIT_S', 0)

    @asynccontextmanager
    async def silent_owner():
        raise gateway_client.GatewayClientError('owner silent')
        yield

    monkeypatch.setattr(gateway_client, 'connect_gateway', silent_owner)
    code = asyncio.run(kanban_worker_client.run(params, db))
    assert code == KANBAN_OWNER_SILENT_EXIT_CODE
    if not infrastructure:
        _settle_lost_reply(board, params, failures=0)
    tid = params['task_id']
    pid = board.state(tid)['worker_pid']
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f'{KANBAN_WORKER_EXIT_TRAILER}{code} pid={pid}\n', encoding='utf-8')
    board.tick()
    run = board.run(params['run_id'])
    assert run['outcome'] == 'crashed'
    assert bool(json.loads(run['metadata']).get('infrastructure')) is infrastructure
    assert ('repeated_crashes' in _diagnostic_kinds(board, tid)) is not infrastructure
