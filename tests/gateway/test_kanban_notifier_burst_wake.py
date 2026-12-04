"""A burst of Kanban status notices for one owner topic runs one agent turn, not one per card.

A state.db lock storm crashed 22 cards within seconds; every crash woke its owner topic with its
own turn, and a person's message waited ~11 minutes behind them. Wakes for one topic now share a
turn that names every card, and a burst still arriving waits a few seconds to settle first.
"""

import asyncio
import time
from types import SimpleNamespace

from gateway import kanban_watchers_notifier as notifier
from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn

CHAT, THREAD = "chat-1", "139328"
QUIET = getattr(notifier, "WAKE_QUIET_SECONDS", 8)
MAX_HOLD = getattr(notifier, "WAKE_MAX_HOLD_SECONDS", 30)


class RecordingAdapter:
    """Push-capable adapter (no supports_async_delivery attr => push); each wake is one turn."""

    def __init__(self, fail_wakes=False):
        self.sent = []
        self.turns = []
        self.fail_wakes = fail_wakes

    async def send(self, chat_id, text, metadata=None):
        self.sent.append(text)

    async def handle_message(self, event):
        self.turns.append(event.text)
        if self.fail_wakes:
            raise RuntimeError("simulated wake failure")
        event._gateway_accepted = True


def _runner(adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    return runner


async def _tick(monkeypatch, runner, *, at=None):
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(notifier, "time", SimpleNamespace(time=lambda: at if at is not None else time.time()),
                        raising=False)
    runner._running = True
    await runner._kanban_notifier_watcher(interval=1)


def _cards(n, *, mode="wake", thread=THREAD, chat=CHAT):
    conn = kbc.connect()
    try:
        tids = []
        for i in range(n):
            tid = kb.create_task(conn, title=f"card {i}", assignee="worker", session_id="agent:main:telegram:dm:chat-1")
            kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id=chat, thread_id=thread,
                               chat_type="dm", delivery_mode=mode)
            kb.complete_task(conn, tid, summary=f"handoff {i}")
            tids.append(tid)
        return tids
    finally:
        conn.close()


def _age_events(seconds):
    conn = kbc.connect()
    try:
        with kb.write_txn(conn):
            conn.execute("UPDATE task_events SET created_at = created_at - ?", (seconds,))
    finally:
        conn.close()


def _unseen(tid, thread=THREAD, chat=CHAT):
    conn = kbc.connect()
    try:
        return kbn.unseen_events_for_sub(conn, task_id=tid, platform="telegram", chat_id=chat,
                                         thread_id=thread, kinds=["completed"])[1]
    finally:
        conn.close()


def test_a_burst_of_notices_for_one_topic_runs_one_turn_listing_every_card(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "burst.db"))
    kb.init_db()
    tids = _cards(4)
    adapter = RecordingAdapter()
    runner = _runner(adapter)

    # The burst is still arriving: its claims wait for it to settle.
    asyncio.run(_tick(monkeypatch, runner))
    assert adapter.turns == []
    assert all(_unseen(tid) for tid in tids)

    # Settled: one turn names all 4 cards and carries each handoff, and every cursor advances.
    asyncio.run(_tick(monkeypatch, runner, at=time.time() + QUIET + 1))
    assert len(adapter.turns) == 1
    turn = adapter.turns[0]
    for i, tid in enumerate(tids):
        assert tid in turn and f"handoff {i}" in turn
    assert "4 cards" in turn
    assert all(_unseen(tid) == [] for tid in tids)

    # Nothing is redelivered.
    asyncio.run(_tick(monkeypatch, runner, at=time.time() + 60))
    assert len(adapter.turns) == 1


def test_notify_and_wake_cards_keep_their_own_pings_but_share_the_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "pings.db"))
    kb.init_db()
    tids = _cards(3, mode="notify+wake")
    _age_events(QUIET + 1)
    adapter = RecordingAdapter()
    asyncio.run(_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.sent) == 3
    assert len(adapter.turns) == 1 and all(tid in adapter.turns[0] for tid in tids)


def test_a_lone_card_wakes_at_once_with_the_single_card_text(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "lone.db"))
    kb.init_db()
    [tid] = _cards(1)
    adapter = RecordingAdapter()
    asyncio.run(_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.turns) == 1
    assert adapter.turns[0].startswith(f"[kanban] Task {tid} completed.")


def test_different_topics_get_their_own_turns(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "topics.db"))
    kb.init_db()
    first = _cards(2, thread="1")
    second = _cards(2, thread="2")
    _age_events(QUIET + 1)
    adapter = RecordingAdapter()
    asyncio.run(_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.turns) == 2
    assert sorted(sorted(tid for tid in first + second if tid in turn) for turn in adapter.turns) == sorted(
        [sorted(first), sorted(second)])


def test_a_burst_that_keeps_arriving_is_held_at_most_the_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "cap.db"))
    kb.init_db()
    old = _cards(1)
    _age_events(MAX_HOLD)
    fresh = _cards(1)
    adapter = RecordingAdapter()
    asyncio.run(_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.turns) == 1 and all(tid in adapter.turns[0] for tid in old + fresh)


def test_a_failed_shared_wake_retries_every_card_it_carried(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "fail.db"))
    kb.init_db()
    tids = _cards(3)
    _age_events(QUIET + 1)
    adapter = RecordingAdapter(fail_wakes=True)
    runner = _runner(adapter)
    asyncio.run(_tick(monkeypatch, runner))
    assert len(adapter.turns) == 1
    assert all(len(_unseen(tid)) == 1 for tid in tids)
    assert sorted(runner._kanban_sub_fail_counts.values()) == [1, 1, 1]

    adapter.fail_wakes = False
    asyncio.run(_tick(monkeypatch, runner))
    assert len(adapter.turns) == 2 and all(tid in adapter.turns[1] for tid in tids)
    assert all(_unseen(tid) == [] for tid in tids)
    assert runner._kanban_sub_fail_counts == {}


def test_a_large_batch_keeps_every_card_inside_the_self_post_limit():
    parts = [
        notifier._WakePart(
            task_id=f"card-{i}", body=f"status-{i}", handoff="x" * notifier.WAKE_HANDOFF_LIMIT,
            quiet=False, diagnostic=False, kinds=frozenset({"completed"}),
        )
        for i in range(4)
    ]

    turn = notifier._render_wake(parts)

    assert len(turn) <= notifier.WAKE_BATCH_TEXT_LIMIT
    assert all(part.task_id in turn for part in parts)
    assert turn.count("Result cut at") == len(parts)
