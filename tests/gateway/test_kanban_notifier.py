import asyncio
import os


import pytest

from gateway.config import Platform
from gateway.kanban_watchers_common import (
    _acquire_singleton_lock,
    _release_singleton_lock,
)
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn


pytestmark = pytest.mark.usefixtures("settled_kanban_wakes")


class RecordingAdapter:
    def __init__(self):
        self.sent = []
        self.handled = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text, "metadata": metadata or {}})

    async def handle_message(self, event):
        self.handled.append(event)
        event._gateway_accepted = True


class DisconnectedAdapters(dict):
    """Expose a platform during collection, then simulate disconnect on get()."""

    def get(self, key, default=None):
        return None


async def _run_one_notifier_tick(monkeypatch, runner):
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await runner._kanban_notifier_watcher(interval=1)


def _make_runner(adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._kanban_sub_fail_counts = {}
    # Most tests model the default gateway after its dispatcher acquired the
    # singleton lock. Tests for startup or non-owner gateways clear this.
    runner._kanban_dispatcher_lock_handle = object()
    return runner


def _create_completed_subscription(summary="done once"):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="notify once", assignee="worker")
        kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1")
        kb.complete_task(conn, tid, summary=summary)
        return tid
    finally:
        conn.close()


def _unseen_terminal_events(tid):
    conn = kbc.connect()
    try:
        _, events = kbn.unseen_events_for_sub(
            conn,
            task_id=tid,
            platform="telegram",
            chat_id="chat-1",
            kinds=["completed", "blocked", "gave_up", "crashed", "timed_out"],
        )
        return events
    finally:
        conn.close()


def test_kanban_notifier_replays_telegram_dm_topic_delivery_metadata(tmp_path, monkeypatch):
    db_path = tmp_path / "dm-topic-metadata.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()

    conn = kbc.connect()
    try:
        tid = kb.create_task(
            conn,
            title="dm topic task",
            assignee="worker",
            session_id="agent:main:telegram:dm:chat-1",
        )
        kbn.add_notify_sub(
            conn,
            task_id=tid,
            platform="telegram",
            chat_id="chat-1",
            thread_id="20197",
            delivery_mode="notify+wake",
            delivery_metadata={
                "chat_type": "dm",
                "direct_messages_topic_id": "20197",
                "telegram_dm_topic_reply_fallback": True,
                "telegram_reply_to_message_id": "462",
                "thread_id": "20197",
            },
        )
        kb.complete_task(conn, tid, summary="done")
    finally:
        conn.close()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1
    assert adapter.sent[0]["metadata"] == {
        "chat_type": "dm",
        "direct_messages_topic_id": "20197",
        "telegram_dm_topic_reply_fallback": True,
        "telegram_reply_to_message_id": "462",
        "thread_id": "20197",
    }
    assert len(adapter.handled) == 1
    assert adapter.handled[0].source.chat_type == "dm"
    assert adapter.handled[0].source.thread_id == "20197"


def test_active_named_profile_subscription_is_delivered(tmp_path, monkeypatch):
    """A sub stamped with the gateway's own named profile uses self.adapters.

    Regression for #71340: on a standalone (non-multiplex) gateway running a
    named profile, _authorization_adapter() used to treat the active name as a
    multiplex secondary, find no _profile_adapters entry, fail closed, and
    rewind the claim forever — silent zero-delivery.
    """
    db_path = tmp_path / "actionable-block.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    reason = "AGE-39 — https://linear.example/AGE-39 — publishing verified."
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="approval", assignee="publisher")
        kbn.add_notify_sub(
            conn,
            task_id=tid,
            platform="telegram",
            chat_id="chat-1",
            notifier_profile="main",
        )
        kb.block_task(conn, tid, reason=reason, kind="needs_input")
    finally:
        conn.close()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    runner._active_profile_name = lambda: "main"

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1
    message = adapter.sent[0]["text"]
    assert tid in message
    assert "blocked" in message


def test_non_dispatch_gateway_claims_only_its_profile_subscriptions(
    tmp_path, monkeypatch,
):
    """A profile gateway delivers its events while another gateway dispatches."""
    db_path = tmp_path / "cross-profile-notifier.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    conn = kbc.connect()
    try:
        foreign_tid = kb.create_task(
            conn, title="default-owned", assignee="worker",
        )
        kbn.add_notify_sub(
            conn,
            task_id=foreign_tid,
            platform="telegram",
            chat_id="default-chat",
            notifier_profile="default",
        )
        kb.complete_task(conn, foreign_tid, summary="default done")

        owned_tid = kb.create_task(
            conn, title="writer-owned", assignee="worker",
        )
        kbn.add_notify_sub(
            conn,
            task_id=owned_tid,
            platform="telegram",
            chat_id="writer-chat",
            notifier_profile="writer",
        )
        kb.complete_task(conn, owned_tid, summary="writer done")
    finally:
        conn.close()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    runner._active_profile_name = lambda: "writer"
    runner._kanban_dispatcher_lock_handle = None

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert [delivery["chat_id"] for delivery in adapter.sent] == ["writer-chat"]
    assert owned_tid in adapter.sent[0]["text"]
    assert len(_unseen_terminal_events_for(foreign_tid, "default-chat")) == 1


def test_legacy_subscription_requires_confirmed_dispatcher_lock_owner(
    tmp_path, monkeypatch,
):
    """Startup and lock-losing gateways cannot claim legacy notifications."""
    db_path = tmp_path / "legacy-lock-owner.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()
    conn = kbc.connect()
    try:
        task_id = kb.create_task(conn, title="legacy", assignee="worker")
        kbn.add_notify_sub(
            conn,
            task_id=task_id,
            platform="telegram",
            chat_id="legacy-chat",
        )
        kb.complete_task(conn, task_id, summary="legacy done")
    finally:
        conn.close()

    startup_adapter = RecordingAdapter()
    startup_runner = _make_runner(startup_adapter)
    startup_runner._kanban_dispatcher_lock_handle = None
    asyncio.run(_run_one_notifier_tick(monkeypatch, startup_runner))
    assert startup_adapter.sent == []
    assert len(_unseen_terminal_events_for(task_id, "legacy-chat")) == 1

    lock_path = tmp_path / ".dispatcher.lock"
    winner_handle, winner_state = _acquire_singleton_lock(lock_path)
    loser_handle, loser_state = _acquire_singleton_lock(lock_path)
    try:
        assert winner_state == "held"
        assert loser_state == "contended"

        loser_adapter = RecordingAdapter()
        loser_runner = _make_runner(loser_adapter)
        loser_runner._kanban_dispatcher_lock_handle = loser_handle
        asyncio.run(_run_one_notifier_tick(monkeypatch, loser_runner))
        assert loser_adapter.sent == []
        assert len(_unseen_terminal_events_for(task_id, "legacy-chat")) == 1

        winner_adapter = RecordingAdapter()
        winner_runner = _make_runner(winner_adapter)
        winner_runner._kanban_dispatcher_lock_handle = winner_handle
        asyncio.run(_run_one_notifier_tick(monkeypatch, winner_runner))
        assert [item["chat_id"] for item in winner_adapter.sent] == ["legacy-chat"]
        assert task_id in winner_adapter.sent[0]["text"]
    finally:
        _release_singleton_lock(loser_handle)
        _release_singleton_lock(winner_handle)


class FailingAdapter:
    """Adapter whose send() always raises, simulating a transient send error."""

    def __init__(self):
        self.attempts = 0

    async def send(self, chat_id, text, metadata=None):
        self.attempts += 1
        raise RuntimeError("simulated send failure")


class ReportedFailureAdapter:
    """Adapter that REPORTS failure via SendResult(success=False) instead of
    raising — the exact contract the Telegram adapter uses for 'Not connected'
    and degraded-send paths."""

    def __init__(self):
        self.attempts = 0

    async def send(self, chat_id, text, metadata=None):
        self.attempts += 1
        from gateway.platforms.base import SendResult
        return SendResult(success=False, error="Not connected")


def test_notifier_redelivers_same_kind_on_dispatch_cycle(tmp_path, monkeypatch):
    """A retry cycle (crashed → reclaimed → crashed) notifies the user twice.

    Before #21398 the notifier auto-unsubscribed on any terminal event kind
    (gave_up / crashed / timed_out), so the second crash in a respawn cycle
    silently dropped — the subscription was already gone. This test pins the
    new contract: subscription survives non-final terminal events; the
    cursor handles dedup.

    Two crashes ten seconds apart on the same task — both should land on
    the adapter.
    """
    db_path = tmp_path / "redeliver-cycle.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()

    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="cycle test", assignee="worker")
        kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1")
        # First crash — fired by the dispatcher when the worker PID dies.
        kb._append_event(conn, tid, kind="crashed")
    finally:
        conn.close()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    # First crash delivered.
    assert len(adapter.sent) == 1
    assert "stopped unexpectedly" in adapter.sent[0]["text"].lower()

    # Subscription survives — the cursor advanced past event #1, but the
    # row is still there.
    conn = kbc.connect()
    try:
        subs = kbn.list_notify_subs(conn, tid)
        assert len(subs) == 1, (
            "Subscription must survive a crashed event so a respawn-cycle "
            "second crash also notifies the user (issue #21398)."
        )

        # Second crash — same task, same dispatcher (or a respawn). Append
        # another event to simulate the dispatcher firing crashed a second
        # time during retry.
        kb._append_event(conn, tid, kind="crashed")
    finally:
        conn.close()

    # New tick: the second event has a fresh id past the cursor advance,
    # so it gets claimed and delivered.
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 2, (
        f"Second crashed event should also notify; got {len(adapter.sent)} "
        f"deliveries (texts: {[d['text'] for d in adapter.sent]})"
    )
    assert "stopped unexpectedly" in adapter.sent[1]["text"].lower()


def test_notifier_subscription_survives_done_reopen_until_archive(
    tmp_path, monkeypatch,
):
    """Done is reversible; archive alone ends notification ownership."""
    db_path = tmp_path / "done-reopen-archive.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()

    conn = kbc.connect()
    try:
        tid = kb.create_task(
            conn,
            title="review continuation",
            assignee="worker",
            session_id="origin-session",
        )
        kbn.add_notify_sub(
            conn,
            task_id=tid,
            platform="telegram",
            chat_id="origin-chat",
            thread_id="origin-thread",
            user_id="origin-user",
            chat_type="group",
            notifier_profile="reviewer",
            delivery_mode="notify+wake",
        )
        assert kb.complete_task(conn, tid, summary="first completion")
    finally:
        conn.close()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    runner._active_profile_name = lambda: "reviewer"
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1
    assert len(adapter.handled) == 1
    assert adapter.sent[0]["chat_id"] == "origin-chat"
    assert adapter.sent[0]["metadata"]["thread_id"] == "origin-thread"
    assert adapter.handled[0].source.thread_id == "origin-thread"
    assert adapter.handled[0].source.profile == "reviewer"

    conn = kbc.connect()
    try:
        subs = kbn.list_notify_subs(conn, tid)
        assert len(subs) == 1, "completion must retain the origin subscription"
        first_cursor = subs[0]["last_event_id"]
    finally:
        conn.close()

    # A quiet tick proves the completed event cannot replay after its cursor
    # was advanced, even though the subscription now remains present.
    runner = _make_runner(adapter)
    runner._active_profile_name = lambda: "reviewer"
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))
    assert len(adapter.sent) == 1
    assert len(adapter.handled) == 1

    conn = kbc.connect()
    try:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
            kb._append_event(conn, tid, "status", {"status": "ready"})
        assert kb.complete_task(conn, tid, summary="corrected completion")
    finally:
        conn.close()

    runner = _make_runner(adapter)
    runner._active_profile_name = lambda: "reviewer"
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    # The reopen status and second completion each deliver once, while only
    # completion wakes the exact original session/thread.
    assert len(adapter.sent) == 3
    assert len(adapter.handled) == 2
    assert all(item["chat_id"] == "origin-chat" for item in adapter.sent)
    assert adapter.handled[-1].source.thread_id == "origin-thread"
    assert adapter.handled[-1].source.profile == "reviewer"

    conn = kbc.connect()
    try:
        subs = kbn.list_notify_subs(conn, tid)
        assert len(subs) == 1
        assert subs[0]["last_event_id"] > first_cursor
        assert kb.archive_task(conn, tid)
    finally:
        conn.close()

    runner = _make_runner(adapter)
    runner._active_profile_name = lambda: "reviewer"
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    # Archive itself is intentionally silent, but consumes its event and
    # removes the subscription so no later historical event can replay.
    assert len(adapter.sent) == 3
    assert len(adapter.handled) == 2
    conn = kbc.connect()
    try:
        assert kbn.list_notify_subs(conn, tid) == []
    finally:
        conn.close()


def test_notifier_wakeup_uses_subscription_chat_type(tmp_path, monkeypatch):
    db_path = tmp_path / "chat-type-wakeup.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()

    conn = kbc.connect()
    try:
        tid = kb.create_task(
            conn,
            title="dm requester",
            assignee="worker",
            session_id="origin-session",
        )
        kbn.add_notify_sub(
            conn,
            task_id=tid,
            platform="telegram",
            chat_id="chat-dm",
            chat_type="dm",
            delivery_mode="notify+wake",
        )
        kb.complete_task(conn, tid, summary="done")
    finally:
        conn.close()

    adapter = RecordingAdapter()
    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(adapter)))

    assert len(adapter.sent) == 1
    assert len(adapter.handled) == 1
    assert adapter.handled[0].source.chat_type == "dm"

    # The wake must resume the creator's real DM session key — the whole bug
    # was that a hardcoded chat_type="group" made build_session_key() produce
    # a group-scoped key (a NEW session) instead of the ":dm:<chat_id>" shape
    # the original conversation runs under (#56580 / #68874).
    from gateway.session import build_session_key

    wake_key = build_session_key(adapter.handled[0].source)
    assert wake_key == "agent:main:telegram:dm:chat-dm"
    assert ":group:" not in wake_key


def _unseen_terminal_events_for(tid, chat_id):
    conn = kbc.connect()
    try:
        _, events = kbn.unseen_events_for_sub(
            conn,
            task_id=tid,
            platform="telegram",
            chat_id=chat_id,
            kinds=["completed", "blocked", "gave_up", "crashed", "timed_out"],
        )
        return events
    finally:
        conn.close()


def test_kanban_notifier_isolates_per_subscription_failure(tmp_path, monkeypatch):
    """One bad subscription must not block delivery for all others.

    Regression for #59269: when claim_unseen_events_for_sub raises for one
    subscription, the entire notifier tick used to abort — silently blocking
    delivery for every other subscription.
    """
    db_path = tmp_path / "isolation.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()

    # Create two tasks with subscriptions and complete both. The BAD task is
    # created first: list_notify_subs() has no ORDER BY, so SQLite's natural
    # scan returns insertion order — the failing subscription must be
    # processed BEFORE the good one or this test passes even without the
    # per-subscription isolation (the good delivery happens before the tick
    # aborts). A deterministic-order shim below removes the reliance on the
    # scan order entirely.
    conn = kbc.connect()
    try:
        tid_bad = kb.create_task(conn, title="bad task", assignee="worker")
        kbn.add_notify_sub(conn, task_id=tid_bad, platform="telegram", chat_id="chat-bad")
        kb.complete_task(conn, tid_bad, summary="done")

        tid_good = kb.create_task(conn, title="good task", assignee="worker")
        kbn.add_notify_sub(conn, task_id=tid_good, platform="telegram", chat_id="chat-good")
        kb.complete_task(conn, tid_good, summary="done")
    finally:
        conn.close()

    original_claim = kbn.claim_unseen_events_for_sub

    def selective_claim(conn, task_id, **kwargs):
        if task_id == tid_bad:
            raise RuntimeError("simulated DB corruption for bad task")
        return original_claim(conn, task_id=task_id, **kwargs)

    monkeypatch.setattr(kbn, "claim_unseen_events_for_sub", selective_claim)

    # Force the failing subscription to be iterated FIRST regardless of the
    # unordered SELECT's scan order.
    original_list = kbn.list_notify_subs

    def bad_first(conn, task_id=None, **kwargs):
        subs = original_list(conn, task_id, **kwargs)
        return sorted(subs, key=lambda s: 0 if s["task_id"] == tid_bad else 1)

    monkeypatch.setattr(kbn, "list_notify_subs", bad_first)

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    # The good task must still be delivered despite the bad task failing.
    assert len(adapter.sent) == 1
    assert tid_good in adapter.sent[0]["text"]


def test_notifier_delivers_block_loop_detected_triage_ping(tmp_path, monkeypatch):
    """A `block_loop_detected` event must reach the subscriber as a triage ping.

    Regression for the silent-triage gap (PR #62712): kanban_db routes a task
    to `triage` after BLOCK_RECURRENCE_LIMIT re-blocks for the same cause and
    emits ONLY a `block_loop_detected` event — no `blocked`/`status` event.
    Before `block_loop_detected` joined TERMINAL_KINDS with its own message
    branch, that one transition (the whole point of which is to force human
    attention) produced zero notification and the task stalled in triage
    silently.
    """
    db_path = tmp_path / "block-loop.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    kb.init_db()

    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="loops forever", assignee="worker")
        kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1")
        kb._append_event(
            conn, tid, "block_loop_detected",
            {"reason": "needs credentials", "kind": "needs_input",
             "recurrences": 2, "limit": kb.BLOCK_RECURRENCE_LIMIT},
        )
    finally:
        conn.close()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)

    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1, "block_loop_detected must produce a notification"
    text = adapter.sent[0]["text"]
    assert tid in text
    assert "needs credentials" in text
    # Cursor advanced: the event is claimed and not re-delivered.
    conn = kbc.connect()
    try:
        _, remaining = kbn.unseen_events_for_sub(
            conn, task_id=tid, platform="telegram", chat_id="chat-1",
            kinds=["block_loop_detected"],
        )
    finally:
        conn.close()
    assert remaining == []


# ---------------------------------------------------------------------------
# #111125 — a repeated-block circuit breaker establishes that orchestration
# attention is needed, NOT that a human decision exists. The formatter must
# use neutral wording unless the block was typed as a genuine owner-input
# request (`needs_input`, the only kind that carries a concrete question).
# ---------------------------------------------------------------------------


class _StubEvent:
    def __init__(self, payload):
        self.payload = payload


class _StubNotif:
    head = "H123"


def _fmt_block_loop(payload):
    from gateway.kanban_watchers_notifier import _EVENT_FORMATTERS

    msg, _, _ = _EVENT_FORMATTERS["block_loop_detected"](_StubEvent(payload), _StubNotif())
    return msg


def test_block_loop_technical_kind_uses_neutral_orchestration_wording():
    """A repeated technical block (transient/capability/untyped) routed to
    triage is an orchestration handoff with no question for the owner, so the
    ping must not claim a human decision (#111125)."""
    payload = {"reason": "waiting on upstream", "kind": "transient", "recurrences": 2}
    msg = _fmt_block_loop(payload)
    assert "for orchestration attention" in msg
    assert "human decision" not in msg
    # Circuit-breaker visibility is preserved.
    assert "TRIAGE" in msg
    assert "waiting on upstream" in msg


def test_block_loop_owner_input_keeps_decision_wording():
    """A `needs_input` block carries a concrete question for the owner, so the
    owner-decision wording is correct and must be retained (#111125)."""
    payload = {
        "reason": "Which API key should this use?",
        "kind": "needs_input",
        "recurrences": 2,
        "limit": kb.BLOCK_RECURRENCE_LIMIT,
    }
    msg = _fmt_block_loop(payload)
    assert "needs a human decision" in msg
    assert "for orchestration attention" not in msg
    assert "Which API key should this use?" in msg


# ---------------------------------------------------------------------------
# Handoffs that hand a decision back to the origin must wake it, not only ping
# it: `review_requested` (implementation done, waiting for a reviewer) and
# `block_loop_detected` (routed to triage) are terminal kinds just like
# `blocked`.
# ---------------------------------------------------------------------------


def _wake_text(adapter):
    """Text of the single synthetic wake turn injected into the adapter."""
    assert len(adapter.handled) == 1, (
        f"expected exactly one wake turn, got {len(adapter.handled)}"
    )
    return getattr(adapter.handled[0], "text", "") or ""


def _review_handoff_task(
    *,
    delivery_mode="notify+wake",
    summary="PR ready: https://example.invalid/pr/7\nfull details below",
):
    conn = kbc.connect()
    try:
        tid = kb.create_task(
            conn,
            title="implement the thing",
            assignee="worker",
            session_id="agent:main:telegram:dm:chat-1",
        )
        kbn.add_notify_sub(
            conn,
            task_id=tid,
            platform="telegram",
            chat_id="chat-1",
            chat_type="dm",
            delivery_mode=delivery_mode,
        )
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        assert kb.request_review(
            conn, tid, summary=summary, expected_run_id=run_id,
        ) is True
        return tid
    finally:
        conn.close()


def test_review_requested_wakes_the_origin_session(tmp_path, monkeypatch):
    """A review handoff wakes the origin and carries the worker's summary."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "review-wake.db"))
    kb.init_db()
    tid = _review_handoff_task()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1, "the passive review ping is unchanged"

    wake = _wake_text(adapter)
    assert tid in wake
    assert "PR ready: https://example.invalid/pr/7" in wake, (
        "the worker's handoff must ride the wake turn like it does for "
        "`completed`, otherwise the woken reviewer has to re-read the board"
    )
    assert "full details below" in wake, "the whole handoff, not its first line"


def test_wake_carries_the_full_handoff_while_the_ping_keeps_a_preview(tmp_path, monkeypatch):
    """The completed event stores only the summary's first line; the woken creator gets the whole
    handoff from the run, and the chat ping stays a one-line preview."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "full-wake.db"))
    kb.init_db()
    first = "Shipped the migration: " + "x" * 300
    summary = f"{first}\nVerified on staging.\nFollow-up: rotate the old index."
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="migrate", assignee="worker",
                             session_id="agent:main:telegram:dm:chat-1")
        kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1",
                           chat_type="dm", delivery_mode="notify+wake")
        kb.claim_task(conn, tid)
        kb.complete_task(conn, tid, summary=summary)
    finally:
        conn.close()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert summary in _wake_text(adapter)
    assert len(adapter.sent) == 1
    ping = adapter.sent[0]["text"]
    assert first[:200] in ping and first[:201] not in ping and "Verified on staging" not in ping


def test_a_huge_handoff_is_capped_after_the_guidance(tmp_path, monkeypatch):
    """A wake carries at most WAKE_HANDOFF_LIMIT characters of handoff, points at the board for
    the rest, and keeps its guidance ahead of the handoff so no body cap can cut it."""
    from gateway.kanban_watchers_notifier import WAKE_HANDOFF_LIMIT
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "huge-wake.db"))
    kb.init_db()
    summary = "head line\n" + "y" * (WAKE_HANDOFF_LIMIT + 5000) + "TAIL"
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="huge", assignee="worker", session_id="agent:main:telegram:dm:chat-1")
        kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1",
                           chat_type="dm", delivery_mode="notify+wake")
        kb.claim_task(conn, tid)
        kb.complete_task(conn, tid, summary=summary)
    finally:
        conn.close()

    adapter = RecordingAdapter()
    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(adapter)))

    wake = _wake_text(adapter)
    assert summary[:WAKE_HANDOFF_LIMIT] in wake and "TAIL" not in wake
    assert f"hermes kanban show {tid}" in wake
    assert wake.index("not a request to decompose") < wake.index("head line")
    assert len(wake) < WAKE_HANDOFF_LIMIT + 2000


def test_block_loop_detected_wakes_the_origin_session(tmp_path, monkeypatch):
    """A triage escalation wakes the origin so a decision gets made."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "triage-wake.db"))
    kb.init_db()

    conn = kbc.connect()
    try:
        tid = kb.create_task(
            conn,
            title="loops forever",
            assignee="worker",
            session_id="agent:main:telegram:dm:chat-1",
        )
        kbn.add_notify_sub(
            conn,
            task_id=tid,
            platform="telegram",
            chat_id="chat-1",
            chat_type="dm",
            delivery_mode="notify+wake",
        )
        kb._append_event(
            conn, tid, "block_loop_detected",
            {"reason": "needs credentials", "kind": "needs_input",
             "recurrences": 2, "limit": kb.BLOCK_RECURRENCE_LIMIT},
        )
    finally:
        conn.close()

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1
    assert tid in _wake_text(adapter)


def test_review_requested_does_not_wake_a_notify_only_subscription(
    tmp_path, monkeypatch,
):
    """delivery_mode still decides whether a wake-worthy kind wakes at all."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "review-notify.db"))
    kb.init_db()
    _review_handoff_task(delivery_mode="notify")

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1
    assert adapter.handled == [], (
        "notify-only subscriptions must not be woken by a review handoff"
    )


def _crashed_subscription(infrastructure):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="crash alert", assignee="worker")
        kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1")
        with conn:
            kb._append_event(conn, tid, "crashed", {"error": "lost", **({"infrastructure": True} if infrastructure else {})})
        return tid
    finally:
        conn.close()


def test_kanban_notifier_skips_infrastructure_loss_but_reports_crash(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "infra.db"))
    kb.init_db()
    _crashed_subscription(infrastructure=True)
    adapter = RecordingAdapter()
    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(adapter)))
    assert adapter.sent == []
    _crashed_subscription(infrastructure=False)
    adapter = RecordingAdapter()
    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(adapter)))
    assert len(adapter.sent) == 1


# --- #8132: a verified result reaches the owner while review is still pending ---

VERIFIED = "Installed in all 3 clients and verified by fresh probes. Review and merge still pending."


def _parked_task(delivery_mode="wake"):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="ship the thing", assignee="worker",
                             session_id="agent:main:telegram:dm:chat-1")
        kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1",
                           chat_type="dm", delivery_mode=delivery_mode)
        return tid
    finally:
        conn.close()


def _park(tid, *, result=None, reason="Await review of https://example.invalid/pr/7 receipt /Users/x/r.json"):
    conn = kbc.connect()
    try:
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        assert kb.schedule_task(conn, tid, reason=reason, expected_run_id=run_id,
                                until="2999-01-01T00:00:00+00:00", result=result)
        # The dispatcher wakes the park; model that without waiting for the deadline.
        kb.unblock_task(conn, tid)
    finally:
        conn.close()


def _tick(monkeypatch):
    adapter = RecordingAdapter()
    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(adapter)))
    return adapter


def test_park_with_a_verified_result_wakes_the_owner_once(tmp_path, monkeypatch):
    """Regression for t_a594da27: install verified, then reviewer retries parked for hours."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "scheduled-result.db"))
    kb.init_db()
    tid = _parked_task()

    _park(tid, result=VERIFIED)
    wake = _wake_text(_tick(monkeypatch))
    assert tid in wake and VERIFIED in wake
    assert "not done" in wake, "a pending review must not read as completion"
    assert "/Users/x" not in wake, "the park reason is continuation context, never delivered"

    # Idle retries: plain parks and parks repeating the same result stay silent.
    _park(tid)
    _park(tid, result=VERIFIED)
    _park(tid, result="  " + VERIFIED.replace(" ", "  ") + " ")
    assert _tick(monkeypatch).handled == []


def test_plain_park_stays_silent(tmp_path, monkeypatch):
    """Ordinary no-op control: parking for CI or review with nothing verified wakes nobody."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "scheduled-plain.db"))
    kb.init_db()
    tid = _parked_task(delivery_mode="notify+wake")
    _park(tid)
    adapter = _tick(monkeypatch)
    assert adapter.handled == [] and adapter.sent == []
    conn = kbc.connect()
    try:
        assert _unseen_terminal_events(tid) == []
        _cursor, events = kbn.unseen_events_for_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1")
        assert not [e for e in events if e.kind == "scheduled"], "the silent park is still claimed"
    finally:
        conn.close()


def test_changed_result_is_reported_again(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "scheduled-changed.db"))
    kb.init_db()
    tid = _parked_task()
    _park(tid, result=VERIFIED)
    _tick(monkeypatch)
    _park(tid, result="Merged; reinstall verified. Nothing pending.")
    assert "Merged; reinstall verified" in _wake_text(_tick(monkeypatch))
    # Switching back to the earlier result is a change too.
    _park(tid, result=VERIFIED)
    assert VERIFIED in _wake_text(_tick(monkeypatch))


def test_completion_after_a_reported_result_tells_the_owner_it_was_already_sent(tmp_path, monkeypatch):
    """A later unchanged completion must not make the topic repeat the result."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "scheduled-complete.db"))
    kb.init_db()
    tid = _parked_task()
    _park(tid, result=VERIFIED)
    _tick(monkeypatch)
    conn = kbc.connect()
    try:
        kb.claim_task(conn, tid)
        kb.complete_task(conn, tid, summary="Merged and installed.")
    finally:
        conn.close()
    wake = _wake_text(_tick(monkeypatch))
    assert "already sent" in wake and VERIFIED in wake and "NO_REPLY" in wake


def test_completion_without_a_reported_result_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "scheduled-none.db"))
    kb.init_db()
    tid = _parked_task()
    _park(tid)
    conn = kbc.connect()
    try:
        kb.claim_task(conn, tid)
        kb.complete_task(conn, tid, summary="Merged and installed.")
    finally:
        conn.close()
    assert "already sent" not in _wake_text(_tick(monkeypatch))


def _complete(tid, summary):
    conn = kbc.connect()
    try:
        kb.claim_task(conn, tid)
        kb.complete_task(conn, tid, summary=summary)
    finally:
        conn.close()


def test_new_owner_after_a_split_gets_the_result_on_the_next_park(tmp_path, monkeypatch):
    """Delivery evidence is per destination: a topic that subscribed after the first delivery
    still receives the result on the next park, and is not told it already has it."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "scheduled-split.db"))
    kb.init_db()
    tid = _parked_task()
    _park(tid, result=VERIFIED)
    assert VERIFIED in _wake_text(_tick(monkeypatch))

    conn = kbc.connect()
    try:
        kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-2",
                           chat_type="dm", delivery_mode="notify")
    finally:
        conn.close()
    _park(tid, result=VERIFIED)
    adapter = _tick(monkeypatch)
    assert adapter.handled == [], "the topic that already has it stays quiet"
    assert [m["chat_id"] for m in adapter.sent] == ["chat-2"] and VERIFIED in adapter.sent[0]["text"]

    _complete(tid, VERIFIED)
    adapter = _tick(monkeypatch)
    pings = {m["chat_id"]: m["text"] for m in adapter.sent}
    assert VERIFIED not in pings["chat-2"], "chat-2 already got it too"


def test_passive_completion_does_not_repost_an_already_sent_result(tmp_path, monkeypatch):
    """notify+wake: the completion ping keeps its status line but drops a repeated preview."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "scheduled-passive.db"))
    kb.init_db()
    tid = _parked_task(delivery_mode="notify+wake")
    _park(tid, result=VERIFIED)
    adapter = _tick(monkeypatch)
    assert len(adapter.sent) == 1 and VERIFIED in adapter.sent[0]["text"]

    _complete(tid, VERIFIED)
    adapter = _tick(monkeypatch)
    assert len(adapter.sent) == 1 and tid in adapter.sent[0]["text"]
    assert VERIFIED not in adapter.sent[0]["text"]
    assert "already sent" in _wake_text(adapter)


def test_passive_completion_with_a_new_summary_still_shows_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "scheduled-passive-new.db"))
    kb.init_db()
    tid = _parked_task(delivery_mode="notify")
    _park(tid, result=VERIFIED)
    _tick(monkeypatch)
    _complete(tid, "Merged as abc123 and installed.")
    adapter = _tick(monkeypatch)
    assert "Merged as abc123" in adapter.sent[0]["text"]


def test_one_tick_spanning_a_result_park_and_completion_keeps_both(tmp_path, monkeypatch):
    """Catch-up after downtime: the latest status wins, and the unsent result is not lost."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "scheduled-coalesce.db"))
    kb.init_db()
    tid = _parked_task()
    _park(tid, result=VERIFIED)
    _complete(tid, "Merged.")
    wake = _wake_text(_tick(monkeypatch))
    assert VERIFIED in wake and "Merged." in wake
    assert "completed" in wake and "not done" not in wake
    assert "already sent" not in wake

    # The result now counts as delivered to this topic.
    conn = kbc.connect()
    try:
        sub = kbn.list_notify_subs(conn, tid)[0]
        assert sub["last_result_event_id"] > 0
    finally:
        conn.close()


PROOF_RESULT = "Installation verified in all 3 clients.\nProof: https://example.invalid/report/42"


def test_coalesced_claim_pings_done_once_with_the_result(tmp_path, monkeypatch):
    """notify and notify+wake: a result park superseded by completion in one claim sends one
    "done" ping carrying the result, never a stale "not done yet" ping beside it."""
    for mode in ("notify", "notify+wake"):
        monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / f"coalesce-passive-{mode}.db"))
        kb.init_db()
        tid = _parked_task(delivery_mode=mode)
        _park(tid, result=VERIFIED)
        _complete(tid, "Merged.")
        adapter = _tick(monkeypatch)
        assert len(adapter.sent) == 1, mode
        ping = adapter.sent[0]["text"]
        assert "not done yet" not in ping and VERIFIED[:80] in ping and "Merged." in ping
        if mode == "notify+wake":
            wake = _wake_text(adapter)
            assert "not yet sent to this topic" not in wake, "the ping already carried it"
            assert "not done" not in wake and "already sent" not in wake
        else:
            assert adapter.handled == []


def test_coalesced_wake_keeps_every_line_of_the_result(tmp_path, monkeypatch):
    """Wake-only: the proof link on a later line of the superseded result reaches the owner."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "coalesce-multiline.db"))
    kb.init_db()
    tid = _parked_task()
    _park(tid, result=PROOF_RESULT)
    _complete(tid, "Merged.")
    wake = _wake_text(_tick(monkeypatch))
    assert "https://example.invalid/report/42" in wake and "Merged." in wake
    # Settled as delivered to this topic, so a later repeat of it stays quiet.
    conn = kbc.connect()
    try:
        assert kbn.list_notify_subs(conn, tid)[0]["last_result_event_id"] > 0
    finally:
        conn.close()


def test_coalesced_claim_reports_only_the_newest_status(tmp_path, monkeypatch):
    """scheduled -> review_requested -> completed in one claim reads as completed alone."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "coalesce-chain.db"))
    kb.init_db()
    tid = _parked_task(delivery_mode="notify+wake")
    _park(tid, result=VERIFIED)
    conn = kbc.connect()
    try:
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        assert kb.request_review(conn, tid, summary="PR ready.", expected_run_id=run_id) is True
    finally:
        conn.close()
    _complete(tid, "Approved and merged.")
    adapter = _tick(monkeypatch)
    assert len(adapter.sent) == 1 and "ready for review" not in adapter.sent[0]["text"]
    wake = _wake_text(adapter)
    assert "handed off for review" not in wake and "not done" not in wake
    assert "Approved and merged." in wake and VERIFIED in wake


def test_latest_status_keeps_a_park_after_an_earlier_completion():
    """A reopened card that parks after an earlier completion reads as not done, not both."""
    from types import SimpleNamespace as NS
    from gateway.kanban_watchers_notifier import _latest_status
    done = NS(id=1, kind="completed", payload={"summary": "old"})
    diag = NS(id=2, kind="crashed", payload={})
    park = NS(id=3, kind="scheduled", payload={"result": VERIFIED})
    status = _latest_status([done, diag, park])
    assert status.events == [diag, park] and status.carried is None
    status = _latest_status([park, diag, done])
    assert status.events == [diag, done] and status.carried is park


def _review_then_reopen(tid, summary="PR ready.", metadata=None):
    conn = kbc.connect()
    try:
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        assert kb.request_review(conn, tid, summary=summary, metadata=metadata, expected_run_id=run_id) is True
        assert kb.reopen_review_task(conn, tid) is True
    finally:
        conn.close()


def test_repeated_result_park_after_a_reopened_review_reads_as_parked(tmp_path, monkeypatch):
    """Status is chosen in event order before a repeated result is silenced: the card is parked
    again, so the topic is never told it is ready for review."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "reopen-repeat.db"))
    kb.init_db()
    tid = _parked_task(delivery_mode="notify+wake")
    _park(tid, result=VERIFIED)
    _review_then_reopen(tid)
    _park(tid, result=VERIFIED)
    adapter = _tick(monkeypatch)
    assert len(adapter.sent) == 1 and "ready for review" not in adapter.sent[0]["text"]
    assert "not done yet" in adapter.sent[0]["text"]
    assert "handed off for review" not in _wake_text(adapter)

    # Same chain when the result was delivered on an earlier tick: nothing new, so silence.
    _review_then_reopen(tid)
    _park(tid, result=VERIFIED)
    adapter = _tick(monkeypatch)
    assert adapter.sent == [] and adapter.handled == []


def test_wake_rejected_then_completion_does_not_repost_the_result(tmp_path, monkeypatch):
    """notify+wake: the park's ping went out but its wake was refused. The retry, now coalesced with
    a completion, still wakes with the whole result but does not ping it a second time."""
    from gateway.wake import WakeNotAccepted
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "wake-reject.db"))
    kb.init_db()
    tid = _parked_task(delivery_mode="notify+wake")
    _park(tid, result=PROOF_RESULT)

    class RefusingAdapter(RecordingAdapter):
        async def handle_message(self, event):
            raise WakeNotAccepted("queue full")

    refusing = RefusingAdapter()
    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(refusing)))
    assert len(refusing.sent) == 1 and "Installation verified" in refusing.sent[0]["text"]

    _complete(tid, "Merged.")
    adapter = _tick(monkeypatch)
    assert len(adapter.sent) == 1 and "Installation verified" not in adapter.sent[0]["text"]
    assert "Merged." in adapter.sent[0]["text"]
    wake = _wake_text(adapter)
    assert "https://example.invalid/report/42" in wake and "Merged." in wake
    conn = kbc.connect()
    try:
        assert kbn.list_notify_subs(conn, tid)[0]["last_result_event_id"] > 0
    finally:
        conn.close()


def test_superseded_review_artifacts_ride_the_completion(tmp_path, monkeypatch):
    """A review handoff staging files, approved before the notifier polls, still uploads them."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "review-artifacts.db"))
    kb.init_db()
    report = tmp_path / "report.pdf"
    report.write_bytes(b"%PDF-1.4\n")
    tid = _parked_task(delivery_mode="notify")
    conn = kbc.connect()
    try:
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        assert kb.request_review(conn, tid, summary="Report ready.", expected_run_id=run_id,
                                 metadata={"artifacts": [str(report)]}) is True
    finally:
        conn.close()
    _complete(tid, "Approved.")

    uploads = []

    class ArtifactAdapter(RecordingAdapter):
        def extract_local_files(self, text):
            return [], text

        async def send_document(self, chat_id, file_path, metadata=None):
            uploads.append(os.path.basename(file_path))

    adapter = ArtifactAdapter()
    monkeypatch.setattr("gateway.platforms.base.BasePlatformAdapter.filter_local_delivery_paths",
                        staticmethod(lambda paths: paths))
    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(adapter)))
    assert len(adapter.sent) == 1 and "ready for review" not in adapter.sent[0]["text"]
    assert uploads == ["report.pdf"]


class _RefusingAdapter(RecordingAdapter):
    async def handle_message(self, event):
        from gateway.wake import WakeNotAccepted
        raise WakeNotAccepted("queue full")


def test_wake_rejected_then_same_result_repark_does_not_repost_it(tmp_path, monkeypatch):
    """notify+wake: the park's ping went out, its wake was refused, and an idle re-park of the
    same result arrived before the retry. The retry wakes with the result but pings nothing."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "wake-reject-repark.db"))
    kb.init_db()
    tid = _parked_task(delivery_mode="notify+wake")
    _park(tid, result=PROOF_RESULT)
    refusing = _RefusingAdapter()
    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(refusing)))
    assert len(refusing.sent) == 1

    _park(tid, result=PROOF_RESULT)
    adapter = _tick(monkeypatch)
    assert adapter.sent == [], "the topic already has this result"
    assert "https://example.invalid/report/42" in _wake_text(adapter)
    conn = kbc.connect()
    try:
        assert kbn.list_notify_subs(conn, tid)[0]["last_result_event_id"] > 0
    finally:
        conn.close()
    _park(tid, result=PROOF_RESULT)
    assert _tick(monkeypatch).handled == []


def test_plain_repark_after_a_reopened_review_reads_as_parked(tmp_path, monkeypatch):
    """A plain park is status evidence: a card that left review and parked again is never
    reported as ready for review, and stays quiet when its result was already sent."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "reopen-plain.db"))
    kb.init_db()
    tid = _parked_task(delivery_mode="notify+wake")
    _park(tid, result=VERIFIED)
    _review_then_reopen(tid)
    _park(tid)
    adapter = _tick(monkeypatch)
    assert len(adapter.sent) == 1 and "ready for review" not in adapter.sent[0]["text"]
    assert VERIFIED[:80] in adapter.sent[0]["text"]
    assert "handed off for review" not in _wake_text(adapter)

    _review_then_reopen(tid)
    _park(tid)
    adapter = _tick(monkeypatch)
    assert adapter.sent == [] and adapter.handled == []


def test_unrelated_ping_does_not_count_as_showing_a_carried_result(tmp_path, monkeypatch):
    """notify: scheduled(R), crash, completed in one claim. The crash ping goes out but the
    completion ping fails; the retry still carries R, since no ping showed it yet."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "carried-crash.db"))
    kb.init_db()
    tid = _parked_task(delivery_mode="notify")
    _park(tid, result=VERIFIED)
    conn = kbc.connect()
    try:
        with conn:
            kb._append_event(conn, tid, "crashed", {"error": "lost"})
    finally:
        conn.close()
    _complete(tid, "Merged.")

    class CompletionFails(RecordingAdapter):
        async def send(self, chat_id, text, metadata=None):
            if "Merged." in text:
                raise RuntimeError("simulated send failure")
            await super().send(chat_id, text, metadata)

    first = CompletionFails()
    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(first)))
    assert len(first.sent) == 1 and "Merged." not in first.sent[0]["text"]

    adapter = _tick(monkeypatch)
    assert len(adapter.sent) == 1
    assert "Merged." in adapter.sent[0]["text"] and VERIFIED[:80] in adapter.sent[0]["text"]
