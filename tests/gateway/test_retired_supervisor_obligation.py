"""Supervisor check-ins are retired: a delivery obligation one left behind is abandoned, never sent."""
from types import SimpleNamespace

import pytest


class _Adapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, metadata=None):
        self.sent.append((chat_id, content))
        return SimpleNamespace(success=True, raw_response={}, message_id="m1")


def _row(obligation_id, *, supervisor_checkin):
    return {"obligation_id": obligation_id, "session_key": "agent:main:telegram:dm:1", "platform": "telegram",
            "chat_id": "1", "thread_id": None, "content": f"reply {obligation_id}", "needs_marker": False,
            "profile": "default", "attempts": 1, "supervisor_checkin": supervisor_checkin}


@pytest.mark.asyncio
async def test_a_retired_check_in_obligation_is_abandoned_and_an_ordinary_one_still_delivers(monkeypatch, caplog):
    import gateway.delivery_ledger as ledger
    from gateway.delivery_recovery import RuntimeDeliveryRecoveryMixin

    abandoned, delivered = [], []
    monkeypatch.setattr(ledger, "abandon_obligation", lambda oid, reason: abandoned.append((oid, reason)))
    monkeypatch.setattr(ledger, "mark_delivered", lambda oid, result: delivered.append(oid))
    monkeypatch.setattr(ledger, "mark_failed", lambda oid, error: pytest.fail(f"{oid} failed: {error}"))
    adapter = _Adapter()

    class Runner(RuntimeDeliveryRecoveryMixin):
        async def _obligation_adapter(self, row):
            return adapter

        async def _redelivery_restart_note_event(self, row):
            return None

        async def _arm_flood_timers_for_waiting_rows(self):
            return None

    rows = [_row("legacy", supervisor_checkin=True), _row("ordinary", supervisor_checkin=False)]
    assert await Runner()._redeliver_claimed_obligations(rows) == 1
    assert abandoned == [("legacy", "supervisor_checkin_retired")]
    assert delivered == ["ordinary"]
    assert adapter.sent == [("1", "reply ordinary")]
    assert "Abandoning retired supervisor check-in delivery obligation legacy" in caplog.text
