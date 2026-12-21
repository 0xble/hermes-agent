"""Registration failures, duplicate calls and recovery of a lost receipt."""

import logging
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from agent.subagents import background as ad
from tests.tools.async_delegation_test_helpers import _clean_state as _clean_state, _drain_for


def test_failed_registration_releases_the_slot_but_failed_pruning_keeps_the_dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    ad.claim_completion_delivery("nope", "claim-1")
    ran = []

    def dispatch(goal):
        def run():
            ran.append(goal)
            return {"status": "completed", "summary": goal}

        return ad.dispatch_async_delegation(
            goal=goal, context=None, toolsets=None, role="leaf", model=None, session_key="chat",
            runner=run, max_async_children=1,
        )

    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        conn.execute("CREATE TRIGGER refuse BEFORE INSERT ON async_delegations "
                     "BEGIN SELECT RAISE(ABORT, 'private failure'); END")
        refused = dispatch("first")
        assert refused["status"] == "rejected" and refused["reason"] == "admission_failed"
        assert "private failure" not in refused["error"]
        assert not ad.has_live_for_session(session_key="chat") and ad.active_count() == 0
        assert conn.execute("SELECT count(*) FROM async_delegations").fetchone() == (0,)
        conn.execute("DROP TRIGGER refuse")

    def fail_prune():
        raise sqlite3.OperationalError("cleanup unavailable")

    monkeypatch.setattr(ad, "_prune_durable_records", fail_prune)
    accepted = dispatch("second")
    assert accepted["status"] == "dispatched"
    unit = accepted["delegation_id"]
    event = _drain_for(unit)
    stored = ad.get_durable_delegation(unit)
    assert event is not None and event["summary"] == "second"
    assert stored is not None and stored["result"]["summary"] == "second"
    assert ran == ["second"]


def test_lost_local_registration_reply_cannot_create_a_phantom_completion(monkeypatch):
    persist = ad._persist_dispatch
    ids = []

    def lost_reply(record):
        persist(record)
        ids.append(record["delegation_id"])
        raise TimeoutError("reply lost after commit")

    monkeypatch.setattr(ad, "_persist_dispatch", lost_reply)
    monkeypatch.setattr(ad, "_get_executor", lambda n: pytest.fail("tried to schedule"))
    refused = ad.dispatch_async_delegation(
        goal="task", context=None, toolsets=None, role="leaf", model=None, session_key="chat",
        runner=lambda: pytest.fail("ran"),
    )
    assert refused["reason"] == "admission_failed" and ad.active_count() == 0
    monkeypatch.setattr(ad, "_owner_liveness", lambda: lambda *_: False)
    assert ad.recover_abandoned_delegations() == 0
    assert ad.get_durable_delegation(ids[0]) is None


def test_duplicate_unit_cannot_replace_a_running_dispatch(monkeypatch, caplog):
    gate = threading.Event()
    monkeypatch.setattr(ad, "_new_delegation_id", lambda: "deleg_duplicate")

    def dispatch(goal):
        def run():
            gate.wait(10)
            return {"status": "completed", "summary": goal}

        return ad.dispatch_async_delegation(
            goal=goal, context=None, toolsets=None, role="leaf", model=None, session_key="chat", runner=run,
        )

    try:
        first = dispatch("original")
        assert first["status"] == "dispatched"
        with caplog.at_level(logging.WARNING, logger=ad.logger.name):
            refused = dispatch("duplicate")
        assert refused == {"status": "rejected", "accepted": False, "reason": "admission_failed", "error": ad.ADMISSION_CONFLICT_ERROR}
        assert any(r.levelno == logging.WARNING and "deleg_duplicate" in r.getMessage() for r in caplog.records)
        assert ad.active_count() == 1
    finally:
        gate.set()
    event = _drain_for(first["delegation_id"])
    assert event is not None and event["summary"] == "original"


@pytest.mark.parametrize("claimed", [False, True])
def test_duplicate_dispatch_after_restart_preserves_the_original(monkeypatch, caplog, claimed):
    unit = "deleg_retained"
    event = {"delegation_id": unit, "session_key": "original", "dispatched_at": time.time()}
    ad._persist_dispatch(event)
    if claimed:
        ad._persist_completion(event, {"summary": "original"})
        assert ad.claim_completion_delivery(unit, "recipient")
    saved = ad.get_durable_delegation(unit)
    assert saved is not None and saved["origin_session"] == "original"
    monkeypatch.setattr(ad, "_get_executor", lambda n: pytest.fail("tried to schedule"))
    with caplog.at_level(logging.WARNING, logger=ad.logger.name):
        refused = ad.dispatch_async_delegation_batch(
            delegation_id=unit, goals=["duplicate"], context=None, toolsets=None, role="leaf", model=None,
            session_key="other", runner=lambda: pytest.fail("ran"),
        )
    assert refused == {"status": "rejected", "accepted": False, "reason": "admission_failed", "error": ad.ADMISSION_CONFLICT_ERROR}
    assert not ad.active_count()
    assert [r.getMessage() for r in caplog.records if r.name == ad.logger.name] == [
        f"Async delegation {unit} refused: an ID of the call is already recorded"]
    assert ad.get_durable_delegation(unit) == saved
    if claimed:
        assert saved["result"] == {"summary": "original"} and saved["delivery_attempts"] == 1
        assert ad.complete_completion_delivery(unit, "recipient")


def test_disk_full_dispatch_rolls_back_the_capacity_slot(monkeypatch):
    """A storage failure after the capacity insert (a full disk on the dispatch write) must drop
    the record: leaving it behind would pin a slot of ``max_concurrent_children`` for the life of
    the process, so the very next delegation would be refused as if a child were still running."""
    from persistence.core.errors import DiskFull

    original = ad._persist_dispatch

    def full_disk(record):
        raise DiskFull("database or disk is full")

    monkeypatch.setattr(ad, "_persist_dispatch", full_disk)
    refused = ad.dispatch_async_delegation(
        goal="g", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: {"status": "completed", "summary": "done"}, max_async_children=1,
    )

    assert refused["status"] == "rejected"
    assert "Failed to schedule async delegation" in refused["error"]
    assert not ad._records, "the failed dispatch leaked its capacity slot"

    monkeypatch.setattr(ad, "_persist_dispatch", original)
    admitted = ad.dispatch_async_delegation(
        goal="g", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: {"status": "completed", "summary": "done"}, max_async_children=1,
    )

    assert admitted["status"] == "dispatched", admitted
    assert _drain_for(admitted["delegation_id"]) is not None
