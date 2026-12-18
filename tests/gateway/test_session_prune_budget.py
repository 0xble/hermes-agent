"""The owner's default leaves room inside the prune client's timeout."""
import asyncio
from types import SimpleNamespace

import pytest
from persistence_assembly import close_stores_under


@pytest.mark.asyncio
async def test_owner_prune_default_tracks_the_client_timeout(monkeypatch):
    import gateway.session_prune as owner
    import gateway.session_runtime_workers as workers
    import hermes_cli.sessions_owner as client

    authority = SimpleNamespace(profile_id="synthetic", _require_admission_open=lambda: None)
    connection = SimpleNamespace(native_owner=True, authority=authority,
                                 actor=SimpleNamespace(profile_id="synthetic", capabilities={"session:operator"}))
    monkeypatch.setattr(client, "PRUNE_RPC_TIMEOUT", 400)
    monkeypatch.setattr(workers, "track_mutation", lambda authority, coroutine: asyncio.create_task(coroutine))

    async def apply(authority, filters, never_active, within_window, max_seconds):
        return max_seconds
    monkeypatch.setattr(owner, "_apply", apply)
    assert await owner.prune(connection, None, {"filters": {}, "now": True}) == 360
    assert await owner.prune(connection, None, {"filters": {}, "now": True, "max_seconds": 7}) == 7


@pytest.mark.asyncio
async def test_owner_never_active_prune_runs_on_the_owners_persistence_handle(tmp_path):
    """The never-active pass holds the store's prune slot through the owner's own persistence handle,
    the one ``open_persistence`` returns in production, not only through a raw backend store."""
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_prune import _apply
    from persistence_assembly import Persistence
    from tests.fakes.runtime_owner import initialize_session_authority
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None,
                             _evict_cached_agent=lambda route: None)
    owner = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='fixture')
    try:
        assert isinstance(owner.persistence, Persistence)
        assert await _apply(owner, None, 30) == {'deleted': 0, 'routing_deleted': 0, 'skipped': 0}
    finally:
        close_stores_under(owner.persistence.scope.profile_dir)
