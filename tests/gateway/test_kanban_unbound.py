"""Exercise a lost Kanban drain with the real owner FIFO, board and receipt poll."""
import asyncio
import os
from contextlib import closing
from types import SimpleNamespace

import pytest

from tests.gateway.test_session_kanban import _claimed_card


def test_concurrent_local_restore_does_not_kill_authorization():
    from gateway.session_local import LocalSessionAdapter
    from gateway.session_local_recovery import local_source
    authority = SimpleNamespace(sessions={}, runner=SimpleNamespace())
    adapter = LocalSessionAdapter(authority)
    source = local_source(authority, 'session', 'owner')
    adapter.register_source(source)

    class ConcurrentRestore:
        @property
        def source(self):
            authority.sessions['new'] = SimpleNamespace(source=None)
            return None

    authority.sessions.update(other=ConcurrentRestore(), session=SimpleNamespace(source=source))
    assert adapter.authorize_source(source)
    del authority.sessions['session']
    assert not adapter.authorize_source(source)


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['empty_store', 'queued', 'bad_lease', 'expired', 'run_expired', 'task_expired', 'retry', 'draining', 'draining_crash', 'draining_ttl', 'psutil', 'transient', 'reclaimed', 'slow', 'lost', 'persistent', 'wrong_owner', 'unknown', 'missing'])
async def test_receipt_after_drain_loss(tmp_path, monkeypatch, state):
    from gateway import run, session_local_recovery
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_controls import AuthorityConnection
    from gateway.session_kanban import run_task
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.kanban_db_dispatch import _set_worker_pid
    from hermes_state_runtime import list_session_admissions
    from tests.fakes.runtime_owner import initialize_session_authority

    task, _, _, params = _claimed_card(tmp_path, monkeypatch)
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {
        'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store._db, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None)
    owner = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='fixture')
    client = AuthorityConnection(owner, object(), {'user_id': 'owner', 'native_bootstrap': True})
    observed = []
    restore = session_local_recovery.restore_local_session
    entered, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    def preflight(*args):
        if (not entered.is_set() or state == 'persistent') and list_session_admissions(owner.db, session_id=args[1]):
            loop.call_soon_threadsafe(entered.set)
            if state in ('slow', 'retry'):
                asyncio.run_coroutine_threadsafe(release.wait(), loop).result(10)
            else:
                raise RuntimeError('preclaim failure')
        return restore(*args)

    async def execute(authority, ref, row):
        observed.append((row['admission_id'], row['generation']))
        return 'ok'

    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)
    try:
        with closing(connect(board='owned')) as board:
            _set_worker_pid(board, task.id, os.getpid())
            monkeypatch.setattr(session_local_recovery, 'restore_local_session', preflight)
            if state == 'empty_store':
                import json
                from hermes_cli import kanban_db as kb
                from hermes_state_runtime import RuntimeStoreError
                from gateway.session_local_recovery import local_identity
                request = 'kanban:' + json.dumps(['owned', task.id, params['run_id']], separators=(',', ':'))
                sid = local_identity(owner.profile_id, client.actor.subject, request)
                with kb.write_txn(board):
                    kb._append_event(board, task.id, 'owner_admitted', {'request_id': request, 'session_id': sid},
                                     run_id=params['run_id'])
                monkeypatch.setattr('hermes_cli.kanban_db.build_worker_context',
                                    lambda *_: pytest.fail('built fresh policy behind an owner marker'))
                with pytest.raises(RuntimeStoreError, match='invalid_kanban_claim'):
                    await run_task(client, params)
                assert owner.db.get_session(sid) is None
                assert not observed
                return
            if state.startswith('draining'):
                await _refused_before_commit(owner, client, params, monkeypatch, board, state)
                return
            if state == 'retry':
                accepted = await _retry_before_commit(owner, client, params, monkeypatch)
            else:
                accepted = await run_task(client, params)
            sid = accepted['session_id']
            from gateway.session_contract import SessionRef
            ref = SessionRef(owner.profile_id, sid)
            live = owner.sessions[sid]
            await asyncio.wait_for(entered.wait(), 5)
            first = live.task
            if state not in ('slow', 'retry'):
                with pytest.raises(RuntimeError, match='preclaim failure'):
                    await first
            board_changes = {
                'reclaimed': ("UPDATE tasks SET status='ready', current_run_id=NULL",),
                'expired': ('UPDATE tasks SET claim_expires=1, last_heartbeat_at=1',
                            'UPDATE task_runs SET claim_expires=1'),
                'bad_lease': ("UPDATE task_runs SET claim_expires='invalid'",),
                'run_expired': ('UPDATE task_runs SET claim_expires=1',),
                'task_expired': ('UPDATE tasks SET claim_expires=1',),
                'wrong_owner': ("UPDATE task_events SET payload=json_set(payload,'$.birth',0) "
                                "WHERE kind='owner_admitted'",),
                'lost': ("UPDATE tasks SET worker_started_at='recycled|1'",),
            }
            for statement in board_changes.get(state, ()):
                board.execute(statement)
            if state == 'missing':
                from gateway.session_controls import AuthorityConnection
                from hermes_state_runtime import RuntimeStoreError
                owner.db._execute_write(lambda c: c.execute('DELETE FROM session_admissions'))
                fresh = AuthorityConnection(owner, object(), {'user_id': 'owner', 'native_bootstrap': True})
                monkeypatch.setattr('gateway.session_local_recovery.restore_local_session_settled',
                                    lambda *a, **k: pytest.fail('restored behind a marker with no admission'))
                monkeypatch.setattr(fresh, 'resume', lambda *a, **k: pytest.fail('attached behind a marker with no admission'))
                with pytest.raises(RuntimeStoreError, match='stale_kanban_claim'):
                    await run_task(fresh, params)
                assert not fresh.subscriptions
                await fresh.close()
                assert not list_session_admissions(owner.db, session_id=sid, pending_only=False)
                assert not observed
                return
            elif state == 'unknown':
                owner.db._execute_write(lambda c: c.execute("UPDATE session_admissions SET status='unknown'"))
            board.commit()
            aid = accepted['receipt']['admission_id']
            assert not observed
            if state in ('transient', 'psutil'):
                with monkeypatch.context() as m:
                    def unreadable(*args):
                        import psutil
                        if state == 'psutil':
                            raise psutil.AccessDenied()
                        raise OSError('board temporarily unreadable')
                    m.setattr('gateway.session_kanban._wakeable_card', unreadable)
                    await client.receipt(ref, {'admission_id': aid})
                    assert live.task is first
            await asyncio.gather(*(client.receipt(ref, {'admission_id': aid}) for _ in range(3)))
            if state == 'reclaimed':
                assert (await run_task(client, params))['receipt']['admission_id'] == aid
            if state in ('slow', 'retry'):
                assert live.task is first
                release.set()
            if state == 'persistent':
                second = live.task
                assert second is not first
                with pytest.raises(RuntimeError, match='preclaim failure'):
                    await second
                await client.receipt(ref, {'admission_id': aid})
                assert live.task is second
            elif state in ('bad_lease', 'expired', 'task_expired', 'run_expired', 'reclaimed', 'lost', 'wrong_owner', 'unknown'):
                assert live.task is first
            else:
                await live.task
                assert observed == [(aid, 1)]
            rows = list_session_admissions(owner.db, session_id=sid, pending_only=False)
            expected = 'terminal' if observed else 'unknown' if state == 'unknown' else 'queued'
            assert [(r['admission_id'], r['status']) for r in rows] == [(aid, expected)]
    finally:
        release.set()
        await client.close()
        owner.db.close()


async def _refused_before_commit(owner, client, params, monkeypatch, board, state):
    import json
    from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch
    from gateway.session_kanban import run_task
    from hermes_cli.kanban_owner_recovery import owner_reclaim_blocked
    from hermes_state_runtime import RuntimeStoreError
    submit = owner.submit

    async def draining(*args, **kwargs):
        if state != 'draining':
            board.execute('UPDATE task_runs SET claim_expires=1')
            board.execute('UPDATE tasks SET claim_expires=1, started_at=1')
            board.commit()
        owner.runner._draining = True
        return await submit(*args, **kwargs)

    monkeypatch.setattr(owner, 'submit', draining)
    with pytest.raises(RuntimeStoreError, match='runtime_draining'):
        await run_task(client, params)
    owner.runner._draining = False
    with pytest.raises(RuntimeStoreError, match='stale_kanban_claim'):
        await run_task(client, params)
    assert owner_reclaim_blocked(board, params['task_id'])
    monkeypatch.setattr('hermes_cli.kanban_db_dispatch._worker_alive', lambda *_: False)
    assert not owner_reclaim_blocked(board, params['task_id'])
    assert not owner.db._conn.execute('SELECT 1 FROM session_admissions').fetchone()
    monkeypatch.setattr(dispatch, '_classify_worker_exit', lambda pid: ('nonzero_exit', 1))
    if state == 'draining_ttl':
        monkeypatch.setattr(kb, '_worker_alive', dispatch._worker_alive)
        def gone(*_):
            raise ProcessLookupError
        assert kb.release_stale_claims(board, signal_fn=gone) == 1
    else:
        monkeypatch.setattr(kb, '_resolve_crash_grace_seconds', lambda: 0)
        dispatch.detect_crashed_workers(board, board='owned')
    assert tuple(board.execute('SELECT status, consecutive_failures FROM tasks').fetchone()) == ('ready', 0)
    metadata = json.loads(board.execute('SELECT metadata FROM task_runs').fetchone()[0])
    assert metadata['unstarted'] and metadata['infrastructure']


async def _retry_before_commit(owner, client, params, monkeypatch):
    from gateway.session_kanban import run_task
    from gateway.session_controls import AuthorityConnection
    from unittest.mock import AsyncMock
    submit = AsyncMock(wraps=owner.submit)
    monkeypatch.setattr(owner, 'submit', submit)
    attach = owner.attach
    paused, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def gated(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            paused.set()
            await resume.wait()
        return await attach(*args, **kwargs)

    monkeypatch.setattr(owner, 'attach', gated)
    other = AuthorityConnection(owner, object(), {'user_id': 'owner', 'native_bootstrap': True})
    original = asyncio.create_task(run_task(client, params))
    await asyncio.wait_for(paused.wait(), 5)
    from gateway import session_authority
    waiting = asyncio.Event()
    turn = session_authority.keyed_turn
    monkeypatch.setattr(session_authority, 'keyed_turn', lambda table, key: turn(table, key, queued=waiting.set))
    retry = asyncio.create_task(run_task(other, params))
    try:
        # The queued caller must observe the original write even if that socket goes away.
        await asyncio.wait_for(waiting.wait(), 5)
        original.cancel()
        with pytest.raises(asyncio.CancelledError):
            await original
        await client.close()
        resume.set()
        answer = await asyncio.wait_for(retry, 5)
        assert len(calls) == 2
        submit.assert_awaited_once()
        assert client.actor not in owner.sessions[answer['session_id']].subscribers.values()
        return answer
    finally:
        resume.set()
        await other.close()


@pytest.mark.parametrize('change', ["launcher_exited", "UPDATE task_runs SET claim_expires=1",
                                    "UPDATE tasks SET claim_expires=NULL",
                                    "UPDATE tasks SET status='ready',current_run_id=NULL"])
def test_claim_lost_before_bind(tmp_path, monkeypatch, change):
    from dataclasses import asdict
    from gateway.session_kanban import bind_worker_context, build_kanban_policy
    from hermes_cli.kanban_db_connect import connect
    from hermes_state_runtime import RuntimeStoreError
    _, _, connection, params = _claimed_card(tmp_path, monkeypatch)
    policy, _ = build_kanban_policy(connection, params, {
        'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': []}})
    monkeypatch.setattr('gateway.session_kanban._watch_submitter', lambda *_: pytest.fail('stale bind'))
    with closing(connect(board='owned')) as board:
        if change == 'launcher_exited':
            from hermes_cli.kanban_db_dispatch import _set_worker_pid
            _set_worker_pid(board, params['task_id'], os.getpid())
            monkeypatch.setattr('hermes_cli.kanban_db_dispatch._worker_alive', lambda *_: False)
        else:
            board.execute(change)
        board.commit()
        with pytest.raises(RuntimeStoreError, match='stale_kanban_claim'):
            bind_worker_context({'policy': asdict(policy)})
        assert not board.execute("SELECT 1 FROM task_events WHERE kind='worker_bound'").fetchone()


@pytest.mark.parametrize('evidence', ['worker_bound', 'worker_result', 'worker_lost'])
def test_an_already_executed_run_never_binds_again(tmp_path, monkeypatch, evidence):
    """A queued owner snapshot restored over a surviving bound run must not start a second
    execution of that attempt, even with a live lease and launcher."""
    from dataclasses import asdict
    from gateway.session_kanban import bind_worker_context, build_kanban_policy
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.kanban_db_dispatch import _set_worker_pid
    from hermes_state_runtime import RuntimeStoreError
    _, _, connection, params = _claimed_card(tmp_path, monkeypatch)
    policy, _ = build_kanban_policy(connection, params, {
        'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': []}})
    monkeypatch.setattr('gateway.session_kanban._watch_submitter', lambda *_: None)
    with closing(connect(board='owned')) as board:
        _set_worker_pid(board, params['task_id'], os.getpid())
        with kb.write_txn(board):
            kb._append_event(board, params['task_id'], evidence, {'pid': 1, 'claim_lock': params['claim_lock']},
                             run_id=params['run_id'])
        with pytest.raises(RuntimeStoreError, match='stale_kanban_claim'):
            bind_worker_context({'policy': asdict(policy)})
        kinds = [r[0] for r in board.execute("SELECT kind FROM task_events WHERE kind IN "
                                             "('worker_bound','worker_result','worker_lost')")]
        assert kinds == [evidence]


@pytest.mark.parametrize('change', ["UPDATE task_runs SET claim_expires=1", "UPDATE tasks SET claim_expires=1",
                                    "UPDATE task_runs SET claim_expires='bad'", "UPDATE tasks SET claim_expires=NULL"])
def test_an_expired_claim_gets_no_fresh_policy(tmp_path, monkeypatch, change):
    """A slow launcher arriving after either lease expired reserves no quota, builds no context
    and writes nothing to the board."""
    from gateway.session_kanban import build_kanban_policy
    from hermes_cli.kanban_db_connect import connect
    from hermes_state_runtime import RuntimeStoreError
    _, _, connection, params = _claimed_card(tmp_path, monkeypatch)
    monkeypatch.setattr('hermes_cli.kanban_db.build_worker_context', lambda *_: pytest.fail('fresh context'))
    monkeypatch.setattr('gateway.session_kanban._admit_kanban', lambda *a, **k: pytest.fail('quota reserved'))
    with closing(connect(board='owned')) as board:
        board.execute(change)
        board.commit()
        before = board.execute('SELECT COUNT(*), MAX(id) FROM task_events').fetchone()
        status = board.execute('SELECT status FROM tasks').fetchone()
        # The board-read wrapper reports every refusal there as invalid_kanban_claim (as empty_store).
        with pytest.raises(RuntimeStoreError, match='invalid_kanban_claim'):
            build_kanban_policy(connection, params, {
                'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': []}})
        assert board.execute('SELECT COUNT(*), MAX(id) FROM task_events').fetchone() == before
        assert board.execute('SELECT status FROM tasks').fetchone() == status

@pytest.mark.asyncio
async def test_retired_attempt_retry_only_reads_its_receipt(tmp_path, monkeypatch):
    """A retired session's exact retry returns its durable terminal receipt: no fresh policy, session
    or FIFO. A retry naming another claim for that run is refused."""
    from gateway import run, session_kanban
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_controls import AuthorityConnection
    from gateway.session_kanban import run_task
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.kanban_db_dispatch import _set_worker_pid
    from hermes_state_mutation_retirement import retire_sessions, retired_session
    from hermes_state_runtime import RuntimeStoreError
    from tests.fakes.runtime_owner import initialize_session_authority

    task, _, _, params = _claimed_card(tmp_path, monkeypatch)
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {
        'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store._db, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None)
    owner = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='fixture')
    client = AuthorityConnection(owner, object(), {'user_id': 'owner', 'native_bootstrap': True})
    executed = []

    async def execute(authority, ref, row):
        executed.append(row['admission_id'])
        return 'ok'

    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)
    try:
        with closing(connect(board='owned')) as board:
            _set_worker_pid(board, task.id, os.getpid())
        accepted = await run_task(client, params)
        sid, aid = accepted['session_id'], accepted['receipt']['admission_id']
        await owner.sessions[sid].task
        assert executed == [aid]
        await client.close()
        owner.sessions.pop(sid, None)

        def retire(conn):
            retire_sessions(conn, [sid])
            conn.execute('DELETE FROM sessions WHERE id=?', (sid,))
        owner.db._execute_write(retire)
        assert retired_session(owner.db, sid)
        monkeypatch.setattr(session_kanban, 'build_kanban_policy', lambda *a: pytest.fail('fresh policy'))
        monkeypatch.setattr('gateway.session_local.create_local_session_async', lambda *a, **k: pytest.fail('new session'))
        retry = AuthorityConnection(owner, object(), {'user_id': 'owner', 'native_bootstrap': True})
        answer = await run_task(retry, params)
        assert (answer['session_id'], answer['receipt']['admission_id'], answer['receipt']['status']) == (
            sid, aid, 'terminal')
        assert sid not in owner.sessions and executed == [aid]
        with pytest.raises(RuntimeStoreError, match='stale_kanban_claim'):
            await run_task(retry, dict(params, claim_lock='other:1'))
        await retry.close()
    finally:
        await client.close()
        owner.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['none', 'launcher_exited', 'UPDATE task_runs SET claim_expires=1',
                                    'UPDATE tasks SET claim_expires=1',
                                    "UPDATE tasks SET status='ready',current_run_id=NULL",
                                    'board_before_registration', 'board_before_marker'])
async def test_claim_lost_after_wake_before_bind(tmp_path, monkeypatch, change):
    """A poll wakes the failed drain after a successful eligibility read. If the launcher exits,
    a lease expires or the dispatcher reclaims before the recovered worker binds, the real bind
    refuses: no worker_bound event, no execution and no replacement admission. The same holds when
    the board is restored to a snapshot from before the launcher registered or before the owner
    marked this admission, while the owner store keeps the queued row."""
    from dataclasses import asdict
    from gateway import run, session_local_recovery
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_contract import SessionRef
    from gateway.session_controls import AuthorityConnection
    from gateway.session_kanban import bind_worker_context, run_task
    from gateway.session_policy import restore_policy
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.kanban_db_dispatch import _set_worker_pid
    from hermes_state_local import local_receipt
    from hermes_state_runtime import RuntimeStoreError, list_session_admissions
    from tests.fakes.runtime_owner import initialize_session_authority

    task, _, _, params = _claimed_card(tmp_path, monkeypatch)
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {
        'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': []}})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, 'environ', dict(os.environ))
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store._db, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None)
    owner = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='fixture')
    client = AuthorityConnection(owner, object(), {'user_id': 'owner', 'native_bootstrap': True})
    restore = session_local_recovery.restore_local_session
    failed, woken, proceed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    bound, executed = [], []

    def preflight(*args):
        if not failed.is_set() and list_session_admissions(owner.db, session_id=args[1]):
            loop.call_soon_threadsafe(failed.set)
            raise RuntimeError('preclaim failure')
        return restore(*args)

    async def execute(authority, ref, row):
        woken.set()
        await proceed.wait()
        frame = {'policy': asdict(restore_policy(local_receipt(authority.db, ref.session_id)['policy'])),
                 'scope': {'session_id': ref.session_id}}
        try:
            await asyncio.to_thread(bind_worker_context, frame)
        except RuntimeStoreError as exc:
            bound.append(str(exc))
            raise
        bound.append('bound')
        executed.append(row['admission_id'])
        return 'ok'

    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)
    monkeypatch.setattr('gateway.session_kanban._watch_submitter', lambda *_: None)
    try:
        with closing(connect(board='owned')) as board:
            _set_worker_pid(board, task.id, os.getpid())
            monkeypatch.setattr(session_local_recovery, 'restore_local_session', preflight)
            accepted = await run_task(client, params)
            sid, aid = accepted['session_id'], accepted['receipt']['admission_id']
            ref, live = SessionRef(owner.profile_id, sid), owner.sessions[sid]
            await asyncio.wait_for(failed.wait(), 5)
            with pytest.raises(RuntimeError, match='preclaim failure'):
                await live.task
            # The eligibility read succeeds against an intact claim and wakes the FIFO once.
            await client.receipt(ref, {'admission_id': aid})
            await asyncio.wait_for(woken.wait(), 5)
            assert live.kanban_recovery == aid
            if change == 'launcher_exited':
                monkeypatch.setattr('hermes_cli.kanban_db_dispatch._worker_alive', lambda *_: False)
            elif change == 'board_before_registration':
                board.execute("DELETE FROM task_events WHERE kind IN ('spawned','worker_registered','owner_admitted')")
                board.execute('UPDATE tasks SET worker_pid=NULL, worker_started_at=NULL')
                board.execute('UPDATE task_runs SET worker_pid=NULL, worker_started_at=NULL')
                board.commit()
            elif change == 'board_before_marker':
                board.execute("DELETE FROM task_events WHERE kind='owner_admitted'")
                board.commit()
            elif change != 'none':
                board.execute(change)
                board.commit()
            proceed.set()
            if change == 'none':
                await live.task
                assert bound == ['bound'] and executed == [aid]
            else:
                # The owner books the refused turn; only the bind's refusal matters here.
                await asyncio.gather(live.task, return_exceptions=True)
                assert bound == ['stale_kanban_claim'] and not executed
                assert not board.execute("SELECT 1 FROM task_events WHERE kind='worker_bound'").fetchone()
                # A later poll cannot wake it a second time.
                await client.receipt(ref, {'admission_id': aid})
                assert bound == ['stale_kanban_claim']
            rows = list_session_admissions(owner.db, session_id=sid, pending_only=False)
            assert [r['admission_id'] for r in rows] == [aid]
            assert owner.db._conn.execute('SELECT COUNT(*) FROM session_admissions').fetchone()[0] == 1
    finally:
        proceed.set()
        await client.close()
        owner.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('snapshot', ['before_marker', 'before_registration'])
async def test_reconnect_after_marker_loss_never_remarks_or_resubmits(tmp_path, monkeypatch, snapshot):
    """The board loses this run's owner marker (restored to a snapshot from before it) while the
    owner store keeps the queued admission. The launcher's exact kanban.run reconnect must not
    publish a new marker, submit, or schedule the FIFO: it is refused with one admission and no
    execution, so a later bind cannot meet a freshly manufactured marker."""
    from unittest.mock import AsyncMock
    from gateway import run, session_local_recovery
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_controls import AuthorityConnection
    from gateway.session_kanban import run_task
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.kanban_db_dispatch import _set_worker_pid
    from hermes_state_runtime import RuntimeStoreError, list_session_admissions
    from tests.fakes.runtime_owner import initialize_session_authority

    task, _, _, params = _claimed_card(tmp_path, monkeypatch)
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {
        'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store._db, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None)
    owner = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='fixture')
    client = AuthorityConnection(owner, object(), {'user_id': 'owner', 'native_bootstrap': True})
    restore = session_local_recovery.restore_local_session
    failed = asyncio.Event()
    loop = asyncio.get_running_loop()
    executed = []

    def preflight(*args):
        if not failed.is_set() and list_session_admissions(owner.db, session_id=args[1]):
            loop.call_soon_threadsafe(failed.set)
            raise RuntimeError('preclaim failure')
        return restore(*args)

    async def execute(authority, ref, row):
        executed.append(row['admission_id'])
        return 'ok'

    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)
    monkeypatch.setattr('gateway.session_kanban._watch_submitter', lambda *_: None)
    other = AuthorityConnection(owner, object(), {'user_id': 'owner', 'native_bootstrap': True})
    try:
        with closing(connect(board='owned')) as board:
            _set_worker_pid(board, task.id, os.getpid())
            monkeypatch.setattr(session_local_recovery, 'restore_local_session', preflight)
            accepted = await run_task(client, params)
            sid, aid = accepted['session_id'], accepted['receipt']['admission_id']
            await asyncio.wait_for(failed.wait(), 5)
            with pytest.raises(RuntimeError, match='preclaim failure'):
                await owner.sessions[sid].task
            board.execute("DELETE FROM task_events WHERE kind='owner_admitted'")
            if snapshot == 'before_registration':
                board.execute("DELETE FROM task_events WHERE kind IN ('spawned','worker_registered')")
                board.execute('UPDATE tasks SET worker_pid=NULL, worker_started_at=NULL')
                board.execute('UPDATE task_runs SET worker_pid=NULL, worker_started_at=NULL')
            board.commit()
            submit = AsyncMock(wraps=owner.submit)
            monkeypatch.setattr(owner, 'submit', submit)
            # The original reply was lost: the same launcher reconnects with the exact attempt.
            with pytest.raises(RuntimeStoreError, match='stale_kanban_claim'):
                await run_task(other, params)
            submit.assert_not_awaited()
            assert not board.execute("SELECT 1 FROM task_events WHERE kind IN ('owner_admitted','worker_bound')").fetchone()
            for _ in range(20):  # a scheduled drain would start within these loop turns
                await asyncio.sleep(0)
            assert owner.sessions[sid].task.done() and not executed
            assert [r['admission_id'] for r in list_session_admissions(owner.db, session_id=sid, pending_only=False)] == [aid]
            assert owner.db._conn.execute('SELECT COUNT(*) FROM session_admissions').fetchone()[0] == 1
    finally:
        await other.close()
        await client.close()
        owner.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('snapshot', ['before_marker', 'before_registration'])
async def test_marker_lost_after_reconnect_preflight_never_remarks_or_resubmits(tmp_path, monkeypatch, snapshot):
    """The exact reconnect's preflight sees the original marker and queued admission, then the
    board loses the marker while restore awaits I/O. The writer recheck must refuse: no new
    marker, submission, FIFO scheduling or execution, and still exactly one admission."""
    from unittest.mock import AsyncMock
    from gateway import run, session_local_recovery
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_controls import AuthorityConnection
    from gateway.session_kanban import run_task
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.kanban_db_dispatch import _set_worker_pid
    from hermes_state_runtime import RuntimeStoreError, list_session_admissions
    from tests.fakes.runtime_owner import initialize_session_authority

    task, _, _, params = _claimed_card(tmp_path, monkeypatch)
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {
        'model': {'default': 'loop-model', 'provider': 'custom'}, 'platform_toolsets': {'cli': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store._db, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None)
    owner = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='fixture')
    client = AuthorityConnection(owner, object(), {'user_id': 'owner', 'native_bootstrap': True})
    restore = session_local_recovery.restore_local_session
    settled = session_local_recovery.restore_local_session_settled
    failed = asyncio.Event()
    loop = asyncio.get_running_loop()
    executed, restored = [], []

    def preflight(*args):
        if not failed.is_set() and list_session_admissions(owner.db, session_id=args[1]):
            loop.call_soon_threadsafe(failed.set)
            raise RuntimeError('preclaim failure')
        return restore(*args)

    async def execute(authority, ref, row):
        executed.append(row['admission_id'])
        return 'ok'

    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)
    monkeypatch.setattr('gateway.session_kanban._watch_submitter', lambda *_: None)
    other = AuthorityConnection(owner, object(), {'user_id': 'owner', 'native_bootstrap': True})
    try:
        with closing(connect(board='owned')) as board:
            _set_worker_pid(board, task.id, os.getpid())
            monkeypatch.setattr(session_local_recovery, 'restore_local_session', preflight)
            accepted = await run_task(client, params)
            sid, aid = accepted['session_id'], accepted['receipt']['admission_id']
            await asyncio.wait_for(failed.wait(), 5)
            with pytest.raises(RuntimeError, match='preclaim failure'):
                await owner.sessions[sid].task

            async def lose_marker(authority, session_id):
                # Barrier: the preflight has already accepted the marker and admission.
                assert board.execute("SELECT 1 FROM task_events WHERE kind='owner_admitted'").fetchone()
                board.execute("DELETE FROM task_events WHERE kind='owner_admitted'")
                if snapshot == 'before_registration':
                    board.execute("DELETE FROM task_events WHERE kind IN ('spawned','worker_registered')")
                    board.execute('UPDATE tasks SET worker_pid=NULL, worker_started_at=NULL')
                    board.execute('UPDATE task_runs SET worker_pid=NULL, worker_started_at=NULL')
                board.commit()
                restored.append(session_id)
                return await settled(authority, session_id)

            monkeypatch.setattr(session_local_recovery, 'restore_local_session_settled', lose_marker)
            submit = AsyncMock(wraps=owner.submit)
            monkeypatch.setattr(owner, 'submit', submit)
            with pytest.raises(RuntimeStoreError, match='stale_kanban_claim'):
                await run_task(other, params)
            assert restored == [sid]
            submit.assert_not_awaited()
            assert not board.execute("SELECT 1 FROM task_events WHERE kind IN ('owner_admitted','worker_bound')").fetchone()
            for _ in range(20):  # a scheduled drain would start within these loop turns
                await asyncio.sleep(0)
            assert owner.sessions[sid].task.done() and not executed
            assert [r['admission_id'] for r in list_session_admissions(owner.db, session_id=sid, pending_only=False)] == [aid]
            assert owner.db._conn.execute('SELECT COUNT(*) FROM session_admissions').fetchone()[0] == 1
    finally:
        await other.close()
        await client.close()
        owner.db.close()
