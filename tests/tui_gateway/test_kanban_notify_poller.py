"""Tests for the TUI-side kanban notification poller (issue #59890).

``kanban_create`` auto-subscribes TUI/desktop sessions with
``platform="tui"`` / ``chat_id=HERMES_SESSION_KEY``, but no component ever
read those rows back: the gateway notifier skips them (no "tui" messaging
adapter) and the TUI notification poller only watched process completions.
``last_event_id`` stayed 0 forever and no notification was ever delivered.

These tests cover the delivery half that now lives in tui_gateway/server.py:
``_collect_kanban_notifications`` (cursor claim + formatting + archive-only
unsubscribe) and ``_format_kanban_event_text``.
"""

from types import SimpleNamespace

import pytest
from unittest.mock import patch

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn
from tui_gateway.server import (
    _collect_kanban_notifications,
    _format_kanban_event_text,
)

SESSION_KEY = "tui-session-key-1"


def _session(key: str = SESSION_KEY) -> dict:
    return {"session_key": key}


def _create_subscribed_task(*, chat_id: str = SESSION_KEY, platform: str = "tui"):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="notify tui", assignee="worker")
        kbn.add_notify_sub(conn, task_id=tid, platform=platform, chat_id=chat_id)
        return tid
    finally:
        conn.close()


def _complete(tid: str, summary: str = "all done") -> None:
    conn = kbc.connect()
    try:
        kb.complete_task(conn, tid, summary=summary)
    finally:
        conn.close()


def _sub_rows(tid: str) -> list:
    conn = kbc.connect()
    try:
        return kbn.list_notify_subs(conn, task_id=tid)
    finally:
        conn.close()


class TestCollectKanbanNotifications:
    def test_zero_sub_board_is_never_opened_writable(self):
        conn = kbc.connect()
        conn.close()
        kb.create_board("second-board")

        with patch.object(kbc, "connect", wraps=kbc.connect) as spy_connect:
            texts = _collect_kanban_notifications(_session())

        assert texts == []
        spy_connect.assert_not_called()

    def test_done_reopen_notifies_once_per_event_until_archive(self):
        tid = _create_subscribed_task()
        _complete(tid, summary="shipped the fix")

        first = _collect_kanban_notifications(_session())

        assert len(first) == 1
        assert tid in first[0]
        assert "done" in first[0]
        assert "shipped the fix" in first[0]
        rows = _sub_rows(tid)
        assert len(rows) == 1, "done must retain the originating session"
        first_cursor = rows[0]["last_event_id"]

        # The retained subscription must not replay the completed event.
        assert _collect_kanban_notifications(_session()) == []

        conn = kbc.connect()
        try:
            with kb.write_txn(conn):
                conn.execute(
                    "UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,)
                )
                kb._append_event(conn, tid, "status", {"status": "ready"})
            assert kb.complete_task(conn, tid, summary="review corrections")
        finally:
            conn.close()

        reopened = _collect_kanban_notifications(_session())

        assert len(reopened) == 2
        assert "ready" in reopened[0]
        assert "review corrections" in reopened[1]
        rows = _sub_rows(tid)
        assert len(rows) == 1
        assert rows[0]["chat_id"] == SESSION_KEY
        assert rows[0]["last_event_id"] > first_cursor
        assert _collect_kanban_notifications(_session()) == []

        conn = kbc.connect()
        try:
            assert kb.archive_task(conn, tid)
        finally:
            conn.close()

        # Archive is notification-terminal and removes the retained route.
        assert _collect_kanban_notifications(_session()) == []
        assert _sub_rows(tid) == []

    def test_matching_tui_sub_delivers_and_advances_cursor(self):
        tid = _create_subscribed_task()
        pre_cursor = _sub_rows(tid)[0]["last_event_id"]
        conn = kbc.connect()
        try:
            kb.block_task(conn, tid, reason="waiting on review")
        finally:
            conn.close()

        with patch.object(kbc, "connect", wraps=kbc.connect) as spy_connect:
            first = _collect_kanban_notifications(_session())
            second = _collect_kanban_notifications(_session())

        assert len(first) == 1
        assert "blocked" in first[0]
        assert "waiting on review" in first[0]
        assert second == []
        assert spy_connect.called
        # Blocked is not a final status -> subscription stays alive so a
        # respawned task's next terminal event still reaches the user.
        rows = _sub_rows(tid)
        assert len(rows) == 1
        assert rows[0]["last_event_id"] > pre_cursor

    def test_non_tui_subscription_does_not_open_board_writable(self):
        tid = _create_subscribed_task(platform="telegram", chat_id="chat-1")
        # New subs start caught up at creation time (issue #29905); record the
        # pre-completion cursors so we can assert they were never claimed.
        pre_cursor = _sub_rows(tid)[0]["last_event_id"]
        _complete(tid)

        with patch.object(kbc, "connect", wraps=kbc.connect) as spy_connect:
            texts = _collect_kanban_notifications(_session())

        assert texts == []
        spy_connect.assert_not_called()
        rows = _sub_rows(tid)
        assert len(rows) == 1
        assert rows[0]["last_event_id"] == pre_cursor

    def test_other_tui_session_does_not_open_board_writable(self):
        tid = _create_subscribed_task(chat_id="some-other-session")
        pre_cursor = _sub_rows(tid)[0]["last_event_id"]
        _complete(tid)

        with patch.object(kbc, "connect", wraps=kbc.connect) as spy_connect:
            texts = _collect_kanban_notifications(_session())

        assert texts == []
        spy_connect.assert_not_called()
        rows = _sub_rows(tid)
        assert len(rows) == 1
        assert rows[0]["last_event_id"] == pre_cursor

    def test_probe_error_falls_back_to_writable_delivery(self, monkeypatch):
        tid = _create_subscribed_task()
        _complete(tid, summary="fallback delivery")

        def fail_probe(*args, **kwargs):
            raise OSError("probe unavailable")

        monkeypatch.setattr(kbn, "count_notify_subs", fail_probe)
        with patch.object(kbc, "connect", wraps=kbc.connect) as spy_connect:
            texts = _collect_kanban_notifications(_session())

        assert len(texts) == 1
        assert tid in texts[0]
        spy_connect.assert_called_once()

    def test_no_session_key_is_a_noop(self):
        tid = _create_subscribed_task()
        _complete(tid)

        assert _collect_kanban_notifications({"session_key": ""}) == []
        assert _collect_kanban_notifications({"session_key": None}) == []
        assert len(_sub_rows(tid)) == 1

    def test_profile_scoped_session_reads_the_shared_board(self, tmp_path):
        """The kanban board is shared across profiles BY DESIGN (see the
        hermes_cli/kanban_db.py module docstring): ``kanban_home()`` anchors on
        ``get_default_hermes_root()``, which resolves the process env and
        ignores context-local profile overrides. A Desktop session bound to a
        non-launch profile (``session["profile_home"]``) must therefore still
        have its subscription claimed from the one shared board — the poller
        needs no per-profile home binding.
        """
        from hermes_constants import (
            reset_hermes_home_override,
            set_hermes_home_override,
        )

        tid = _create_subscribed_task()
        _complete(tid, summary="cross-profile delivery")

        other_profile_home = tmp_path / "profiles" / "reviewer"
        other_profile_home.mkdir(parents=True)
        session = {
            "session_key": SESSION_KEY,
            "profile_home": str(other_profile_home),
        }
        # Simulate the strictest case: a context-local profile override is
        # active while the poller collects (as a profile-bound RPC would set).
        token = set_hermes_home_override(str(other_profile_home))
        try:
            texts = _collect_kanban_notifications(session)
        finally:
            reset_hermes_home_override(token)

        assert len(texts) == 1
        assert tid in texts[0]
        assert "cross-profile delivery" in texts[0]
        # Completion is reversible, so the shared-board subscription remains
        # owned by this exact Desktop session until the task is archived.
        rows = _sub_rows(tid)
        assert len(rows) == 1
        assert rows[0]["chat_id"] == SESSION_KEY


class TestFormatKanbanEventText:
    SUB = {"task_id": "t_abc123"}
    TASK = SimpleNamespace(title="build the thing", assignee="worker", result=None)

    def test_silent_kinds_return_none(self):
        for kind in ("archived", "unblocked"):
            ev = SimpleNamespace(kind=kind, payload={})
            assert _format_kanban_event_text(self.SUB, self.TASK, ev, "main") is None


    def test_timed_out_with_bad_payload_does_not_raise(self):
        ev = SimpleNamespace(kind="timed_out", payload={"limit_seconds": "not-a-number"})
        text = _format_kanban_event_text(self.SUB, self.TASK, ev, "")
        assert "timed out" in text


class TestNotificationPollerLoopKanbanWiring:
    """Drive a real TUI subscription through ``_notification_poller_loop``.

    Covers the wiring above ``_collect_kanban_notifications``: status.update
    emission, agent-turn dispatch when the session is idle, and the
    busy-session pending buffer that flushes once the session goes idle.
    """

    def _start_poller(self, session: dict, monkeypatch):
        import threading
        from tui_gateway import server

        emits: list = []
        submits: list = []
        monkeypatch.setattr(server, "_KANBAN_POLL_SECONDS", 0.01)
        monkeypatch.setattr(
            server, "_emit", lambda event, sid, payload=None: emits.append((event, payload))
        )
        def accept(rid, sid, sess, text):
            # Model execution is replaced, including its concrete admission receipt.
            server._emit("message.start", sid)
            submits.append(text)
            return True
        monkeypatch.setattr(server, "_run_prompt_submit", accept)
        stop = threading.Event()
        thread = threading.Thread(
            target=server._notification_poller_loop,
            args=(stop, "sid-poller-test", session),
            daemon=True,
        )
        thread.start()
        return stop, thread, emits, submits

    @staticmethod
    def _wait_for(predicate, timeout: float = 5.0) -> bool:
        import time as _time

        deadline = _time.monotonic() + timeout
        while _time.monotonic() < deadline:
            if predicate():
                return True
            _time.sleep(0.02)
        return False

    def _poller_session(self, *, running: bool = False) -> dict:
        import threading

        return {
            "session_key": SESSION_KEY,
            "history_lock": threading.Lock(),
            "running": running,
        }

    def test_idle_session_gets_status_update_and_agent_turn(self, monkeypatch):
        tid = _create_subscribed_task()
        _complete(tid, summary="poller e2e done")
        session = self._poller_session(running=False)

        stop, thread, emits, submits = self._start_poller(session, monkeypatch)
        try:
            assert self._wait_for(lambda: submits), "agent turn was never dispatched"
        finally:
            stop.set()
            thread.join(timeout=5)

        status_texts = [p["text"] for e, p in emits if e == "status.update" and p]
        assert any(tid in t for t in status_texts), status_texts
        assert any(e == "message.start" for e, _ in emits)
        assert any(tid in text for text in submits), submits
        assert session["running"] is True  # poller claimed the turn
        assert not session.get("_kanban_pending")

    def test_busy_session_buffers_then_flushes_when_idle(self, monkeypatch):
        tid = _create_subscribed_task()
        _complete(tid, summary="buffered while busy")
        session = self._poller_session(running=True)

        stop, thread, emits, submits = self._start_poller(session, monkeypatch)
        try:
            # Busy: the status line appears and the event is buffered, but no
            # agent turn is dispatched while another turn is running.
            assert self._wait_for(
                lambda: any(e == "status.update" for e, _ in emits)
                and session.get("_kanban_pending")
            )
            assert not submits

            with session["history_lock"]:
                session["running"] = False

            assert self._wait_for(lambda: submits), "pending batch never flushed"
        finally:
            stop.set()
            thread.join(timeout=5)

        assert any(tid in text for text in submits), submits
        assert session["_kanban_pending"] == []
        assert session["running"] is True


class TestWakeOnlyTuiSubscriptions:
    """A wake-only ("wake") subscription still runs the agent turn but shows no status line in the
    TUI (review of #1469: the TUI poller ignored delivery_mode)."""

    def _wake_sub_task(self):
        conn = kbc.connect()
        try:
            tid = kb.create_task(conn, title="quiet tui", assignee="worker")
            kbn.add_notify_sub(conn, task_id=tid, platform="tui", chat_id=SESSION_KEY, delivery_mode="wake")
            return tid
        finally:
            conn.close()

    def test_wake_only_events_are_collected_as_quiet(self):
        from tui_gateway.session_notifications import _QuietKanbanText
        tid = self._wake_sub_task()
        _complete(tid, summary="shipped quietly")
        [text] = _collect_kanban_notifications(_session())
        assert isinstance(text, _QuietKanbanText) and tid in text

    def test_a_quiet_event_shows_no_status_line_and_returns_to_the_board_when_no_turn_can_start(self):
        import threading
        from tui_gateway import server as sn  # split modules run with server's globals
        tid = self._wake_sub_task()
        _complete(tid, summary="shipped quietly")
        session = {**_session(), "history_lock": threading.Lock()}
        emitted = []
        with patch.object(sn, "_emit", lambda *a, **k: emitted.append(a)), \
                patch.object(sn, "_notif_claim_turn", lambda s: False):
            sn._notif_poll_kanban_scoped("sid-1", session)
        assert emitted == []  # deliberate break: drop the quiet skip and a status.update appears
        # It became busy after the claim: the event goes back to the board, not into session memory.
        assert not session.get("_kanban_pending")
        [again] = _collect_kanban_notifications(_session())
        assert tid in again

    def test_a_busy_session_leaves_wake_events_on_the_board_and_a_closed_one_loses_nothing(self):
        """Review of #1469: a wake-only event claimed while the session was busy waited only in its
        memory, so a session that closed before going idle lost it. Busy now leaves it unclaimed."""
        import threading
        from tui_gateway import server as sn
        tid = self._wake_sub_task()
        _complete(tid, summary="shipped quietly")
        busy = {**_session(), "history_lock": threading.Lock(), "running": True}
        with patch.object(sn, "_emit", lambda *a, **k: None):
            sn._notif_poll_kanban_scoped("sid-1", busy)
        assert not busy.get("_kanban_pending")  # deliberate break: claim while busy and it waits in memory
        # The busy session closes; its resumed topic (same key) claims the event.
        [again] = _collect_kanban_notifications(_session())
        assert tid in again

    def test_a_notify_subscription_still_shows_its_status_line(self):
        from tui_gateway import server as sn  # split modules run with server's globals
        tid = _create_subscribed_task()
        _complete(tid, summary="shipped loudly")
        emitted = []
        session = _session()
        with patch.object(sn, "_emit", lambda *a, **k: emitted.append(a)), \
                patch.object(sn, "_notif_claim_turn", lambda s: False):
            sn._notif_poll_kanban_scoped("sid-1", session)
        assert [e[0] for e in emitted] == ["status.update"]
        # A stored "notify" TUI subscription (the default under notify+wake) still queues the
        # agent's turn, so completion is never visible without waking the topic (review of #1469).
        assert len(session["_kanban_pending"]) == 1 and tid in session["_kanban_pending"][0]

    def test_quiet_wake_text_carries_the_wake_guidance(self):
        """The woken TUI agent gets the gateway wake's guidance, so it doesn't repeat the update (review of #1469)."""
        tid = self._wake_sub_task()
        _complete(tid, summary="shipped quietly")
        [text] = _collect_kanban_notifications(_session())
        assert "NO_REPLY" in text and "repairing or rerunning" in text

    @pytest.mark.parametrize("outcome", [False, RuntimeError("session closing")])
    def test_a_refused_or_failed_quiet_turn_is_kept_for_the_next_poll(self, outcome):
        """A wake-only event has no status-line fallback, so a refused or failed submit keeps it
        queued instead of dropping it (review of #1469)."""
        import threading
        from tui_gateway import server as sn
        tid = self._wake_sub_task()
        _complete(tid, summary="shipped quietly")
        session = {**_session(), "history_lock": threading.Lock()}

        def submit(*args, **kwargs):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch.object(sn, "_emit", lambda *a, **k: None), \
                patch.object(sn, "_notif_claim_turn", lambda s: True), \
                patch.object(sn, "_notif_submit", submit):
            sn._notif_poll_kanban_scoped("sid-1", session)
        # The board cursor is rewound, not just this session's memory: a session that closes now
        # loses nothing, and its resumed successor (same key) claims the event again.
        # Deliberate break: keep the in-memory requeue only and the fresh session gets nothing.
        assert not session.get("_kanban_pending")
        [again] = _collect_kanban_notifications(_session())
        assert tid in again

    def test_a_quiet_event_whose_rewind_fails_shows_its_status_line_and_stays_queued(self):
        """Its only other copy is this session's memory: the status line is shown now, so a session
        that closes before the next poll cannot lose a blocked or failed card unseen (review of #1469)."""
        import threading
        from hermes_cli import kanban_db_notify
        from tui_gateway import server as sn
        tid = self._wake_sub_task()
        _complete(tid, summary="shipped quietly")
        session = {**_session(), "history_lock": threading.Lock()}
        emitted = []
        with patch.object(sn, "_emit", lambda *a, **k: emitted.append(a)), \
                patch.object(sn, "_notif_claim_turn", lambda s: True), \
                patch.object(sn, "_notif_submit", lambda *a, **k: False), \
                patch.object(kanban_db_notify, "rewind_notify_cursor", lambda *a, **k: False):
            sn._notif_poll_kanban_scoped("sid-1", session)
        # Deliberate break: skip the fallback status line and nothing is emitted.
        [(event, _sid, payload)] = emitted
        assert event == "status.update" and tid in payload["text"] and "NO_REPLY" not in payload["text"]
        assert len(session["_kanban_pending"]) == 1 and tid in session["_kanban_pending"][0]

    def test_a_failed_rewind_line_shows_even_with_warning_notifications_suppressed(self, monkeypatch):
        """Review of #1469: the last-resort line went through the diagnostic gate, so with
        suppress_warning_notifications on a failed card showed neither its wake nor its line."""
        import threading
        from hermes_cli import kanban_db_notify
        from gateway import warning_notifications
        from tui_gateway import server as sn
        monkeypatch.setattr(warning_notifications, "warning_notifications_enabled", lambda *args, **kwargs: False)
        tid = self._wake_sub_task()
        _complete(tid, summary="shipped quietly")
        session = {**_session(), "history_lock": threading.Lock()}
        emitted = []
        with patch.object(sn, "_emit", lambda *a, **k: emitted.append(a)), \
                patch.object(sn, "_notif_claim_turn", lambda s: True), \
                patch.object(sn, "_notif_submit", lambda *a, **k: False), \
                patch.object(kanban_db_notify, "rewind_notify_cursor", lambda *a, **k: False):
            sn._notif_poll_kanban_scoped("sid-1", session)
        # Deliberate break: route it through the diagnostic gate and nothing is emitted.
        assert [e[0] for e in emitted] == ["status.update"] and tid in emitted[0][2]["text"]

    def test_the_quiet_submit_marks_its_turn_as_a_wake(self):
        """The turn is marked by its submit (``quiet_wake``), never recognized by the prompt's text."""
        import threading
        from tui_gateway import server as sn
        tid = self._wake_sub_task()
        _complete(tid, summary="shipped quietly")
        session = {**_session(), "history_lock": threading.Lock()}
        calls = []
        with patch.object(sn, "_emit", lambda *a, **k: None), \
                patch.object(sn, "_notif_claim_turn", lambda s: True), \
                patch.object(sn, "_notif_submit", lambda *a, **k: (calls.append(k), True)[1]):
            sn._notif_poll_kanban_scoped("sid-1", session)
        assert [call.get("quiet_wake") for call in calls] == [True]
        # Deliberate break: drop the hidden kind and the wake persists as a visible user row.
        assert [call.get("display_kind") for call in calls] == ["hidden"]

    def test_an_all_wake_turn_never_reloads_as_a_chat_row(self):
        """Review of #1469: the wake text was persisted as an ordinary user row, so a TUI history
        reload showed the card. A hidden row is dropped from the reloaded transcript."""
        from tui_gateway import server as sn  # split modules run with server's globals
        tid = self._wake_sub_task()
        _complete(tid, summary="shipped quietly")
        [text] = _collect_kanban_notifications(_session())
        history = [{"role": "user", "content": str(text), "display_kind": "hidden"},
                   {"role": "assistant", "content": "NO_REPLY"}]
        assert not any(tid in str(m.get("text") or m.get("content") or "") for m in sn._history_to_messages(history))

    def test_a_mixed_notify_and_wake_batch_stays_visible(self):
        """A batch that also carries a notify event was shown as status lines already: not hidden."""
        import threading
        from tui_gateway import server as sn
        quiet_tid = self._wake_sub_task()
        loud_tid = _create_subscribed_task()
        _complete(quiet_tid, summary="shipped quietly")
        _complete(loud_tid, summary="shipped loudly")
        session = {**_session(), "history_lock": threading.Lock()}
        calls = []
        with patch.object(sn, "_emit", lambda *a, **k: None), \
                patch.object(sn, "_notif_claim_turn", lambda s: True), \
                patch.object(sn, "_notif_submit", lambda *a, **k: (calls.append(k), True)[1]):
            sn._notif_poll_kanban_scoped("sid-1", session)
        assert [(call.get("quiet_wake"), call.get("display_kind")) for call in calls] == [(True, None)]
