"""Only one subscribed topic asks the user about a blocked ticket.

Every topic subscribed to a ticket is woken when it blocks. The oldest waking subscription (the
creating topic) owns the question to the user; the others get a silent variant and keep receiving
the events. Ownership is derived from the subscription rows, so it passes to the next-oldest when
the owner unsubscribes.
"""

import asyncio

import pytest

from agent.i18n import t
from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn

pytestmark = pytest.mark.usefixtures("settled_kanban_wakes")

THREADS = ("101", "202", "303")
ASK = t("gateway.kanban.wake.quiet_guidance")
SILENT = t("gateway.kanban.wake.not_asker_guidance")


class RecordingAdapter:
    def __init__(self):
        self.handled = []

    async def send(self, chat_id, text, metadata=None):
        pass

    async def handle_message(self, event):
        self.handled.append(event)
        event._gateway_accepted = True

    def wakes_by_thread(self):
        return {e.source.thread_id: e.text for e in self.handled}


async def _one_tick(monkeypatch, adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await runner._kanban_notifier_watcher(interval=1)


def _ticket_with_subscribers(threads=THREADS):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="followed", assignee="worker")
        for thread in threads:
            kbn.add_notify_sub(
                conn, task_id=tid, platform="telegram", chat_id="chat-1", thread_id=thread,
                delivery_mode="wake", delivery_metadata={"chat_type": "dm", "thread_id": thread},
            )
        return tid
    finally:
        conn.close()


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "ask-owner.db"))
    kb.init_db()


def test_only_the_asker_is_told_to_ask_when_a_ticket_needs_input(board, monkeypatch):
    tid = _ticket_with_subscribers()
    conn = kbc.connect()
    try:
        kb.block_task(conn, tid, reason="which account?", kind="needs_input")
    finally:
        conn.close()

    adapter = RecordingAdapter()
    asyncio.run(_one_tick(monkeypatch, adapter))

    wakes = adapter.wakes_by_thread()
    assert set(wakes) == set(THREADS)
    assert ASK in wakes["101"] and SILENT not in wakes["101"]
    for thread in ("202", "303"):
        assert SILENT in wakes[thread] and ASK not in wakes[thread]
        assert "NO_REPLY" in wakes[thread]


def test_next_oldest_subscriber_becomes_asker_when_the_asker_unsubscribes(board, monkeypatch):
    tid = _ticket_with_subscribers()
    conn = kbc.connect()
    try:
        assert kbn.ask_owner_key(conn, tid) == ("telegram", "chat-1", "101")
        kbn.remove_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1", thread_id="101")
        assert kbn.ask_owner_key(conn, tid) == ("telegram", "chat-1", "202")
        kb.block_task(conn, tid, reason="which account?", kind="needs_input")
    finally:
        conn.close()

    adapter = RecordingAdapter()
    asyncio.run(_one_tick(monkeypatch, adapter))

    wakes = adapter.wakes_by_thread()
    assert set(wakes) == {"202", "303"}
    assert ASK in wakes["202"]
    assert SILENT in wakes["303"] and ASK not in wakes["303"]


def test_resubscribing_does_not_take_ownership_from_the_asker(board):
    tid = _ticket_with_subscribers()
    conn = kbc.connect()
    try:
        kbn.add_notify_sub(
            conn, task_id=tid, platform="telegram", chat_id="chat-1", thread_id="303",
            delivery_mode="wake",
        )
        assert kbn.ask_owner_key(conn, tid) == ("telegram", "chat-1", "101")
    finally:
        conn.close()


def test_a_completion_still_wakes_every_subscriber(board, monkeypatch):
    tid = _ticket_with_subscribers()
    conn = kbc.connect()
    try:
        kb.complete_task(conn, tid, summary="shipped")
    finally:
        conn.close()

    adapter = RecordingAdapter()
    asyncio.run(_one_tick(monkeypatch, adapter))

    wakes = adapter.wakes_by_thread()
    assert set(wakes) == set(THREADS)
    assert all("shipped" in text for text in wakes.values())
    assert SILENT in wakes["202"] and SILENT in wakes["303"]


def test_inherited_subscriptions_keep_the_parents_age_order(board):
    """The oldest parent subscription owns the child even when its key sorts last."""
    conn = kbc.connect()
    try:
        parent = _ticket_with_subscribers(("900", "100"))
        conn.execute(
            "UPDATE kanban_notify_subs SET created_at = CASE thread_id WHEN '900' THEN 1000 ELSE 2000 END "
            "WHERE task_id = ?", (parent,),
        )
        child = kb.create_task(conn, title="child", assignee="worker", parents=[parent])
        assert kbn.ask_owner_key(conn, child) == ("telegram", "chat-1", "900")
    finally:
        conn.close()


def test_the_creating_topic_outranks_inherited_subscriptions(board):
    conn = kbc.connect()
    try:
        parent = _ticket_with_subscribers(("100", "200"))
        child = kb.create_task(conn, title="child", assignee="worker", parents=[parent])
        kbn.add_notify_sub(
            conn, task_id=child, platform="telegram", chat_id="chat-1", thread_id="777",
            delivery_mode="wake",
        )
        kbn.claim_ask_owner(conn, task_id=child, platform="telegram", chat_id="chat-1", thread_id="777")
        assert kbn.ask_owner_key(conn, child) == ("telegram", "chat-1", "777")
        # An inherited row that is also the creating topic is promoted the same way.
        kbn.claim_ask_owner(conn, task_id=child, platform="telegram", chat_id="chat-1", thread_id="200")
        assert kbn.ask_owner_key(conn, child) == ("telegram", "chat-1", "200")
    finally:
        conn.close()
