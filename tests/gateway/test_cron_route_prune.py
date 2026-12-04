"""A live gateway sweeps finished cron runs' routes out of the routing index (#6565).

Every cron fire mints its own local session and route. The load-time prune removes ended cron routes
only at startup, so a long-lived gateway still gained one dead route per run, and every full save
serialized and rewrote all of them under the store lock. A run whose detached worker outlived
``run_job`` ends its row later, so the sweep must catch it on a later pass. Other local routes keep
the #140642 protection.
"""
from datetime import datetime
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.session import SessionEntry, SessionSource
from hermes_state_keys import CRON_PRINCIPAL_ID


async def _store_with_person_session(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session
    from tests.fakes.runtime_owner import initialize_session_authority

    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store._db, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None)
    authority = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='fixture')
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    ref = create_local_session(authority, connection.actor, {'request_id': 'r', 'source': 'gui',
                                                             'cwd': str(tmp_path), 'model': 'm', 'toolsets': []})
    return store, authority, connection, ref


def _add_cron_route(store, sid):
    source = SessionSource(platform=Platform.LOCAL, chat_id=sid, user_id=CRON_PRINCIPAL_ID, chat_type='dm')
    route = store._generate_session_key(source)
    store._db.create_session(sid, 'cron', session_key=route, chat_id=sid, chat_type='dm', user_id=CRON_PRINCIPAL_ID)
    now = datetime.now()
    entry = SessionEntry(route, sid, now, now, origin=source, platform=Platform.LOCAL)
    with store._lock:
        store._entries[route] = entry
        store._save()
    return route


@pytest.mark.asyncio
async def test_the_sweep_drops_only_ended_cron_routes(tmp_path, monkeypatch):
    store, authority, connection, ref = await _store_with_person_session(tmp_path, monkeypatch)
    try:
        person = authority.sessions[ref.session_id].route
        authority.db.end_session(ref.session_id, 'ws_orphan_reap')
        done = _add_cron_route(store, 'cron-done')
        late = _add_cron_route(store, 'cron-late')
        store._db.end_session('cron-done', 'cron_complete')

        assert store.prune_ended_cron_routes() == 1
        assert set(store._entries) == {person, late}, 'an open run and a person\'s ended local route stay (#140642)'
        assert done not in store._db.load_gateway_routing_entries(scope=store._routing_scope())

        # A detached worker finalizes its row after run_job returned: the next sweep takes it.
        store._db.end_session('cron-late', 'cron_complete')
        assert store.prune_ended_cron_routes() == 1
        assert set(store._entries) == {person}
        assert late not in store._db.load_gateway_routing_entries(scope=store._routing_scope())
    finally:
        await connection.close()
        authority.db.close()
