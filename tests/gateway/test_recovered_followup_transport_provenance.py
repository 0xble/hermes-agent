"""A restart-recovered follow-up must reach durable admission, not die as accepted-without-turn.

Regression for #7468: a follow-up rebuilt from the shutdown spool carries a source restored from
durable state, which has no transport adapter reference. The runner's own recovery dispatch picks
the adapter, so it must stamp that adapter as transport provenance before admission.
"""

import weakref

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.run_pending_recovery import _recovered_followup_event
from gateway.session import SessionSource
from tests.gateway.restart_test_helpers import RestartTestAdapter
from tests.waiting import async_wait_until


def _all_admissions(db):
    with db._read_ctx() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM session_admissions")]


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", ["none", "replaced-adapter"])
async def test_restored_followup_without_transport_ref_is_admitted_by_recovery_dispatch(monkeypatch, prior):
    from gateway.run import GatewayRunner
    from gateway.session_authority import SessionAuthority
    from tests.fakes.runtime_owner import initialize_session_authority

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    monkeypatch.setattr(SessionAuthority, "_schedule", lambda self, ref: None)
    runner = GatewayRunner(GatewayConfig())
    adapter = RestartTestAdapter()
    runner.adapters[Platform.TELEGRAM] = adapter
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="owner")
    runner._wire_adapter_handlers(adapter)
    # Restored origins come from the sessions row: no wire-invisible transport provenance.
    restored = SessionSource(platform=Platform.TELEGRAM, chat_id="42", chat_type="dm", user_id="42")
    assert getattr(restored, "_transport_adapter_ref", None) is None
    replaced = RestartTestAdapter()
    if prior == "replaced-adapter":
        # A reconnect swapped the adapter after this source was stamped; the old one is still alive
        # but no longer registered, which admission refuses rather than rebinds.
        restored._transport_adapter_ref = weakref.ref(replaced)
    data = {"text": "saved question", "recovery_id": "hermes-recovery-7468", "_recovery_spool_ts": 1_700_000_000}
    event = _recovered_followup_event(data, restored, "42")
    event._hermes_recovered_followup = True
    key = runner._session_key_for_source(restored)
    try:
        await runner._dispatch_startup_restore_event(event, key)
        assert runner._transport_owner(event.source)[0] is adapter
        assert event._gateway_accepted is True
        await async_wait_until(lambda: any(r["request_id"] == data["recovery_id"] for r in _all_admissions(authority.db)))
        rows = [row for row in _all_admissions(authority.db) if row["request_id"] == data["recovery_id"]]
        assert len(rows) == 1
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_startup_queued_wire_event_without_transport_ref_is_not_stamped(monkeypatch):
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    runner = GatewayRunner(GatewayConfig())
    adapter = RestartTestAdapter()
    runner.adapters[Platform.TELEGRAM] = adapter
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="42", chat_type="dm", user_id="42")
    event = MessageEvent(text="live message", source=source, user_id="42")
    assert getattr(event, "_hermes_recovered_followup", False) is False

    async def refuse(ev):
        ev._gateway_accepted = False

    adapter.handle_message = refuse
    await runner._dispatch_startup_restore_event(event, runner._session_key_for_source(source))
    assert getattr(source, "_transport_adapter_ref", None) is None
