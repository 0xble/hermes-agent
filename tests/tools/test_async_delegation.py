"""Tests for async (background) delegation — agent/subagents/background.py.

Covers the dispatch handle, non-blocking behavior, completion-event delivery
onto the shared process_registry.completion_queue, the rich re-injection block
formatting, capacity rejection, and crash handling.
"""

import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from contextlib import closing

import pytest

from agent.subagents import background as ad
from terminal_backends.process_registry import process_registry
from agent.completion_notices.rendering import format_process_notification
from tests.tools.async_delegation_test_helpers import wait_for_queued


_PENDING_EVENTS = []


def _completion_queue_empty(): return not _PENDING_EVENTS and process_registry.completion_queue.empty()
def _next_event():
    if _PENDING_EVENTS: return _PENDING_EVENTS.pop(0)
    return _next_queue_event()


def _next_queue_event():
    try: return process_registry.completion_queue.get_nowait()
    except queue.Empty: return None


@pytest.fixture(autouse=True)
def _clean_state():
    ad._reset_for_tests()
    _PENDING_EVENTS.clear()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()
    yield
    # Let released workers enqueue before teardown drains to avoid stragglers.
    deadline = time.monotonic() + 2.0
    while ad.active_count() and time.monotonic() < deadline:
        time.sleep(0.02)
    ad._reset_for_tests()
    _PENDING_EVENTS.clear()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


def _drain_one(timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        event = _next_event()
        if event is not None: return event
        time.sleep(0.02)
    return None


def _drain_for(delegation_id, timeout=5.0):
    """Drain until the event for *delegation_id* appears, retaining other events."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for index, evt in enumerate(_PENDING_EVENTS):
            if evt.get("delegation_id") == delegation_id:
                return _PENDING_EVENTS.pop(index)
        evt = _next_queue_event()
        if evt is None:
            time.sleep(0.02)
        elif evt.get("delegation_id") == delegation_id:
            return evt
        else: _PENDING_EVENTS.append(evt)
    return None


@pytest.mark.parametrize("mode", ["delete", "wal"])
def test_ledger_write_keeps_configured_state_db_journal_mode(tmp_path, monkeypatch, mode):
    """The ledger opens state.db through its store owner, which keeps the configured journal mode."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(f"database:\n  journal_mode: {mode}\n", encoding="utf-8")
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        assert conn.execute(f"PRAGMA journal_mode={mode}").fetchone()[0] == mode
        conn.execute("CREATE TABLE seed (x)")

    ad.claim_completion_delivery("nope", "claim-1")

    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == mode
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='async_delegations'"
        ).fetchone() == ("async_delegations",)


@pytest.mark.platforms("macos")
def test_ledger_store_preserves_wal_and_applies_macos_durability_barriers(
    tmp_path, monkeypatch
):
    """The ledger's state.db connection must carry the macOS write barriers."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with closing(sqlite3.connect(tmp_path / "state.db")) as seed:
        assert seed.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    opened, real_connect = [], sqlite3.connect

    def tracking_connect(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        if str(database) != ":memory:":
            opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)
    with ad._DB_LOCK, ad._ledger() as store:
        store.ready()
        (conn,) = opened
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert conn.execute("PRAGMA checkpoint_fullfsync").fetchone()[0] == 1


def test_async_executor_workers_are_daemon_threads():
    gate = threading.Event()

    def runner():
        gate.wait(timeout=60)
        return {"status": "completed", "summary": "done"}

    res = ad.dispatch_async_delegation(
        goal="daemon check", context=None, toolsets=None, role="leaf", model="m",
        session_key="", runner=runner, max_async_children=1,
    )
    assert res["status"] == "dispatched"

    deadline = time.monotonic() + 2
    worker = None
    while time.monotonic() < deadline:
        worker = next(
            (t for t in threading.enumerate() if t.name.startswith("async-delegate")),
            None,
        )
        if worker is not None:
            break
        time.sleep(0.02)
    assert worker is not None
    assert worker.daemon is True
    gate.set()
    assert _drain_one() is not None


def test_completion_event_lands_on_shared_queue_with_session_key():
    def runner():
        return {"status": "completed", "summary": "the result",
                "api_calls": 3, "duration_seconds": 2.0, "model": "test-model"}

    res = ad.dispatch_async_delegation(
        goal="compute X", context="some context", toolsets=["web", "file"],
        role="leaf", model="test-model", session_key="agent:main:cli:dm:local",
        parent_session_id="20260703_parent_sid",
        runner=runner, max_async_children=3,
    )
    assert res["status"] == "dispatched"

    evt = _drain_one()
    assert evt is not None
    assert evt["type"] == "async_delegation"
    assert evt["summary"] == "the result"
    assert evt["session_key"] == "agent:main:cli:dm:local"
    assert evt["parent_session_id"] == "20260703_parent_sid"
    assert evt["delegation_id"] == res["delegation_id"]


def test_rich_reinjection_block_is_self_contained():
    def runner():
        return {"status": "completed", "summary": "The answer is 42.",
                "api_calls": 7, "duration_seconds": 3.5, "model": "test-model"}

    ad.dispatch_async_delegation(
        goal="Compute the meaning of life",
        context="User is a philosopher. Respond tersely.",
        toolsets=["web"], role="leaf", model="test-model",
        session_key="", runner=runner, max_async_children=3,
    )
    evt = _drain_one()
    assert evt is not None
    text = format_process_notification(evt)
    assert text is not None
    for needle in [
        "Compute the meaning of life",
        "User is a philosopher",
        "The answer is 42.",
    ]:
        assert needle in text, f"missing {needle!r}"


def test_dispatch_queues_at_capacity_and_admits_after_slot_release():
    ev = threading.Event()
    started = threading.Event()

    def blocker():
        ev.wait(timeout=60)
        return {"status": "completed", "summary": "x"}

    first = ad.dispatch_async_delegation(
        goal="task0", context=None, toolsets=None, role="leaf", model="m", session_key="owned",
        runner=blocker, max_async_children=1,
    )
    queued = ad.dispatch_async_delegation(
        goal="task1", context=None, toolsets=None, role="leaf", model="m", session_key="owned",
        runner=lambda: (started.set(), {"status": "completed", "summary": "queued result"})[1],
        max_async_children=1, max_queued_delegations=1,
    )
    assert first["status"] == "dispatched"
    assert queued["status"] == "queued"
    assert any(r["delegation_id"] == queued["delegation_id"] and r["status"] == "queued"
               for r in ad.list_async_delegations())
    assert not started.wait(0.1)

    ev.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert started.wait(5)
    assert _drain_for(queued["delegation_id"]) is not None


def test_worker_finishes_before_submit_returns_keeps_slot_reserved(monkeypatch):
    """A completed worker cannot free capacity until its Future callback runs."""
    from concurrent.futures import Future

    class DeferredCallbackFuture(Future):
        def __init__(self):
            super().__init__()
            self._deferred = []

        def add_done_callback(self, fn):
            if self.done():
                self._deferred.append(fn)
            else:
                super().add_done_callback(fn)

        def fire_callbacks(self):
            callbacks, self._deferred = self._deferred, []
            for fn in callbacks:
                fn(self)

    class FinishBeforeReturnExecutor:
        def __init__(self):
            self.futures = []

        def submit(self, fn, arg):
            future = DeferredCallbackFuture()
            thread = threading.Thread(target=lambda: (fn(arg), future.set_result(None)), daemon=True)
            thread.start()
            thread.join(timeout=5)
            assert not thread.is_alive()
            self.futures.append(future)
            return future

    executor = FinishBeforeReturnExecutor()
    monkeypatch.setattr(ad, "_get_executor", lambda _: executor)
    first = ad.dispatch_async_delegation(
        goal="fast", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: {"status": "completed", "summary": "fast"}, max_async_children=1,
    )
    started = threading.Event()
    second = ad.dispatch_async_delegation(
        goal="queued", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (started.set(), {"status": "completed"})[1],
        max_async_children=1, max_queued_delegations=1,
    )
    assert first["status"] in {"dispatched", "completed"}
    assert second["status"] == "queued"
    assert not started.is_set()
    with ad._records_lock:
        assert ad._records[first["delegation_id"]]["_slot_reserved"] is True
    executor.futures[0].fire_callbacks()
    assert started.wait(5)
    assert _drain_for(first["delegation_id"]) is not None
    assert _drain_for(second["delegation_id"]) is not None


def test_cancel_during_persist_never_submits_and_preserves_terminal_payload(monkeypatch):
    persist_entered = threading.Event()
    allow_persist = threading.Event()
    started = threading.Event()
    dispatch_result = {}
    original_persist = ad._persist_dispatch

    def delayed_persist(record):
        persist_entered.set()
        assert allow_persist.wait(5)
        original_persist(record)

    monkeypatch.setattr(ad, "_persist_dispatch", delayed_persist)
    thread = threading.Thread(target=lambda: dispatch_result.update(ad.dispatch_async_delegation(
        goal="cancel while inserting", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (started.set(), {"status": "completed"})[1],
        max_async_children=1, max_queued_delegations=1,
    )), daemon=True)
    thread.start()
    assert persist_entered.wait(5)
    delegation_id = next(iter(ad._records))
    stopper = threading.Thread(target=lambda: ad.interrupt_delegation(delegation_id, reason="cancel during persist"), daemon=True)
    stopper.start()
    with ad._records_lock:
        assert ad._records[delegation_id].get("_cancel_requested") is True
    allow_persist.set()
    thread.join(timeout=5)
    stopper.join(timeout=5)
    assert not thread.is_alive()
    assert not stopper.is_alive()
    assert not started.is_set()
    assert dispatch_result["status"] == "cancelled"
    with ad._DB_LOCK, ad._transaction() as conn:
        row = conn.execute(
            "SELECT state, event_json, result_json FROM async_delegations WHERE delegation_id=?",
            (delegation_id,),
        ).fetchone()
    assert row[0] == "cancelled"
    assert row[1] is not None and row[2] is not None


def test_randomized_capacity_stress_never_exceeds_slot_cap():
    import random

    n = 40
    cap = 3
    release = threading.Event()
    started_count = 0
    current = 0
    max_current = 0
    state_lock = threading.Lock()
    barrier = threading.Barrier(n)
    handles = []
    handles_lock = threading.Lock()
    rng = random.Random(309)
    cancel_indexes = {i for i in range(n) if rng.random() < 0.45}

    def runner():
        nonlocal started_count, current, max_current
        with state_lock:
            started_count += 1
            current += 1
            max_current = max(max_current, current)
        release.wait(10)
        with state_lock:
            current -= 1
        return {"status": "completed"}

    def submit(i):
        barrier.wait(timeout=10)
        handle = ad.dispatch_async_delegation(
            goal=f"stress-{i}", context=None, toolsets=None, role="leaf", model="m", session_key="",
            runner=runner, max_async_children=cap, max_queued_delegations=n,
        )
        with handles_lock:
            handles.append((i, handle))

    threads = [threading.Thread(target=submit, args=(i,), daemon=True) for i in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert all(not thread.is_alive() for thread in threads)
    for index, handle in handles:
        if index in cancel_indexes and handle["status"] == "queued":
            ad.interrupt_delegation(handle["delegation_id"], reason="stress cancel")
    release.set()
    deadline = time.monotonic() + 10
    while ad.active_count() and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    assert max_current <= cap
    assert started_count <= n


def test_force_finalized_runner_holds_slot_until_future_stops():
    entered = threading.Event()
    release = threading.Event()
    queued_started = threading.Event()

    def stalled_runner():
        entered.set()
        release.wait(30)
        return {"status": "completed", "summary": "late result"}

    first = ad.dispatch_async_delegation(
        goal="stalled", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=stalled_runner, max_async_children=1,
    )
    assert first["status"] == "dispatched"
    assert entered.wait(5)
    queued = ad.dispatch_async_delegation(
        goal="queued", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (queued_started.set(), {"status": "completed"})[1],
        max_async_children=1, max_queued_delegations=1,
    )
    assert queued["status"] == "queued"

    # The terminal stall event is reported immediately, but the old executor
    # future still owns the capacity slot until its runner returns.
    ad._finalize(first["delegation_id"], {"error": "forced stall"}, "stalled")
    # The queued record remains live accounting, but the force-finalized
    # runner itself must already be terminal and must not admit the queued work.
    assert next(item for item in ad.list_async_delegations()
                if item["delegation_id"] == first["delegation_id"])["status"] == "stalled"
    assert not queued_started.wait(0.2)

    release.set()
    assert queued_started.wait(5)
    assert _drain_for(queued["delegation_id"]) is not None


def test_queued_admission_waits_for_durable_insert_before_queue_publish(monkeypatch):
    release = threading.Event()
    queued_started = threading.Event()
    persist_entered = threading.Event()
    allow_persist = threading.Event()
    result = {}

    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    assert first["status"] == "dispatched"

    original_persist = ad._persist_dispatch

    def delayed_persist(record):
        if record["status"] == "queued":
            persist_entered.set()
            assert allow_persist.wait(5)
        original_persist(record)

    monkeypatch.setattr(ad, "_persist_dispatch", delayed_persist)
    thread = threading.Thread(
        target=lambda: result.update(ad.dispatch_async_delegation(
            goal="queued", context=None, toolsets=None, role="leaf", model="m", session_key="",
            runner=lambda: (queued_started.set(), {"status": "completed"})[1],
            max_async_children=1, max_queued_delegations=1,
        )),
        daemon=True,
    )
    thread.start()
    assert persist_entered.wait(5)
    with ad._records_lock:
        queued_ids = [rid for rid, record in ad._records.items() if record.get("status") == "queued"]
        assert queued_ids
        assert not any(rid in ad._PENDING_QUEUE for rid in queued_ids)

    # Even after the active runner releases, admission cannot race a queued
    # record whose durable INSERT has not completed and whose queue publication
    # has not happened.
    release.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert not queued_started.wait(0.2)

    allow_persist.set()
    thread.join(5)
    assert not thread.is_alive()
    assert result["status"] == "queued"
    assert queued_started.wait(5)
    assert _drain_for(result["delegation_id"]) is not None


def test_queued_delegation_is_visible_to_action_list_and_routes_to_owner():
    from agent.subagents.registry import _list_payload

    release = threading.Event()
    parent = type("Parent", (), {"session_id": "list-owner"})()
    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m",
        session_key="owner", parent_session_id="other-owner",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    queued = ad.dispatch_async_delegation(
        goal="visible queued goal", context=None, toolsets=None, role="leaf", model="m",
        session_key="owner", parent_session_id="list-owner",
        runner=lambda: {"status": "completed"}, max_async_children=1, max_queued_delegations=1,
    )
    try:
        assert first["status"] == "dispatched"
        assert queued["status"] == "queued"
        payload = _list_payload(parent)
        entry = next(item for item in payload["subagents"] if item["delegation_id"] == queued["delegation_id"])
        assert entry["status"] == "queued"
        assert entry["goal"] == "visible queued goal"
        assert entry["queue_reason"] == "async pool capacity"
    finally:
        assert ad.interrupt_delegation(queued["delegation_id"], reason="test cleanup")
        release.set()
        assert _drain_for(first["delegation_id"]) is not None


def test_queued_delegation_controls_follow_compression_lineage(tmp_path):
    """A rotated parent must still list and cancel queued work before admission."""
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session
    from agent.subagents.registry import _handle_control_action, _list_payload

    release = threading.Event()
    started = threading.Event()
    (tmp_path / "lineage").mkdir()
    db = open_persistence(profile_scope(home=tmp_path / "lineage"))
    seed_session(db, "parent-old", "tui", model="test")
    seed_messages(db, "parent-old", {"role": "user", "content": "before compression"})
    db.sessions.end("parent-old", "compression")
    seed_session(db, "parent-new", "tui", model="test", parent_session_id="parent-old")
    seed_messages(db, "parent-new", {"role": "user", "content": "after compression"})
    parent = SimpleNamespace(session_id="parent-new", _session_db=db, persistence=db)
    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m",
        session_key="owner", parent_session_id="parent-old",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    queued = ad.dispatch_async_delegation(
        goal="cancel after rotation", context=None, toolsets=None, role="leaf", model="m",
        session_key="owner", parent_session_id="parent-old",
        runner=lambda: (started.set(), {"status": "completed"})[1],
        max_async_children=1, max_queued_delegations=1,
    )
    try:
        assert first["status"] == "dispatched"
        assert queued["status"] == "queued"
        assert db.lineage.resolve_resume_target("parent-old") == "parent-new"
        payload = _list_payload(parent)
        assert any(item["delegation_id"] == queued["delegation_id"] for item in payload["subagents"])
        stopped = json.loads(_handle_control_action("stop", queued["delegation_id"], None, parent))
        assert stopped["status"] == "interrupt_requested"
        assert not started.wait(0.2)
        completion = _drain_for(queued["delegation_id"])
        assert completion is not None
        assert completion["status"] == "interrupted"
    finally:
        release.set()
        assert _drain_for(first["delegation_id"]) is not None
        db.close()


def test_session_fence_rejects_new_dispatches_until_session_reopens():
    token = ("default", "closing-session")
    ad.refuse_for_session(token, session_key="closing-route", parent_session_ids=("closing-parent",))
    rejected = ad.dispatch_async_delegation(
        goal="must not start", context=None, toolsets=None, role="leaf", model="m",
        session_key="closing-route", parent_session_id="closing-parent",
        runner=lambda: {"status": "completed"},
    )
    assert rejected["status"] == "rejected"
    assert "This session was closed" in rejected["error"]
    assert rejected["no_inline_fallback"] is True

    ad.allow_for_session(token)
    accepted = ad.dispatch_async_delegation(
        goal="can start after attach", context=None, toolsets=None, role="leaf", model="m",
        session_key="closing-route", parent_session_id="closing-parent",
        runner=lambda: {"status": "completed"},
    )
    assert accepted["status"] == "dispatched"
    assert _drain_for(accepted["delegation_id"]) is not None


def test_pending_queue_overflow_rejects_without_starting():
    ev = threading.Event()
    started = threading.Event()
    blocker = lambda: (ev.wait(60), {"status": "completed"})[1]
    first = ad.dispatch_async_delegation(
        goal="task0", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=blocker, max_async_children=1, max_queued_delegations=1,
    )
    second = ad.dispatch_async_delegation(
        goal="task1", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=blocker, max_async_children=1, max_queued_delegations=1,
    )
    overflow = ad.dispatch_async_delegation(
        goal="task2", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (started.set(), {})[1], max_async_children=1, max_queued_delegations=1,
    )
    assert first["status"] == "dispatched"
    assert second["status"] == "queued"
    assert overflow["status"] == "rejected"
    assert overflow["at_capacity"] is True
    assert overflow["queue_full"] is True
    assert not started.wait(0.1)
    ev.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert _drain_for(second["delegation_id"]) is not None


def test_queued_siblings_share_one_bounded_slot_and_admit_together():
    """Independent completion units from one call share one pending-slot reservation."""
    release = threading.Event()
    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (release.wait(30), {"status": "completed"})[1],
        max_async_children=1, max_queued_delegations=1,
    )
    started = [threading.Event(), threading.Event()]
    slot_key = "one-call-slot"
    units = [
        ad.dispatch_async_delegation_batch(
            goals=[f"unit-{i}"], context=None, toolsets=None, role="leaf", model="m", session_key="",
            slot_key=slot_key,
            runner=lambda i=i: (started[i].set(), {"results": [{"task_index": 0, "status": "completed"}]})[1],
            max_async_children=1, max_queued_delegations=1,
        )
        for i in range(2)
    ]
    assert first["status"] == "dispatched"
    assert [unit["status"] for unit in units] == ["queued", "queued"]
    with ad._records_lock:
        assert ad._queued_count_locked() == 1
    release.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert all(event.wait(5) for event in started)
    assert all(_drain_for(unit["delegation_id"]) is not None for unit in units)


def test_queued_sibling_admission_rolls_back_as_one_transaction(monkeypatch):
    release = threading.Event()
    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    assert first["status"] == "dispatched"

    started = [0, 0, 0]
    handles = []
    slot_key = "three-sibling-call"
    for index in range(3):
        handles.append(ad.dispatch_async_delegation_batch(
            goals=[f"sibling {index}"], context=None, toolsets=None, role="leaf", model="m", session_key="",
            runner=lambda index=index: (
                started.__setitem__(index, started[index] + 1),
                {"results": [{"task_index": 0, "status": "completed", "summary": f"sibling {index}"}]},
            )[1], max_async_children=1, max_queued_delegations=1, slot_key=slot_key,
        ))
    assert [handle["status"] for handle in handles] == ["queued", "queued", "queued"]

    attempted = threading.Event()
    failed = {"once": False}
    original_group_transition = ad._persist_transition_group

    def fail_second_sibling(ids, expected, new):
        if expected == "queued" and not failed["once"]:
            assert len(ids) == 3
            failed["once"] = True
            attempted.set()
            raise RuntimeError("injected conditional failure on sibling 2 of 3")
        return original_group_transition(ids, expected, new)

    monkeypatch.setattr(ad, "_persist_transition_group", fail_second_sibling)
    release.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert attempted.wait(5)
    with ad._records_lock:
        assert all(ad._records[h["delegation_id"]]["status"] == "queued" for h in handles)
        assert all(not ad._records[h["delegation_id"]].get("_slot_reserved") for h in handles)
        assert ad._queued_count_locked() == 1

    # A later admission sees the restored FIFO group and runs every sibling
    # exactly once; no admitted-without-Future record can strand capacity.
    ad._admit_pending()
    deadline = time.monotonic() + 5
    while started != [1, 1, 1] and time.monotonic() < deadline:
        time.sleep(0.02)
    assert started == [1, 1, 1]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with ad._records_lock:
            if all(ad._records[h["delegation_id"]]["status"] in ad._TERMINAL_STATES for h in handles):
                break
        time.sleep(0.02)
    with ad._records_lock:
        assert all(ad._records[h["delegation_id"]]["status"] in ad._TERMINAL_STATES for h in handles)


def test_submission_failure_rolls_back_entire_sibling_group_and_retries(monkeypatch):
    """A first-submit failure restores every sibling, then FIFO admission runs each once."""
    release = threading.Event()
    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    counts = [0, 0]
    slot_key = "submit-failure-group"
    handles = [
        ad.dispatch_async_delegation_batch(
            goals=[f"sibling-{i}"], context=None, toolsets=None, role="leaf", model="m", session_key="",
            slot_key=slot_key,
            runner=lambda i=i: (counts.__setitem__(i, counts[i] + 1),
                                {"results": [{"task_index": 0, "status": "completed"}]})[1],
            max_async_children=1, max_queued_delegations=1,
        )
        for i in range(2)
    ]
    assert first["status"] == "dispatched"
    assert [handle["status"] for handle in handles] == ["queued", "queued"]

    original_submit = ad._submit_record
    failed = threading.Event()
    injected = {"done": False}

    def fail_first(record, max_async_children):
        if not injected["done"]:
            injected["done"] = True
            failed.set()
            raise RuntimeError("injected first submit failure")
        return original_submit(record, max_async_children)

    monkeypatch.setattr(ad, "_submit_record", fail_first)
    release.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert failed.wait(5)
    with ad._records_lock:
        assert all(ad._records[h["delegation_id"]]["status"] == "queued" for h in handles)
        assert all(ad._records[h["delegation_id"]].get("_future") is None for h in handles)
        assert all(not ad._records[h["delegation_id"]].get("_slot_reserved") for h in handles)
        assert slot_key not in ad._active_slots_locked()

    monkeypatch.setattr(ad, "_submit_record", original_submit)
    ad._admit_pending()
    for handle in handles:
        assert _drain_for(handle["delegation_id"]) is not None
    assert counts == [1, 1]


def test_second_submission_failure_leaves_first_running_and_settles_second(monkeypatch):
    """A later submit failure cannot roll back a sibling that already has a Future."""
    release = threading.Event()
    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    counts = [0, 0]
    started = threading.Event()
    first_release = threading.Event()
    slot_key = "second-submit-failure"

    def runner_for(index):
        if index == 0:
            def first_runner():
                started.set()
                first_release.wait(30)
                counts[index] += 1
                return {"results": [{"task_index": 0, "status": "completed"}]}
            return first_runner

        def later_runner():
            counts[index] += 1
            return {"results": [{"task_index": 0, "status": "completed"}]}
        return later_runner

    handles = [
        ad.dispatch_async_delegation_batch(
            goals=[f"sibling-{i}"], context=None, toolsets=None, role="leaf", model="m", session_key="",
            slot_key=slot_key, runner=runner_for(i),
            max_async_children=1, max_queued_delegations=1,
        )
        for i in range(2)
    ]
    assert first["status"] == "dispatched"
    assert [handle["status"] for handle in handles] == ["queued", "queued"]

    original_submit = ad._submit_record
    failed = threading.Event()
    injected = {"done": False}

    def fail_second(record, max_async_children):
        if record["goal"] == "sibling-1" and not injected["done"]:
            injected["done"] = True
            failed.set()
            raise RuntimeError("injected second submit failure")
        return original_submit(record, max_async_children)

    monkeypatch.setattr(ad, "_submit_record", fail_second)
    release.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert failed.wait(5)
    assert started.wait(5)
    with ad._records_lock:
        assert ad._records[handles[0]["delegation_id"]]["status"] == "running"
        assert ad._records[handles[0]["delegation_id"]].get("_future") is not None
        assert ad._records[handles[1]["delegation_id"]]["status"] == "queued"
        assert ad._records[handles[1]["delegation_id"]].get("_future") is None

    monkeypatch.setattr(ad, "_submit_record", original_submit)
    first_release.set()
    assert _drain_for(handles[0]["delegation_id"]) is not None
    ad._admit_pending()
    assert _drain_for(handles[1]["delegation_id"]) is not None
    assert counts == [1, 1]


def test_running_and_admitted_records_always_hold_a_future_under_injected_failures(monkeypatch):
    """Fast property-style coverage of the Future/lifecycle invariant."""
    original_submit = ad._submit_record
    for index in range(200):
        injected = index % 3 == 0
        failed = {"done": False}

        def submit_with_failure(record, max_async_children, *, injected=injected, failed=failed):
            if injected and not failed["done"]:
                failed["done"] = True
                raise RuntimeError("property submit failure")
            return original_submit(record, max_async_children)

        monkeypatch.setattr(ad, "_submit_record", submit_with_failure)
        handle = ad.dispatch_async_delegation(
            goal=f"property-{index}", context=None, toolsets=None, role="leaf", model="m", session_key="",
            runner=lambda: {"status": "completed"}, max_async_children=1, max_queued_delegations=1,
        )
        with ad._records_lock:
            assert all(
                not (record.get("status") in {"admitted", "running"} and record.get("_future") is None)
                for record in ad._records.values()
            )
        if handle["status"] == "queued":
            monkeypatch.setattr(ad, "_submit_record", original_submit)
            ad._admit_pending()
        delegation_id = handle.get("delegation_id")
        if delegation_id is None:
            continue
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with ad._records_lock:
                record = ad._records.get(delegation_id)
                if record is not None and record.get("status") in ad._TERMINAL_STATES:
                    break
            time.sleep(0.001)
        with ad._records_lock:
            assert all(
                not (record.get("status") in {"admitted", "running"} and record.get("_future") is None)
                for record in ad._records.values()
            )

    monkeypatch.setattr(ad, "_submit_record", original_submit)


def test_queued_worker_preserves_parent_prompt_callbacks(monkeypatch):
    """A queued worker inherits the dispatching thread's approval callback."""
    import tools.context as thread_context

    class CallbackSlot:
        value: object | None = None

    slot = CallbackSlot()
    callback = object()
    monkeypatch.setattr(thread_context, "prompt_callback_accessors", lambda: ((lambda: slot.value, lambda value: setattr(slot, "value", value)),))
    slot.value = callback
    release = threading.Event()
    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    observed = []
    queued = ad.dispatch_async_delegation(
        goal="callback", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (observed.append(slot.value), {"status": "completed"})[1],
        max_async_children=1, max_queued_delegations=1,
    )
    assert queued["status"] == "queued"
    release.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert _drain_for(queued["delegation_id"]) is not None
    assert observed == [callback]


def test_durable_prune_never_evicts_queued_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    now = time.time()
    with ad._DB_LOCK, ad._transaction() as conn:
        for i in range(ad._MAX_RETAINED_COMPLETED + 1):
            conn.execute(
                "INSERT INTO async_delegations (delegation_id, origin_session, state, dispatched_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (f"done-{i}", "test", "completed", now, now),
            )
        conn.execute(
            "INSERT INTO async_delegations (delegation_id, origin_session, state, dispatched_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("queued-row", "test", "queued", now, now),
        )
    ad._prune_durable_records()
    with ad._DB_LOCK, ad._transaction() as conn:
        assert conn.execute(
            "SELECT state FROM async_delegations WHERE delegation_id='queued-row'"
        ).fetchone() == ("queued",)


def test_queued_cancel_claims_before_admission_can_race(monkeypatch):
    """Queued cancellation removes the row before callbacks or slot release can admit it."""
    release = threading.Event()
    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    started = threading.Event()
    queued = ad.dispatch_async_delegation(
        goal="cancel", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (started.set(), {"status": "completed"})[1],
        max_async_children=1, max_queued_delegations=1,
    )
    callback_entered = threading.Event()
    allow_callback = threading.Event()
    original = ad._call_interrupt

    def pause_callback(*args, **kwargs):
        callback_entered.set()
        assert allow_callback.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(ad, "_call_interrupt", pause_callback)
    stopper = threading.Thread(target=lambda: ad.interrupt_delegation(queued["delegation_id"], reason="race"))
    stopper.start()
    assert callback_entered.wait(5)
    release.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert not started.is_set()
    allow_callback.set()
    stopper.join(timeout=5)
    assert not stopper.is_alive()
    completion = _drain_for(queued["delegation_id"])
    assert completion is not None
    assert completion["status"] == "interrupted"


def test_queued_delegation_can_be_cancelled_before_runner_starts():
    ev = threading.Event()
    started = threading.Event()
    interrupted = []
    first = ad.dispatch_async_delegation(
        goal="task0", context=None, toolsets=None, role="leaf", model="m", session_key="owned",
        runner=lambda: (ev.wait(60), {"status": "completed"})[1], max_async_children=1,
    )
    queued = ad.dispatch_async_delegation(
        goal="task1", context=None, toolsets=None, role="leaf", model="m", session_key="owned",
        runner=lambda: (started.set(), {})[1], interrupt_fn=lambda reason=None: interrupted.append(reason),
        cancel_fn=lambda reason: interrupted.append(f"cleanup:{reason}"),
        max_async_children=1, max_queued_delegations=1,
    )
    assert queued["status"] == "queued"
    assert ad.interrupt_delegation(queued["delegation_id"], reason="stop")
    event = _drain_for(queued["delegation_id"])
    assert event is not None
    assert event["status"] == "interrupted"
    assert not started.is_set()
    assert interrupted == ["stop", "cleanup:queued delegation cancelled"]
    ev.set()
    assert _drain_for(first["delegation_id"]) is not None


def test_queued_admission_does_not_submit_when_ledger_write_raises(monkeypatch):
    from contextlib import contextmanager

    release = threading.Event()
    started = threading.Event()
    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m", session_key="owned",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    queued = ad.dispatch_async_delegation(
        goal="queued", context=None, toolsets=None, role="leaf", model="m", session_key="owned",
        runner=lambda: (started.set(), {"status": "completed"})[1],
        max_async_children=1, max_queued_delegations=1,
    )
    assert queued["status"] == "queued"
    original_transaction = ad._transaction

    class RaisingConnection:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=()):
            if "SET state='running'" in sql:
                raise RuntimeError("admission write failed")
            return self._conn.execute(sql, params)

    @contextmanager
    def transaction():
        with original_transaction() as conn:
            yield RaisingConnection(conn)

    monkeypatch.setattr(ad, "_transaction", transaction)
    release.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert not started.is_set()
    wait_for_queued(ad, queued["delegation_id"])
    with ad._DB_LOCK, ad._transaction() as conn:
        assert conn.execute(
            "SELECT state FROM async_delegations WHERE delegation_id=?", (queued["delegation_id"],)
        ).fetchone() == ("queued",)


def test_queued_admission_does_not_submit_when_ledger_write_changes_zero_rows(monkeypatch):
    from contextlib import contextmanager

    release = threading.Event()
    started = threading.Event()
    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m", session_key="owned",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    queued = ad.dispatch_async_delegation(
        goal="queued", context=None, toolsets=None, role="leaf", model="m", session_key="owned",
        runner=lambda: (started.set(), {"status": "completed"})[1],
        max_async_children=1, max_queued_delegations=1,
    )
    assert queued["status"] == "queued"
    original_transaction = ad._transaction

    class ZeroRowsCursor:
        rowcount = 0

    class ZeroRowsConnection:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=()):
            if "SET state='running'" in sql:
                return ZeroRowsCursor()
            return self._conn.execute(sql, params)

    @contextmanager
    def transaction():
        with original_transaction() as conn:
            yield ZeroRowsConnection(conn)

    monkeypatch.setattr(ad, "_transaction", transaction)
    release.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert not started.is_set()
    wait_for_queued(ad, queued["delegation_id"])
    with ad._DB_LOCK, ad._transaction() as conn:
        assert conn.execute(
            "SELECT state FROM async_delegations WHERE delegation_id=?", (queued["delegation_id"],)
        ).fetchone() == ("queued",)


def test_interrupt_all_signals_running_children():
    ev = threading.Event()
    interrupted = {"count": 0}
    # No short internal timeout: the blocker holds until interrupt_fn fires.
    # The old ev.wait(timeout=5) made this test a change-detector for CI
    # worker load — on a CPU-starved runner the 5s expired before
    # interrupt_all() ran, the record finalized, and interrupt_all() found
    # nothing running (n == 0). The pytest-level timeout is the real
    # runaway guard.

    def blocker():
        ev.wait(timeout=60)
        return {"status": "interrupted", "summary": None,
                "error": "cancelled"}

    def interrupt_fn():
        interrupted["count"] += 1
        ev.set()

    r = ad.dispatch_async_delegation(
        goal="long task", context=None, toolsets=None, role="leaf",
        model="m", session_key="", runner=blocker,
        interrupt_fn=interrupt_fn, max_async_children=3,
    )
    n = ad.interrupt_all(reason="test")
    assert n == 1
    assert interrupted["count"] == 1
    # child still emits a completion event after interrupt. Match on THIS
    # delegation's id — straggler 'completed' events from a previous test's
    # workers can finalize after that test's teardown drain and leak into
    # this queue (observed on loaded CI workers).
    evt = _drain_for(r["delegation_id"])
    assert evt is not None
    assert evt["status"] == "interrupted"


def _fast_stale_monitor(monkeypatch, *, idle=0.15, in_tool=0.3, grace=0.15):
    """Shrink the stale-monitor cadence so tests run in milliseconds."""
    monkeypatch.setattr(ad, "_STALE_CHECK_INTERVAL", 0.03)
    monkeypatch.setattr(ad, "_STALE_IDLE_SECONDS", idle)
    monkeypatch.setattr(ad, "_STALE_IN_TOOL_SECONDS", in_tool)
    monkeypatch.setattr(ad, "_STALL_GRACE_SECONDS", grace)


def test_stalled_runner_is_interrupted_then_finalized(monkeypatch):
    _fast_stale_monitor(monkeypatch)
    gate = threading.Event()
    interrupted = {"count": 0}

    def stuck_runner():
        gate.wait(timeout=10)
        return {"status": "completed", "summary": "too late"}

    def interrupt_fn():
        interrupted["count"] += 1

    res = ad.dispatch_async_delegation(
        goal="stuck child", context=None, toolsets=None, role="leaf",
        model="m", session_key="", runner=stuck_runner,
        interrupt_fn=interrupt_fn, max_async_children=1,
        # Frozen progress token: the child never advances an API call.
        progress_fn=lambda: ((0, None), False),
    )
    assert res["status"] == "dispatched"

    evt = _drain_for(res["delegation_id"], timeout=5.0)
    try:
        assert evt is not None
        assert evt["type"] == "async_delegation"
        assert evt["status"] == "stalled"
        assert evt["delegation_id"] == res["delegation_id"]
        assert evt["api_calls"] == 0
        assert "stopped responding" in evt["error"]  # status carries "stalled"; the text is for the user
        # Interrupt was requested BEFORE force-finalization (grace window).
        assert interrupted["count"] >= 1
        assert ad.active_count() == 0
    finally:
        gate.set()

    # If the ignored runner eventually returns, it must not enqueue a second
    # completion for a delegation the monitor already finalized.
    assert _drain_one(timeout=0.5) is None


def test_progressing_runner_is_never_stalled(monkeypatch):
    """A child that keeps advancing is left alone no matter how long it runs."""
    _fast_stale_monitor(monkeypatch)
    gate = threading.Event()
    ticks = {"n": 0}

    def slow_but_alive_runner():
        gate.wait(timeout=10)
        return {"status": "completed", "summary": "done", "api_calls": 7}

    def progress_fn():
        # Token advances on every sample — simulates a child making steady
        # API-call progress.
        ticks["n"] += 1
        return (ticks["n"], None), False

    res = ad.dispatch_async_delegation(
        goal="slow child", context=None, toolsets=None, role="leaf",
        model="m", session_key="", runner=slow_but_alive_runner,
        max_async_children=1, progress_fn=progress_fn,
    )
    assert res["status"] == "dispatched"

    # Run well past the (shrunk) idle threshold — several monitor sweeps.
    time.sleep(0.6)
    assert ad.active_count() == 1
    assert _completion_queue_empty()

    gate.set()
    evt = _drain_for(res["delegation_id"], timeout=5.0)
    assert evt is not None
    assert evt["status"] == "completed"
    assert evt["summary"] == "done"


def test_stalling_runner_that_honors_interrupt_keeps_its_result(monkeypatch):
    """Interrupt-responsive children finalize through the NORMAL path.

    The monitor's interrupt gives a wedged-looking child a grace window; if
    the runner returns during it, the real result (partial work, api_calls)
    is delivered instead of a synthetic stalled event.
    """
    _fast_stale_monitor(monkeypatch, grace=5.0)
    interrupted = threading.Event()
    interrupt_reason = {}

    def interrupt_fn(reason=None):
        interrupt_reason["value"] = reason
        interrupted.set()

    def runner():
        # "Wedged" until interrupted, then unwinds and reports partial work.
        interrupted.wait(timeout=10)
        return {
            "status": "interrupted",
            "summary": "partial work saved",
            "api_calls": 3,
        }

    res = ad.dispatch_async_delegation(
        goal="responsive child", context=None, toolsets=None, role="leaf",
        model="m", session_key="", runner=runner,
        interrupt_fn=interrupt_fn, max_async_children=1,
        progress_fn=lambda: ((3, None), False),
    )
    assert res["status"] == "dispatched"

    evt = _drain_for(res["delegation_id"], timeout=5.0)
    assert evt is not None
    assert evt["status"] == "interrupted"
    assert evt["summary"] == "partial work saved"
    assert evt["api_calls"] == 3
    reason = interrupt_reason["value"]
    assert reason.startswith("stalled: no progress for ")
    assert reason.endswith("s")
    assert reason[len("stalled: no progress for "):-1].isdigit()
    assert ad.active_count() == 0


def test_streaming_child_counts_as_alive(monkeypatch):
    """A child mid-stream (api_call_count frozen, last_activity_ts ticking)
    must never be stalled — streamed chunks tick _touch_activity, and the
    progress token includes that timestamp (same liveness signal as the
    compaction inactivity budget, PR #71508)."""
    _fast_stale_monitor(monkeypatch)
    gate = threading.Event()
    now = {"ts": 1000.0}

    def progress_fn():
        # api_call_count and current_tool frozen (long streaming response in
        # flight), but the activity timestamp advances with every chunk.
        now["ts"] += 1.0
        return ((1, None, now["ts"]),), False

    res = ad.dispatch_async_delegation(
        goal="streaming child", context=None, toolsets=None, role="leaf",
        model="m", session_key="", max_async_children=1,
        runner=lambda: (gate.wait(timeout=10), {"status": "completed", "summary": "streamed"})[1],
        progress_fn=progress_fn,
    )
    assert res["status"] == "dispatched"

    time.sleep(0.6)  # several sweeps past the shrunk idle threshold
    assert ad.active_count() == 1
    assert _completion_queue_empty()

    gate.set()
    evt = _drain_for(res["delegation_id"], timeout=5.0)
    assert evt is not None
    assert evt["status"] == "completed"


def test_stalled_event_carries_structured_stall_metadata(monkeypatch):
    """The terminal stalled event must expose machine-readable stall context
    (#51690) — quiet duration, tripped threshold, phase, grace — mirroring
    the sync path's timeout_seconds/timed_out_after_seconds/timeout_phase."""
    _fast_stale_monitor(monkeypatch)
    gate = threading.Event()

    res = ad.dispatch_async_delegation(
        goal="stall metadata", context=None, toolsets=None, role="leaf",
        model="m", session_key="", max_async_children=1,
        runner=lambda: (gate.wait(timeout=10), {})[1],
        progress_fn=lambda: ((0, "terminal"), True),
    )
    assert res["status"] == "dispatched"

    evt = _drain_for(res["delegation_id"], timeout=5.0)
    try:
        assert evt is not None
        assert evt["status"] == "stalled"
        assert evt["stalled_after_quiet_seconds"] >= 0.3  # in-tool threshold
        assert evt["stall_threshold_seconds"] == ad._STALE_IN_TOOL_SECONDS
        assert evt["stall_phase"] == "in_tool"
        assert evt["stall_grace_seconds"] == ad._STALL_GRACE_SECONDS
    finally:
        gate.set()


def test_list_async_delegations_exposes_live_activity(monkeypatch):
    """list_async_delegations must expose per-child live activity sampled
    from progress_fn plus seconds_since_progress, for /agents UIs (#51690)."""
    monkeypatch.setattr(ad, "_STALE_CHECK_INTERVAL", 0.03)
    gate = threading.Event()
    base_ts = time.time() - 12.0

    res = ad.dispatch_async_delegation(
        goal="live listing", context=None, toolsets=None, role="leaf",
        model="m", session_key="", max_async_children=1,
        runner=lambda: (gate.wait(timeout=10), {})[1],
        progress_fn=lambda: (((3, "web_search", base_ts),), True),
    )
    try:
        time.sleep(0.1)  # let the monitor stamp _progress_ts at least once
        item = next(
            d for d in ad.list_async_delegations()
            if d["delegation_id"] == res["delegation_id"]
        )
        assert item["status"] == "running"
        assert item["in_tool"] is True
        assert "seconds_since_progress" in item
        (child,) = item["children_activity"]
        assert child["api_calls"] == 3
        assert child["current_tool"] == "web_search"
        assert 10.0 <= child["seconds_since_activity"] <= 20.0
        # Callables and private bookkeeping must never leak.
        assert "progress_fn" not in item
        assert "interrupt_fn" not in item
        assert not any(k.startswith("_") for k in item)
    finally:
        gate.set()


def test_in_tool_stall_uses_higher_threshold(monkeypatch):
    """A frozen child inside a tool gets the in-tool ceiling, not the idle one."""
    _fast_stale_monitor(monkeypatch, idle=0.1, in_tool=10.0, grace=0.1)
    gate = threading.Event()

    def runner():
        gate.wait(timeout=10)
        return {"status": "completed", "summary": "long tool finished"}

    res = ad.dispatch_async_delegation(
        goal="long tool child", context=None, toolsets=None, role="leaf",
        model="m", session_key="", runner=runner, max_async_children=1,
        # Frozen token but in_tool=True — a legitimately slow terminal
        # command / web fetch. Must NOT be stalled at the idle threshold.
        progress_fn=lambda: ((1, "terminal"), True),
    )
    assert res["status"] == "dispatched"

    time.sleep(0.5)  # far past idle threshold, well under in-tool threshold
    assert ad.active_count() == 1
    assert _completion_queue_empty()

    gate.set()
    evt = _drain_for(res["delegation_id"], timeout=5.0)
    assert evt is not None
    assert evt["status"] == "completed"


def test_real_process_restart_restores_owned_completion_once(tmp_path):
    """Real-import E2E: the owning runtime, in a fresh interpreter, restores a prior process's
    result exactly once. Importing the tools graph alone restores nothing (client fence)."""
    repo = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    env = {**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": repo}
    producer = r'''
import time
from agent.subagents import background as ad
r = ad.dispatch_async_delegation(
    goal="restart", context=None, toolsets=None, role="leaf", model="m",
    session_key="owner-session", parent_session_id="durable-parent",
    runner=lambda: {"status": "completed", "summary": "after restart"},
)
deadline = time.time() + 5
while ad.active_count() and time.time() < deadline:
    time.sleep(.01)
print(r["delegation_id"])
'''
    first = subprocess.run(
        [sys.executable, "-c", producer], cwd=repo, env=env,
        text=True, capture_output=True, timeout=15, check=True,
    )
    delegation_id = first.stdout.strip().splitlines()[-1]

    # The ledger replays on the first consumer, not at import (#123265).
    consumer = r'''
import json
from terminal_backends.process_registry import process_registry
from agent.subagents.background import restore_undelivered_completions
assert process_registry.completion_queue.empty(), "import must not restore"
restore_undelivered_completions(process_registry.completion_queue)
evt = process_registry.completion_queue.get_nowait()
print(json.dumps(evt, sort_keys=True))
'''
    second = subprocess.run(
        [sys.executable, "-c", consumer], cwd=repo, env=env,
        text=True, capture_output=True, timeout=15, check=True,
    )
    evt = json.loads(second.stdout.strip().splitlines()[-1])
    assert evt["delegation_id"] == delegation_id
    assert evt["session_key"] == "owner-session"
    assert evt["parent_session_id"] == "durable-parent"
    assert evt["summary"] == "after restart"

    acker = f'''
from agent.subagents import background as ad
assert ad.claim_completion_delivery({delegation_id!r}, 'acker')
assert ad.complete_completion_delivery({delegation_id!r}, 'acker')
'''
    subprocess.run(
        [sys.executable, "-c", acker], cwd=repo, env=env,
        text=True, capture_output=True, timeout=15, check=True,
    )
    probe = subprocess.run(
        [sys.executable, "-c", "from terminal_backends.process_registry import process_registry; process_registry.restore_completions(); print(process_registry.completion_queue.qsize())"],
        cwd=repo, env=env, text=True, capture_output=True, timeout=15, check=True,
    )
    assert probe.stdout.strip().splitlines()[-1] == "0"


def test_real_process_restart_reports_queued_work_as_interrupted(tmp_path):
    """Queued work owned by a dead process is surfaced, not silently dropped."""
    repo = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    env = {**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": repo}
    producer = r'''
import json
import threading
from agent.subagents import background as ad
hold = threading.Event()
first = ad.dispatch_async_delegation(
    goal="occupy", context=None, toolsets=None, role="leaf", model="m",
    session_key="owner-session", parent_session_id="queued-parent",
    runner=lambda: (hold.wait(30), {"status": "completed"})[1],
    max_async_children=1, max_queued_delegations=1,
)
queued = ad.dispatch_async_delegation(
    goal="queued work", context=None, toolsets=None, role="leaf", model="m",
    session_key="owner-session", parent_session_id="queued-parent",
    runner=lambda: {"status": "completed", "summary": "must not run after owner exit"},
    max_async_children=1, max_queued_delegations=1,
)
assert first["status"] == "dispatched"
assert queued["status"] == "queued"
print(json.dumps({"delegation_id": queued["delegation_id"]}))
'''
    first = subprocess.run(
        [sys.executable, "-c", producer], cwd=repo, env=env,
        text=True, capture_output=True, timeout=15, check=True,
    )
    queued_id = json.loads(first.stdout.strip().splitlines()[-1])["delegation_id"]

    consumer = r'''
import json
from terminal_backends.process_registry import process_registry
process_registry.restore_completions()
events = []
while not process_registry.completion_queue.empty():
    events.append(process_registry.completion_queue.get_nowait())
print(json.dumps(events, sort_keys=True))
'''
    second = subprocess.run(
        [sys.executable, "-c", consumer], cwd=repo, env=env,
        text=True, capture_output=True, timeout=15, check=True,
    )
    events = json.loads(second.stdout.strip().splitlines()[-1])
    queued_event = next(evt for evt in events if evt.get("delegation_id") == queued_id)
    assert queued_event["status"] == "interrupted"
    assert queued_event["exit_reason"] == "interrupted"
    assert "never started" in queued_event["error"]
    assert queued_event["session_key"] == "owner-session"
    assert queued_event["parent_session_id"] == "queued-parent"


# ---------------------------------------------------------------------------
# Integration: delegate_task(background=True) routing
# ---------------------------------------------------------------------------

def test_delegate_task_background_routes_async_and_does_not_block(monkeypatch):
    """delegate_task(background=True) returns a handle without running the
    child synchronously, and the child completes on the background thread.
    A single task is dispatched as a one-item background batch unit."""
    from unittest.mock import MagicMock
    import agent.subagents.spawn as dt

    parent = MagicMock()
    parent._delegate_depth = 0
    parent.session_id = "sess"
    parent._interrupt_requested = False
    parent._active_children = []
    parent._active_children_lock = None
    fake_child = MagicMock()
    fake_child._delegate_role = "leaf"
    fake_child._subagent_id = "s1"

    gate = threading.Event()

    def slow_child(task_index, goal, child=None, parent_agent=None, **kw):
        gate.wait(timeout=60)  # a sync impl would hang delegate_task here
        return {
            "task_index": 0, "status": "completed", "summary": f"done: {goal}",
            "api_calls": 1, "duration_seconds": 0.1, "model": "m",
            "exit_reason": "completed",
        }

    creds = {
        "model": "m", "provider": None, "base_url": None, "api_key": None,
        "api_mode": None, "command": None, "args": None,
    }
    # monkeypatch (not `with`) so patches outlive delegate_task's return and
    # remain active while the background worker runs.
    monkeypatch.setattr(dt, "_build_child_agent", lambda **kw: fake_child)
    monkeypatch.setattr(dt, "_run_single_child", slow_child)
    monkeypatch.setattr("agent.subagents.routes._resolve_delegation_credentials", lambda *a, **k: creds)
    out = dt.delegate_task(
        goal="the real task", context="ctx",
        background=True, parent_agent=parent,
    )

    import json
    parsed = json.loads(out)
    assert parsed["status"] == "dispatched"
    assert parsed["mode"] == "background"
    assert parsed["delegation_id"].startswith("deleg_")
    # Non-blocking invariant: delegate_task returned while the child is STILL
    # blocked on the closed gate, so no completion event exists yet.
    assert _completion_queue_empty()
    assert ad.active_count() == 1  # one background batch unit, not finished

    gate.set()
    evt = _drain_one()
    assert evt is not None
    assert evt["type"] == "async_delegation"
    # Single task rides the batch path → carries a 1-item results list.
    assert evt.get("is_batch") is True
    assert len(evt["results"]) == 1
    assert evt["results"][0]["summary"] == "done: the real task"
    text = format_process_notification(evt)
    assert text is not None
    assert "the real task" in text


def test_delegate_task_background_uses_live_tui_agent_session_id(monkeypatch):
    """TUI async delegation must route to the live/compressed agent id.

    Regression: delegate_task captured the stale approval/session context key
    after compression rotated parent_agent.session_id. The resulting completion
    was orphaned and could be consumed by an unrelated desktop session poller.
    """
    import json
    from unittest.mock import MagicMock
    import agent.subagents.spawn as dt
    from gateway.session_context import clear_session_vars, set_session_vars
    from approval.context import reset_current_session_key, set_current_session_key

    parent = MagicMock()
    parent._delegate_depth = 0
    parent.session_id = "post-compress-tip"
    parent._interrupt_requested = False
    parent._active_children = []
    parent._active_children_lock = None
    fake_child = MagicMock()
    fake_child._delegate_role = "leaf"

    creds = {
        "model": "m", "provider": None, "base_url": None, "api_key": None,
        "api_mode": None, "command": None, "args": None,
    }
    monkeypatch.setattr(dt, "_build_child_agent", lambda **kw: fake_child)
    monkeypatch.setattr("agent.subagents.routes._resolve_delegation_credentials", lambda *a, **k: creds)
    monkeypatch.setattr(
        dt,
        "_run_single_child",
        lambda *a, **k: {
            "task_index": 0,
            "status": "completed",
            "summary": "done",
            "api_calls": 1,
            "duration_seconds": 0.1,
            "model": "m",
            "exit_reason": "completed",
        },
    )

    approval_token = set_current_session_key("pre-compress-parent")
    session_tokens = set_session_vars(
        source="tui",
        session_key="pre-compress-parent",
        ui_session_id="origin-tab",
    )
    try:
        out = dt.delegate_task(goal="bg task", background=True, parent_agent=parent)
        assert json.loads(out)["status"] == "dispatched"
        evt = _drain_one()
    finally:
        reset_current_session_key(approval_token)
        clear_session_vars(session_tokens)

    assert evt is not None
    assert evt["type"] == "async_delegation"
    assert evt["session_key"] == "post-compress-tip"
    assert evt["origin_ui_session_id"] == "origin-tab"


def test_concurrent_dispatch_respects_capacity():
    """Two threads racing dispatch with cap=1 must yield exactly one accept
    (capacity check and record insert are atomic under the records lock)."""
    gate = threading.Event()

    def blocker():
        gate.wait(timeout=60)
        return {"status": "completed", "summary": "x"}

    results = []
    barrier = threading.Barrier(2)

    def racer():
        barrier.wait(timeout=5)
        results.append(
            ad.dispatch_async_delegation(
                goal="race", context=None, toolsets=None, role="leaf",
                model="m", session_key="", runner=blocker,
                max_async_children=1, max_queued_delegations=0,
            )
        )

    threads = [threading.Thread(target=racer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    statuses = sorted(r["status"] for r in results)
    assert statuses == ["dispatched", "rejected"]
    gate.set()


# ---------------------------------------------------------------------------
# Gateway routing: session_key -> platform/chat_id, rich formatting, injection
# ---------------------------------------------------------------------------

def _make_async_evt(**over):
    evt = {
        "type": "async_delegation",
        "delegation_id": "deleg_x1",
        "session_key": "agent:main:telegram:dm:12345:678",
        "goal": "Investigate flaky test",
        "context": "repo /tmp/p",
        "toolsets": ["terminal"],
        "role": "leaf",
        "model": "m",
        "status": "completed",
        "summary": "Found the bug in test_foo",
        "api_calls": 4,
        "duration_seconds": 12.0,
        "dispatched_at": 1000.0,
        "completed_at": 1012.0,
    }
    evt.update(over)
    return evt


def test_gateway_formatter_renders_async_block():
    from gateway.run import _format_gateway_process_notification

    txt = _format_gateway_process_notification(_make_async_evt())
    assert txt is not None
    assert "ASYNC DELEGATION COMPLETE" in txt
    assert "Found the bug in test_foo" in txt
    assert "Investigate flaky test" in txt


def test_gateway_cli_origin_event_left_unrouted():
    """An empty session_key (CLI origin) is left without routing fields."""
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    evt = _make_async_evt(session_key="")
    runner._enrich_async_delegation_routing(evt)
    assert "platform" not in evt


def test_single_task_truncation_banner_when_max_iterations():
    """A single async subagent that hit its iteration cap (exit_reason=
    max_iterations) must surface a TRUNCATED marker in the formatted result,
    even though status stays 'completed' (a summary exists)."""
    evt = _make_async_evt(
        status="completed",
        summary="Did part of the work then ran out of budget.",
        exit_reason="max_iterations",
    )
    text = format_process_notification(evt)
    assert text is not None
    assert "TRUNCATED" in text
    assert "max_iterations" in text
    # The summary is still shown, just flagged.
    assert "Did part of the work" in text


def test_single_task_no_banner_when_clean():
    """A cleanly-finished subagent must NOT get a truncation banner."""
    evt = _make_async_evt(status="completed", summary="All done.", exit_reason="completed")
    text = format_process_notification(evt)
    assert text is not None
    assert "TRUNCATED" not in text


def test_batch_truncation_banner_marks_only_truncated_task():
    """In a batch, only the task that hit max_iterations gets the TRUNCATED
    marker; a clean sibling keeps the normal check icon."""
    evt = _make_async_evt(
        is_batch=True,
        goals=["clean task", "truncated task"],
        results=[
            {
                "task_index": 0,
                "status": "completed",
                "summary": "finished cleanly",
                "api_calls": 5,
                "exit_reason": "completed",
                "truncated": False,
            },
            {
                "task_index": 1,
                "status": "completed",
                "summary": "cut off mid-work",
                "api_calls": 250,
                "exit_reason": "max_iterations",
                "truncated": True,
            },
        ],
    )
    text = format_process_notification(evt)
    assert text is not None
    assert "TRUNCATED" in text
    # The clean task's summary and the truncated one's both render...
    assert "finished cleanly" in text
    assert "cut off mid-work" in text
    # ...but the banner is tied to the truncated task, not the clean one.
    clean_pos = text.index("finished cleanly")
    banner_pos = text.index("TRUNCATED")
    # The header banner for task 2 appears after task 1's summary.
    assert banner_pos > clean_pos


def _patch_delegation_cfg(monkeypatch, model="upstage/solar-pro-4", provider="openrouter"):
    """Pin the delegation config the notice renderer reads (adapts the
    #97667 tests to the shipped implementation, which reads the configured
    model from config rather than the event's model field)."""
    import agent.completion_notices.rendering as _prn

    monkeypatch.setattr(
        _prn, "_delegation_config", lambda: {"model": model, "provider": provider}
    )


def test_batch_model_rejection_notice_prepended(monkeypatch):
    """A rejected delegation model must surface ONE config-level notice above
    the per-task blocks instead of staying buried in each summary (#97654)."""
    rejection = "HTTP 400: upstage/solar-pro-4 is not a valid model ID"
    _patch_delegation_cfg(monkeypatch)
    evt = _make_async_evt(
        is_batch=True,
        model="upstage/solar-pro-4",
        goals=["task a", "task b"],
        results=[
            {
                "task_index": 0,
                "status": "completed",
                "summary": rejection,
                "api_calls": 1,
                "duration_seconds": 0.74,
                "exit_reason": "max_iterations",
                "truncated": True,
            },
            {
                "task_index": 1,
                "status": "completed",
                "summary": rejection,
                "api_calls": 1,
                "duration_seconds": 0.71,
                "exit_reason": "max_iterations",
                "truncated": True,
            },
        ],
    )
    text = format_process_notification(evt)
    assert text is not None
    assert "SUBAGENT MODEL REJECTED" in text
    assert "upstage/solar-pro-4" in text
    assert "delegation.model" in text
    # The notice precedes the per-task blocks, not just trails them.
    assert text.index("SUBAGENT MODEL REJECTED") < text.index("TASK 1/2")


def test_batch_model_rejection_notice_absent_when_clean(monkeypatch):
    """Ordinary summaries must not grow a model-rejection notice."""
    _patch_delegation_cfg(monkeypatch, model="upstage/solar-pro4")
    evt = _make_async_evt(
        is_batch=True,
        model="upstage/solar-pro4",
        goals=["task a"],
        results=[
            {
                "task_index": 0,
                "status": "completed",
                "summary": "did the work",
                "api_calls": 3,
                "exit_reason": "completed",
                "truncated": False,
            },
        ],
    )
    text = format_process_notification(evt)
    assert text is not None
    assert "SUBAGENT MODEL REJECTED" not in text


def test_batch_model_rejection_notice_requires_configured_model_in_text(monkeypatch):
    """A model_not_found pattern naming a DIFFERENT model than the configured
    delegation model is task-level noise, not a config-level rejection."""
    _patch_delegation_cfg(monkeypatch, model="upstage/solar-pro4")
    evt = _make_async_evt(
        is_batch=True,
        model="upstage/solar-pro4",
        goals=["task a"],
        results=[
            {
                "task_index": 0,
                "status": "completed",
                "summary": "HTTP 400: other/model-x is not a valid model ID",
                "api_calls": 1,
                "exit_reason": "max_iterations",
                "truncated": True,
            },
        ],
    )
    text = format_process_notification(evt)
    assert text is not None
    assert "SUBAGENT MODEL REJECTED" not in text


# ---------------------------------------------------------------------------
# Per-group completion units: ungrouped tasks return alone, a `group` returns
# together, and the units of one call share ONE capacity slot.
# ---------------------------------------------------------------------------

def _grouped_fanout(monkeypatch, tasks, gates):
    """delegate_task(tasks) in the background with gated fake children; returns the parsed handle."""
    from unittest.mock import MagicMock
    import agent.subagents.spawn as dt

    parent = MagicMock()
    parent._delegate_depth = 0
    parent.session_id = "sess"
    parent._interrupt_requested = False
    parent._active_children = []
    parent._active_children_lock = None

    def child(task_index, goal, child=None, parent_agent=None, **kw):
        gates[task_index].wait(timeout=60)
        return {"task_index": task_index, "status": "completed", "summary": f"done: {goal}", "api_calls": 1,
                "duration_seconds": 0.1, "model": "m", "exit_reason": "completed"}

    def build(**kw):
        c = MagicMock()
        c._delegate_role = "leaf"
        c._subagent_id = f"s{kw['task_index']}"
        return c

    creds = {"model": "m", "provider": None, "base_url": None, "api_key": None, "api_mode": None, "command": None,
             "args": None}
    monkeypatch.setattr(dt, "_build_child_agent", build)
    monkeypatch.setattr(dt, "_run_single_child", child)
    monkeypatch.setattr("agent.subagents.routes._resolve_delegation_credentials", lambda *a, **k: creds)
    return json.loads(dt.delegate_task(tasks=tasks, background=True, parent_agent=parent))


def test_ungrouped_task_completes_alone_and_group_completes_together(monkeypatch):
    """With delegation.independent_completions on, a finished ungrouped task must not wait for its siblings;
    tasks sharing a `group` must."""
    import agent.subagents.spawn as dt
    monkeypatch.setattr("agent.subagents.config._load_config", lambda: {"independent_completions": True})
    gates = [threading.Event() for _ in range(4)]
    tasks = [
        {"goal": "review PR 1 thoroughly and report"},
        {"goal": "compare approach A in detail", "group": "cmp"},
        {"goal": "compare approach B in detail", "group": "cmp"},
        {"goal": "review PR 2 thoroughly and report"},
    ]
    handle = _grouped_fanout(monkeypatch, tasks, gates)
    assert handle["status"] == "dispatched"
    by_group = {tuple(u["task_indexes"]): u["group"] for u in handle["units"]}
    assert by_group == {(0,): None, (1, 2): "cmp", (3,): None}

    gates[3].set()
    evt = _drain_one()
    assert [r["task_index"] for r in evt["results"]] == [3]  # PR 2 landed while everything else still runs
    assert "review PR 2" in format_process_notification(evt)

    gates[1].set()
    assert _drain_one(timeout=0.5) is None  # half a group is not a completion
    gates[2].set()
    evt = _drain_one()
    assert evt["group"] == "cmp" and [r["task_index"] for r in evt["results"]] == [1, 2]

    gates[0].set()
    assert [r["task_index"] for r in _drain_one()["results"]] == [0]


def test_multi_unit_background_payload_uses_per_unit_handles():
    """A split call must not expose unit 1 as a misleading call-wide cancellation handle."""
    from agent.subagents.batch import _Batch, _dispatched_payload

    tasks = [{"goal": "one"}, {"goal": "two"}]
    batch = _Batch(
        task_list=tasks, children=[], parent_agent=object(), creds={"model": "m"}, context=None,
        top_role="leaf", max_children=2, live_deleg_id="call-id", live_writers=[], live_paths=[],
        origin_wake_sid="", origin_ui_session_id="", origin_owner_transport=None,
        origin_owner_session_record=None, origin_session_history_delivery=False, overall_start=time.monotonic(),
    )
    units = [replace(batch, children=[(0, tasks[0], object())]), replace(batch, children=[(1, tasks[1], object())])]
    payload = _dispatched_payload(batch, [(units[0], "call-id-1"), (units[1], "call-id-2")])
    assert "delegation_id" not in payload
    assert [unit["delegation_id"] for unit in payload["units"]] == ["call-id-1", "call-id-2"]


def test_partial_multi_unit_payload_uses_accepted_unit_handle():
    """A partial multi-unit response must identify the runnable unit, not the bare call."""
    from agent.subagents.batch import _Batch, _dispatched_payload

    tasks = [{"goal": "one"}, {"goal": "two"}]
    batch = _Batch(
        task_list=tasks, children=[], parent_agent=object(), creds={"model": "m"}, context=None,
        top_role="leaf", max_children=2, live_deleg_id="call-id", live_writers=[], live_paths=[],
        origin_wake_sid="", origin_ui_session_id="", origin_owner_transport=None,
        origin_owner_session_record=None, origin_session_history_delivery=False, overall_start=time.monotonic(),
    )
    unit = replace(batch, children=[(1, tasks[1], object())])
    payload = _dispatched_payload(batch, [(unit, "call-id-2")])
    assert payload["delegation_id"] == "call-id-2"


def test_units_of_one_call_share_a_single_capacity_slot():
    """Splitting a call into per-task completions must not consume more pool capacity than the call did."""
    gate = threading.Event()

    def blocker():
        gate.wait(timeout=60)
        return {"results": [], "total_duration_seconds": 0}

    common = dict(goals=["a", "b"], context=None, toolsets=None, role="leaf", model="m", session_key="",
                  runner=blocker, max_async_children=1)
    first = ad.dispatch_async_delegation_batch(delegation_id="deleg_call-1", task_indexes=[0], **common)
    second = ad.dispatch_async_delegation_batch(delegation_id="deleg_call-2", task_indexes=[1],
                                                slot_key="deleg_call-1", **common)
    other = ad.dispatch_async_delegation_batch(delegation_id="deleg_other", max_queued_delegations=1, **common)
    assert (first["status"], second["status"], other["status"]) == ("dispatched", "dispatched", "queued")
    assert ad.active_task_count() == 2
    gate.set()
    # The two slot-sharing units finish in either order once the gate opens, so collect every
    # expected completion instead of draining for one id at a time (which discards the other).
    wanted = {"deleg_call-1", "deleg_call-2", "deleg_other"}
    seen = set()
    deadline = time.monotonic() + 10.0
    while seen != wanted and time.monotonic() < deadline:
        try:
            evt = process_registry.completion_queue.get(timeout=0.05)
        except queue.Empty:
            continue
        if evt.get("delegation_id") in wanted:
            seen.add(evt["delegation_id"])
    assert seen == wanted


def test_multi_task_call_is_one_completion_unless_independent_completions(monkeypatch):
    """Default: a background fan-out returns as ONE message when every task is done, so an orchestrator
    is not woken N times per call; `group` is inert until delegation.independent_completions is on."""
    import agent.subagents.spawn as dt
    monkeypatch.setattr("agent.subagents.config._load_config", dict)
    gates = [threading.Event() for _ in range(3)]
    tasks = [{"goal": "review PR 1 thoroughly and report"}, {"goal": "review PR 2 thoroughly and report", "group": "g"},
             {"goal": "review PR 3 thoroughly and report", "group": "g"}]
    handle = _grouped_fanout(monkeypatch, tasks, gates)
    assert handle["status"] == "dispatched" and "units" not in handle
    gates[0].set()
    gates[1].set()
    assert _drain_one(timeout=0.5) is None  # two of three done: no message yet
    gates[2].set()
    evt = _drain_one()
    assert sorted(r["task_index"] for r in evt["results"]) == [0, 1, 2]


def test_units_beyond_slot_count_still_start_and_are_not_stalled_while_queued(monkeypatch):
    """Units of one call share a slot, so live units can exceed the slot cap; every unit must still get a worker,
    and a unit must not be judged stalled for time it spent waiting to start."""
    _fast_stale_monitor(monkeypatch, idle=0.3, grace=0.2)
    started, release = [], threading.Event()
    frozen = lambda: (((0, None, None),), False)

    def blocker(uid):
        def run():
            started.append(uid)
            release.wait(timeout=10)
            return {"results": [{"task_index": 0, "status": "completed"}], "total_duration_seconds": 0}
        return run

    common = dict(goals=["x"], context=None, toolsets=None, role="leaf", model="m", session_key="", max_async_children=1)
    ad.dispatch_async_delegation_batch(delegation_id="deleg_c-1", runner=blocker("c-1"), progress_fn=frozen, **common)
    ad.dispatch_async_delegation_batch(delegation_id="deleg_c-2", runner=blocker("c-2"), slot_key="deleg_c-1", **common)
    deadline = time.monotonic() + 2.0
    while len(started) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert sorted(started) == ["c-1", "c-2"]  # second unit started despite a 1-slot pool

    # A unit whose runner has NOT started yet must not accrue stall time: pin the pool so it stays queued.
    monkeypatch.setattr(ad, "_get_executor", lambda n: ad._executor)
    ad.dispatch_async_delegation_batch(delegation_id="deleg_q", runner=blocker("q"), progress_fn=frozen,
                                       **{**common, "max_async_children": 3})
    time.sleep(0.7)  # > idle + grace with the unit still queued
    with ad._records_lock:
        assert ad._records["deleg_q"]["status"] == "running"
    assert "q" not in started
    release.set()


def test_child_finished_before_crash_is_recovered_with_its_result(tmp_path):
    """Real-import E2E: a 2-task group unit whose owner dies mid-run replays the finished child's real result
    and marks only the unfinished sibling unknown — a crash costs the stragglers, never the finished work."""
    repo = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    env = {**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": repo}
    producer = r'''
import os, sys, time
from unittest.mock import MagicMock
import agent.subagents.spawn as dt
from agent.subagents import routes
parent = MagicMock(); parent._delegate_depth = 0; parent.session_id = "sess"; parent._interrupt_requested = False
parent._active_children = []; parent._active_children_lock = None
def child(task_index, goal, child=None, parent_agent=None, **kw):
    if task_index == 1:
        time.sleep(600)
    return {"task_index": task_index, "status": "completed", "summary": f"done: {goal}", "api_calls": 1,
            "duration_seconds": 0.1, "model": "m", "exit_reason": "completed"}
def build(**kw):
    c = MagicMock(); c._delegate_role = "leaf"; c._subagent_id = f"s{kw['task_index']}"; return c
creds = {"model": "m", "provider": None, "base_url": None, "api_key": None, "api_mode": None, "command": None, "args": None}
dt._build_child_agent = build; dt._run_single_child = child; routes._resolve_delegation_credentials = lambda *a, **k: creds
dt.delegate_task(tasks=[{"goal": "fast member of the group task", "group": "g"},
                        {"goal": "slow member of the group task", "group": "g"}], background=True, parent_agent=parent)
time.sleep(2.0)
sys.stdout.flush(); os._exit(1)
'''
    subprocess.run([sys.executable, "-c", producer], cwd=repo, env=env, text=True, capture_output=True, timeout=30, check=False)
    consumer = r'''
import json, queue
from agent.subagents import background as ad
q = queue.Queue(); ad.restore_undelivered_completions(q)
print(json.dumps(q.get_nowait(), sort_keys=True))
'''
    second = subprocess.run([sys.executable, "-c", consumer], cwd=repo, env=env, text=True, capture_output=True,
                            timeout=15, check=True)
    evt = json.loads(second.stdout.strip().splitlines()[-1])
    by_index = {r["task_index"]: r for r in evt["results"]}
    assert by_index[0]["status"] == "completed" and by_index[0]["summary"] == "done: fast member of the group task"
    assert by_index[1]["status"] == "unknown"
    assert "1/2 child results were recorded" in evt["error"]
    assert "done: fast member" in format_process_notification(evt)


def test_one_child_unit_keeps_its_finished_child_when_the_owner_dies(tmp_path):
    """#116000: a detached unit with exactly ONE child had NO durable record of that child at all — only the
    multi-child join path called ``record_unit_child`` — so an owner death (OOM-kill / orphaning) anywhere in the
    window after the child returned (host-owned finalize, transcripts, manifest, then the durable completion write)
    replayed a bare "outcome unknown" and threw the finished work away. Real-import E2E: a one-task background
    ``delegate_task`` child completes, the owner is killed while blocked inside that window, and a fresh process
    must replay the child's real result to the parent."""
    repo = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    marker = tmp_path / "child-returned.flag"
    env = {**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": repo, "REPRO_MARKER": str(marker)}
    producer = r'''
import os, sys, time
from unittest.mock import MagicMock
import agent.subagents.spawn as dt
from agent.subagents import routes
import agent.subagents.batch as dtd
parent = MagicMock(); parent._delegate_depth = 0; parent.session_id = "sess"; parent._interrupt_requested = False
parent._active_children = []; parent._active_children_lock = None
def child(task_index, goal, child=None, parent_agent=None, **kw):
    return {"task_index": task_index, "status": "completed", "summary": f"done: {goal}", "api_calls": 1,
            "duration_seconds": 0.1, "model": "m", "exit_reason": "completed"}
def build(**kw):
    c = MagicMock(); c._delegate_role = "leaf"; c._subagent_id = f"s{kw['task_index']}"; return c
creds = {"model": "m", "provider": None, "base_url": None, "api_key": None, "api_mode": None, "command": None, "args": None}
dt._build_child_agent = build; dt._run_single_child = child; routes._resolve_delegation_credentials = lambda *a, **k: creds
def held_finalize(*a, **k):
    # The child's result exists; the owner still has host-owned finalize + transcripts + manifest + the durable
    # write to do. Block HERE so the driver kills the owner inside that window: deterministic, no race.
    open(os.environ["REPRO_MARKER"], "w").write("child-returned")
    time.sleep(600)
dtd._finalize_child_results = held_finalize
dt.delegate_task(tasks=[{"goal": "single background subagent"}], background=True, parent_agent=parent)
time.sleep(600)
'''
    proc = subprocess.Popen([sys.executable, "-u", "-c", producer], cwd=repo, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 60
        while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "the child never returned, so the death window was never reached"
    finally:
        proc.kill()
        proc.wait(timeout=20)
        time.sleep(0.3)  # let the OS reap the owner before recovery asks whether its pid is alive
    consumer = r'''
import json, queue
from agent.subagents import background as ad
q = queue.Queue(); ad.restore_undelivered_completions(q)
print(json.dumps(q.get_nowait(), sort_keys=True))
'''
    second = subprocess.run([sys.executable, "-u", "-c", consumer], cwd=repo, env=env, text=True,
                            capture_output=True, timeout=30, check=True)
    evt = json.loads(second.stdout.strip().splitlines()[-1])
    (entry,) = evt["results"]  # the finished child, not a fabricated "unknown"
    assert entry["status"] == "completed" and entry["summary"] == "done: single background subagent"
    assert "1/1 child results were recorded" in evt["error"]
    assert "done: single background subagent" in format_process_notification(evt)


@pytest.mark.platforms("posix")  # POSIX mode bits not enforced on Windows
def test_ledger_write_creates_state_db_0o600_under_permissive_umask(tmp_path, monkeypatch):
    """The ledger shares state.db with every other store user -- a fresh
    HERMES_HOME must land the file (and its WAL sidecar, if created) at 0o600
    after a ledger write, even under a permissive process umask."""
    import stat

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    old_umask = os.umask(0o022)
    try:
        ad.claim_completion_delivery("nope", "claim-1")
    finally:
        os.umask(old_umask)

    db_path = tmp_path / "state.db"
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    for suffix in ("-wal", "-shm"):
        sidecar = tmp_path / f"state.db{suffix}"
        if sidecar.exists():
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600


def test_post_insert_prune_failure_keeps_queued_dispatch_durable(monkeypatch):
    release = threading.Event()
    first = ad.dispatch_async_delegation(
        goal="occupy", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (release.wait(30), {"status": "completed"})[1], max_async_children=1,
    )
    assert first["status"] == "dispatched"

    def prune_failure():
        raise RuntimeError("retention database unavailable")

    monkeypatch.setattr(ad, "_prune_durable_records", prune_failure)
    queued = ad.dispatch_async_delegation(
        goal="survive housekeeping failure", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: {"status": "completed", "summary": "queued once"},
        max_async_children=1, max_queued_delegations=1,
    )
    assert queued["status"] == "queued"
    with ad._DB_LOCK, ad._transaction() as conn:
        assert conn.execute(
            "SELECT state FROM async_delegations WHERE delegation_id=?", (queued["delegation_id"],)
        ).fetchone() == ("queued",)

    release.set()
    assert _drain_for(first["delegation_id"]) is not None
    assert _drain_for(queued["delegation_id"]) is not None


def test_duplicate_delegation_id_rejected_before_mutation():
    started = threading.Event()
    release = threading.Event()
    delegation_id = "duplicate-id-309"

    first = ad.dispatch_async_delegation(
        goal="original", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: (started.set(), release.wait(5), {"status": "completed", "summary": "original"})[2],
        max_async_children=1, delegation_id=delegation_id,
    )
    assert first["status"] == "dispatched"
    assert started.wait(5)
    with ad._records_lock:
        original = ad._records[delegation_id]

    duplicate = ad.dispatch_async_delegation(
        goal="duplicate", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: {"status": "completed", "summary": "must not run"},
        max_async_children=1, delegation_id=delegation_id,
    )
    assert duplicate["status"] == "rejected"
    assert duplicate["accepted"] is False
    assert "already exists" in duplicate["error"]
    with ad._records_lock:
        assert ad._records[delegation_id] is original
    assert ad.active_count() == 1

    release.set()
    assert _drain_for(delegation_id) is not None
    deadline = time.monotonic() + 2
    while ad.active_count() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ad.active_count() == 0


def test_durably_nonterminal_delegation_id_rejected_before_mutation():
    delegation_id = "durable-duplicate-id-309"
    ad._persist_dispatch({
        "delegation_id": delegation_id, "session_key": "", "origin_ui_session_id": "",
        "parent_session_id": None, "origin_session_id": "", "dispatched_at": time.time(),
        "goal": "durable original", "role": "leaf", "model": "m",
    })
    duplicate = ad.dispatch_async_delegation(
        goal="duplicate", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: {"status": "completed"}, max_async_children=1, delegation_id=delegation_id,
    )
    assert duplicate["status"] == "rejected"
    assert duplicate["accepted"] is False
    assert "non-terminal" in duplicate["error"]
    with ad._DB_LOCK, ad._transaction() as conn:
        assert conn.execute(
            "SELECT state FROM async_delegations WHERE delegation_id=?", (delegation_id,)
        ).fetchone() == ("queued",)


def test_pre_insert_failure_leaves_no_durable_dispatch(monkeypatch):
    original_connect = ad._connect

    def connect_failure():
        raise RuntimeError("state database unavailable before insert")

    monkeypatch.setattr(ad, "_new_delegation_id", lambda: "pre-insert-failure")
    monkeypatch.setattr(ad, "_connect", connect_failure)
    result = ad.dispatch_async_delegation(
        goal="must not orphan", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: {"status": "completed"}, max_async_children=1,
    )
    assert result["status"] == "rejected"
    assert result["accepted"] is False
    delegation_id = next(iter(ad._records), None)
    assert delegation_id is None

    monkeypatch.setattr(ad, "_connect", original_connect)
    with ad._DB_LOCK, ad._transaction() as conn:
        assert conn.execute(
            "SELECT 1 FROM async_delegations WHERE delegation_id=?", ("pre-insert-failure",)
        ).fetchone() is None


def test_persist_failure_still_delivers_result_and_frees_slot(monkeypatch):
    """A failing terminal durable write (locked/full state.db) must not eat the completion
    event or park the record on ``finalizing`` (#76605, #112030): the event is the only delivery
    path and ``finalizing`` counts against ``max_concurrent_children`` forever."""
    def boom(event, result):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(ad, "_persist_completion", boom)
    res = ad.dispatch_async_delegation(
        goal="g", context=None, toolsets=None, role="leaf", model="m", session_key="",
        runner=lambda: {"status": "completed", "summary": "done"}, max_async_children=1,
    )
    evt = _drain_for(res["delegation_id"])

    assert evt is not None and evt["status"] == "completed" and evt["summary"] == "done"
    deadline = time.monotonic() + 2.0
    while ad.active_count() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ad.active_count() == 0
    with ad._records_lock:
        assert ad._records[res["delegation_id"]]["status"] == "completed"


def test_prune_never_evicts_live_records():
    """Retention pruning drops TERMINAL records only; ``stalling``/``finalizing`` are live work
    (#76605, #112030). A stalling record has no ``completed_at`` so it sorts oldest and was the
    first eviction candidate, sending its late runner return into the missing-record path."""
    with ad._records_lock:
        for status, ts in (("stalling", 1.0), ("finalizing", 2.0), ("running", 3.0)):
            ad._records[f"live-{status}"] = {"delegation_id": f"live-{status}", "status": status,
                                             "dispatched_at": ts, "completed_at": None}
        for i in range(ad._MAX_RETAINED_COMPLETED + 1):
            ad._records[f"done-{i}"] = {"delegation_id": f"done-{i}", "status": "completed",
                                        "dispatched_at": 100.0 + i, "completed_at": 200.0 + i}
        ad._prune_completed_locked()
        survivors = set(ad._records)

    assert {"live-stalling", "live-finalizing", "live-running"} <= survivors
    assert "done-0" not in survivors and len(survivors - {"live-stalling", "live-finalizing", "live-running"}) == ad._MAX_RETAINED_COMPLETED



@pytest.mark.parametrize("batch", [False, True])
def test_completion_notice_does_not_echo_oversized_task_source(batch):
    """Regression: a huge dispatch context (a full review diff) was echoed verbatim into the completion
    message; that 947 KB user turn then sat in the protected tail and blocked compression. The parent
    already holds the context in its own transcript, so the notice keeps only a bounded reminder."""
    head_marker, tail_marker = "REVIEW-INSTRUCTIONS-HEAD", "DIFF-TAIL-MARKER"
    context = head_marker + "\n" + ("-removed line of a large diff\n" * 40_000) + tail_marker
    result_text = "Verdict: approve. Only low-severity leftovers."
    common = dict(context=context, toolsets=None, role="leaf", model="m", session_key="", max_async_children=3)
    if batch:
        handle = ad.dispatch_async_delegation_batch(
            goals=["Review candidate abc"],
            runner=lambda: {"results": [{"task_index": 0, "status": "completed", "summary": result_text}]},
            **common)
    else:
        handle = ad.dispatch_async_delegation(
            goal="Review candidate abc",
            runner=lambda: {"status": "completed", "summary": result_text, "api_calls": 3},
            **common)
    evt = _drain_for(handle["delegation_id"])
    assert evt is not None
    text = format_process_notification(evt)
    assert result_text in text
    assert head_marker in text, "the start of the dispatched context still orients the parent"
    assert tail_marker not in text, "the bulk of an oversized context must not be echoed back"
    assert len(text) < len(context) // 10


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


def test_stopped_unit_keeps_child_and_terminal_evidence_without_reoffering(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    unit = "stopped-unit"
    now = time.time()
    with ad._DB_LOCK, ad._transaction() as conn:
        conn.execute(
            "INSERT INTO async_delegations "
            "(delegation_id, origin_session, state, dispatched_at, updated_at, delivery_state, task_json) "
            "VALUES (?, 'test', 'running', ?, ?, 'pending', '{}')", (unit, now, now))
    event = {"type": "async_delegation", "delegation_id": unit, "status": "completed", "completed_at": now}
    child = {"task_index": 0, "status": "completed", "summary": "done"}
    old_id = ad._persist_outbox_event(dict(event), None, event_kind="task_failure")
    with ad._DB_LOCK, ad._transaction() as conn:
        conn.execute("UPDATE async_delegations SET delivery_state='dropped' WHERE delegation_id=?", (unit,))
    assert ad.record_unit_child(unit, child) == "dropped"
    assert ad._claim_outbox_delivery(old_id, "worker") is None
    with ad._DB_LOCK, ad._transaction() as conn:
        assert not ad._outbox_delivery_rows(conn)
        row = conn.execute("SELECT result_json FROM async_delegations WHERE delegation_id=?", (unit,)).fetchone()
        assert json.loads(row[0])["results"][0]["summary"] == "done"
    result = {"status": "completed", "summary": "done"}
    assert ad._persist_completion(event, result, expected_state="running") == "dropped"
    assert ad._reconcile_terminal_write(event, result, "running") == "dropped"
    with ad._DB_LOCK, ad._transaction() as conn:
        row = conn.execute("SELECT state, delivery_state, result_json FROM async_delegations WHERE delegation_id=?",
                           (unit,)).fetchone()
        assert tuple(row[:2]) == ("completed", "dropped")
        assert json.loads(row[2])["summary"] == "done"
