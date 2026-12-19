"""A2A forward and hosted-room member creation commit their session off the owner loop (N90 siblings):
a held SQLite writer must not stall every session, Stop and socket while either creates. A stall is
decided by loop progress while each write waits, not wall time (``tests.loop_progress``)."""
import asyncio
import sqlite3
import threading
from types import SimpleNamespace

import pytest
from persistence_assembly import close_stores_under, store_location
from tests.fixtures.storage_read import session_row
from tests.loop_progress import LoopProgressProbe

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes


def _hold(db_path):
    held, release = threading.Event(), threading.Event()

    def hold_writer():  # another process's writer
        other = sqlite3.connect(db_path, timeout=10)
        other.execute('BEGIN IMMEDIATE')
        held.set()
        release.wait(5)
        other.rollback()
        other.close()
    threading.Thread(target=hold_writer, daemon=True).start()
    assert held.wait(5)
    return release


async def _create_while_held(create, release, probe):
    task = asyncio.ensure_future(create())
    try:
        await probe.measured('the creation write')
        release.set()
        return await asyncio.wait_for(task, 30)
    finally:
        release.set()


@pytest.mark.asyncio
async def test_a2a_forward_creation_commits_off_the_owner_loop(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from tests.fakes.runtime_owner import initialize_session_authority
    from gateway.session_controls import AuthorityConnection

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {'default': 'fixture'}, 'platform_toolsets': {'cli': []}})
    monkeypatch.setattr(run, '_resolve_gateway_model', lambda config: 'fixture')
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = run.GatewayRunner.__new__(run.GatewayRunner)
    runner.adapters, runner.session_store, runner._session_db, runner._draining = {}, store, store.persistence, False
    authority = await initialize_session_authority(runner, profile_id='target', instance_id='test')
    authority._schedule = lambda ref: None
    conn = AuthorityConnection(authority, SimpleNamespace(write=lambda frame: None), {'user_id': 'producer'})
    params = dict(agent='dev', tenant='team', peer='alice', context_id='ctx', text='hello')
    warm = await conn.dispatch({'id': 0, 'method': 'a2a.forward', 'params': dict(params, context_id='warm', input_id='w')})
    assert 'result' in warm, warm  # cold imports are not the write under test
    release = await asyncio.to_thread(_hold, store_location(authority.persistence.scope))
    probe = LoopProgressProbe()
    probe.slow_writes(monkeypatch, 'the A2A forward creation')
    response = await _create_while_held(
        lambda: conn.dispatch({'id': 1, 'method': 'a2a.forward', 'params': dict(params, input_id='first')}), release, probe)
    try:
        assert 'result' in response, response
        probe.assert_kept_serving('the A2A forward creation')
    finally:
        await conn.close()
        close_stores_under(authority.persistence.scope.profile_dir)


def test_hosted_member_creation_commits_off_the_owner_loop(hosted_owner, monkeypatch):
    from gateway.session_hosted_rpc import HostedRoomAuthorityRPC

    authority, loop, principal, _ = hosted_owner

    def rpc(room):
        return HostedRoomAuthorityRPC(authority, loop, room_id=room, member_id='one', profile='default',
                                      principal=principal, authorize=lambda *a: True)
    coords = {'profile': 'default', 'source': 'bot_room'}
    rpc('warm').create(**coords, title='Group: warm')  # cold imports are not the write under test
    member = rpc('room')
    release = _hold(store_location(authority.persistence.scope))
    probe = LoopProgressProbe(loop)
    probe.slow_writes(monkeypatch, 'the hosted member creation')

    async def create():
        return await _create_while_held(lambda: member._dispatch('create', dict(coords, title='Group: room')),
                                        release, probe)
    created = asyncio.run_coroutine_threadsafe(create(), loop).result(40)
    assert created['session_id'] == member.ref.session_id
    assert session_row(authority.persistence, member.ref.session_id)['title'] == 'Group: room'
    probe.assert_kept_serving('the hosted member creation')
