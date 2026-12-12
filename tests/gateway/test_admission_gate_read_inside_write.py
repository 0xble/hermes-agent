"""A drain that begins after an admission handed the store its gate, but before the write reached the
gate's point, still refuses it: the owner's admission gate is read inside the write (the window a
write waiting on the SQLite writer spends), not decided before the write was queued."""
import asyncio
import sqlite3

import pytest
from persistence_assembly import close_stores_under, store_location


async def _msgraph_admission():
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.msgraph_webhook import MSGraphWebhookAdapter
    from gateway.run import GatewayRunner
    from tests.fakes.runtime_owner import initialize_session_authority
    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='gate-inside')
    authority._schedule = lambda ref: None  # the admission write is the subject, not the turn
    adapter = MSGraphWebhookAdapter(PlatformConfig(enabled=True, extra={
        'host': '127.0.0.1', 'client_state': 'owned', 'accepted_resources': ['users/owned']}))
    runner.adapters[Platform.MSGRAPH_WEBHOOK] = adapter
    runner._wire_adapter_handlers(adapter)
    event = adapter._build_message_event({'id': 'n1', 'subscriptionId': 's', 'resource': 'users/owned/x'}, 'id:n1')
    return authority, lambda: adapter._admit_notification(event)


@pytest.mark.asyncio
async def test_a_drain_that_begins_after_the_gate_was_handed_over_refuses_the_write(tmp_path, monkeypatch):
    from gateway.session_persistence import authority_persistence
    from persistence.core.errors import AuthorityRefusal
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    authority, admit = await _msgraph_admission()
    admissions = authority_persistence(authority).admissions
    real_admit = type(admissions).admit

    def drain_then_write(self, **kwargs):
        authority.retiring = True  # the caller already built its gate; the write has not reached it
        return real_admit(self, **kwargs)
    monkeypatch.setattr(type(admissions), 'admit', drain_then_write)

    with pytest.raises(AuthorityRefusal) as refused:
        await asyncio.wait_for(admit(), 30)
    assert refused.value.reason == 'runtime_draining'
    location = store_location(authority.persistence.scope)
    assert location is not None
    with sqlite3.connect(location) as conn:
        assert conn.execute('SELECT COUNT(*) FROM session_admissions').fetchone()[0] == 0
    await asyncio.to_thread(close_stores_under, authority.persistence.scope.profile_dir)
