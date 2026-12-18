"""Tests for the gateway delivery-obligation ledger (gateway/delivery_ledger.py).

State machine, dead-owner claiming, attempts cap, stale cutoff, retention,
id stability, and the startup redelivery sweep's contract:
- pending rows redeliver plainly (send never started, no dup risk)
- attempting/failed rows carry the recovered-reply marker (honest
  at-least-once; ambiguity is labeled, never silently resent)
- rows owned by a LIVE process are never claimed
- poison rows abandon at the attempts cap / stale cutoff
"""

import os
import threading
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway import delivery_ledger as dl
from gateway.run import GatewayRunner
from persistence.authority.coordination import OBLIGATION_RETENTION_SECONDS
from persistence_assembly import profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


@pytest.fixture(autouse=True)
def _fresh_db(tmp_path, monkeypatch):
    """Isolated state.db per test (autouse HERMES_HOME isolation already
    redirects get_hermes_home; make the redirect explicit and per-test)."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(dl, "_scope", lambda: profile_scope(home=home))
    yield


def _record(oid="ob-1", session_key="agent:main:slack:channel:C1", **kw):
    dl.record_obligation(
        obligation_id=oid,
        session_key=session_key,
        platform=kw.get("platform", "slack"),
        chat_id=kw.get("chat_id", "C1"),
        thread_id=kw.get("thread_id", "171.001"),
        content=kw.get("content", "the final answer"),
        adapter_profile=kw.get("adapter_profile"),
        **({"routing_metadata": kw["routing_metadata"]} if "routing_metadata" in kw else {}),
    )


def test_recovery_markers_keep_only_the_duplicate_hint():
    assert dl.RECOVERED_MARKER == "♻️ Recovered reply — this may be a duplicate:\n\n"
    assert "restart" not in dl.RECOVERED_MARKER.lower()
    assert "reconnect" not in dl.RECOVERED_MARKER.lower()

    assert "may already have arrived" in dl.FLOOD_MARKER


def _holder():
    """The holder of the ledger's store, for rows the tests read or force by hand."""
    return raw_holder(storage_handle(dl._scope().profile_dir))


def _execute(sql, params=()):
    _holder()._execute_write(lambda conn: conn.execute(sql, params))


def _row(oid):
    with _holder()._read_ctx() as conn:
        r = conn.execute(
            """SELECT state, attempts, owner_pid, content, last_error
               FROM delivery_obligations WHERE obligation_id=?""",
            (oid,),
        ).fetchone()
    return None if r is None else {
        "state": r[0],
        "attempts": r[1],
        "owner_pid": r[2],
        "content": r[3],
        "last_error": r[4],
    }


def _blocking_probe():
    """Return a blocking ledger call and an event-loop progress witness."""
    ledger_started = threading.Event()
    event_loop_progressed = threading.Event()
    blocked_event_loop = []

    def _slow_ledger_call(*args, **kwargs):
        ledger_started.set()
        # Generous timeout: a genuinely blocked loop can never set the event
        # (the witness coroutine cannot run), so a longer wait only guards
        # against loaded-CI scheduling flake, not against missing the bug.
        if not event_loop_progressed.wait(timeout=5.0):
            blocked_event_loop.append(True)

    async def _event_loop_witness():
        import asyncio

        deadline = asyncio.get_running_loop().time() + 10
        while not ledger_started.is_set():
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("ledger call never started")
            await asyncio.sleep(0)
        event_loop_progressed.set()

    return _slow_ledger_call, _event_loop_witness, blocked_event_loop


def _orphan(oid):
    """Make the row look like it belongs to a dead process."""
    _execute(
        "UPDATE delivery_obligations SET owner_pid=2147483647, "
        "owner_started_at=1 WHERE obligation_id=?",
        (oid,),
    )



class TestSchemaMigration:
    def test_adds_adapter_profile_to_existing_ledger(self):
        _execute(
            """CREATE TABLE delivery_obligations (
                obligation_id TEXT PRIMARY KEY,
                session_key TEXT NOT NULL,
                platform TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                thread_id TEXT,
                content TEXT NOT NULL,
                state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                owner_pid INTEGER,
                owner_started_at INTEGER,
                last_error TEXT
            )"""
        )
        dl.mark_attempting("ob-1")  # the ledger's first use of the store's writer migrates the table
        with _holder()._read_ctx() as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(delivery_obligations)")
            }

        assert "adapter_profile" in columns
        assert {
            "resume_marker_session_id", "resume_marker_token", "resume_marker_marked_at", "resume_turn_id",
        } <= columns


class TestStateMachine:
    def test_record_starts_pending(self):
        _record()
        assert _row("ob-1")["state"] == "pending"


class TestObligationId:
    def test_stable_and_distinct(self):
        a = dl.compute_obligation_id("sk1", "msg1", "hello")
        assert a == dl.compute_obligation_id("sk1", "msg1", "hello")
        # Different thread (baked into session_key) → different id. This is
        # the cron-topic collision class from the earlier outbox attempt.
        assert a != dl.compute_obligation_id("sk1:threadB", "msg1", "hello")
        assert a != dl.compute_obligation_id("sk1", "msg2", "hello")
        assert a != dl.compute_obligation_id("sk1", "msg1", "other")
        assert len(a) == 24


class TestSweep:
    def test_claim_preserves_resume_owner(self):
        marker = ("session-id", "marker-token", datetime(2026, 1, 2, 3, 4, 5))
        dl.record_obligation(
            obligation_id="owned", session_key="s", platform="p", chat_id="c", thread_id=None,
            content="hello", resume_marker=marker, resume_turn_id="turn-id",
        )
        _orphan("owned")
        claimed = dl.sweep_recoverable(deliverable_platforms={"p"})
        assert claimed[0]["resume_marker"] == marker
        assert claimed[0]["resume_turn_id"] == "turn-id"

    def test_live_owner_rows_never_claimed(self):
        _record()  # owner = this (live) process
        assert dl.sweep_recoverable() == []

    def test_zero_attempt_attempting_row_is_ambiguous_until_owner_dies(self):
        """The initial send is not counted as a redelivery attempt. While its owner is live,
        recovery must not touch it. Once that owner is dead, the ``attempting`` state proves only
        that the platform may have seen the send, so recovery spends the first redelivery attempt
        and adds the duplicate marker."""
        _record()
        dl.mark_attempting("ob-1")
        assert _row("ob-1")["attempts"] == 0
        assert dl.sweep_recoverable() == []

        _orphan("ob-1")
        claimed = dl.sweep_recoverable()

        assert [row["obligation_id"] for row in claimed] == ["ob-1"]
        assert claimed[0]["attempts"] == 1
        assert claimed[0]["needs_marker"] is True
        assert _row("ob-1")["state"] == "attempting"

    def test_dead_owner_pending_claimed_without_marker(self):
        _record()
        _orphan("ob-1")
        claimed = dl.sweep_recoverable()
        assert len(claimed) == 1
        assert claimed[0]["needs_marker"] is False
        assert claimed[0]["attempts"] == 1
        # Claim re-stamps ownership: a second sweep in the same (live)
        # process must not double-claim.
        assert dl.sweep_recoverable() == []


class TestRuntimeFailedSweep:
    """A live gateway may reclaim only its own transient reconnect failures."""

    def test_claims_current_process_send_path_degraded_row(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")

        claimed = dl.sweep_failed_for_runtime("telegram")

        assert len(claimed) == 1
        assert claimed[0]["needs_marker"] is True
        assert claimed[0]["attempts"] == 1
        assert _row("ob-1")["state"] == "attempting"

    def test_permanent_failure_is_not_claimed(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "Forbidden: bot was blocked by the user")

        assert dl.sweep_failed_for_runtime("telegram", now=time.time() + 10_000) == []
        assert _row("ob-1")["state"] == "failed"
        assert _row("ob-1")["attempts"] == 0

    def test_other_rejection_is_claimed_only_after_its_backoff(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "503 Service Unavailable")
        _execute("UPDATE delivery_obligations SET attempts=1, updated_at=1000.0 WHERE obligation_id='ob-1'")

        assert dl.sweep_failed_for_runtime("telegram", now=1000.0 + 60) == []
        assert dl.pending_retries(now=1000.0 + 60) == [
            {"platform": "telegram", "profile": "default", "not_before": 1000.0 + 120}]
        claimed = dl.sweep_failed_for_runtime("telegram", now=1000.0 + 121)
        assert [row["obligation_id"] for row in claimed] == ["ob-1"]
        assert claimed[0]["needs_marker"] is True
        assert _row("ob-1")["state"] == "attempting"

    def test_other_rejection_keeps_the_last_attempt_for_a_restart(self):
        """The in-process timer never spends the final budgeted attempt: an outage can outlast any
        backoff, and a row the timer abandoned would be lost for good (review on #91655)."""
        _record(platform="telegram")
        dl.mark_failed("ob-1", "503 Service Unavailable")
        _execute("UPDATE delivery_obligations SET attempts=?, updated_at=1000.0 WHERE obligation_id='ob-1'",
                 (dl.MAX_ATTEMPTS - 1,))

        assert dl.sweep_failed_for_runtime("telegram", now=1000.0 + 10_000) == []
        assert dl.pending_retries(now=1000.0 + 10_000) == []
        assert _row("ob-1")["state"] == "failed"
        assert _row("ob-1")["attempts"] == dl.MAX_ATTEMPTS - 1

    def test_reconnect_only_row_is_never_timer_driven(self):
        """A claim released because the adapter was gone comes back as `send_path_degraded` with a
        fresh stamp; only the reconnect sweep may re-claim it, or a timer would loop every tick."""
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")

        assert dl.pending_retries(now=time.time() + 10_000) == []
        assert [r["obligation_id"] for r in dl.sweep_failed_for_runtime("telegram")] == ["ob-1"]

    def test_claim_is_platform_scoped_and_not_reclaimed_while_attempting(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _record(
            oid="ob-2",
            session_key="agent:main:slack:channel:C2",
            platform="slack",
            chat_id="C2",
        )
        dl.mark_failed("ob-2", "send_path_degraded")

        claimed = dl.sweep_failed_for_runtime("telegram")

        assert [row["obligation_id"] for row in claimed] == ["ob-1"]
        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-2")["state"] == "failed"
        assert _row("ob-2")["attempts"] == 0

    def test_other_live_owner_is_not_claimed_or_abandoned(self, monkeypatch):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _execute(
            "UPDATE delivery_obligations SET owner_pid=?, "
            "owner_started_at=?, attempts=? WHERE obligation_id=?",
            (12345, 101, dl.MAX_ATTEMPTS, "ob-1"),
        )
        monkeypatch.setattr(dl, "_owner_stamp", lambda: (54321, 202))

        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-1")["state"] == "failed"
        assert _row("ob-1")["attempts"] == dl.MAX_ATTEMPTS

    def test_unowned_row_is_not_claimed(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _execute(
            "UPDATE delivery_obligations SET owner_pid=NULL, "
            "owner_started_at=NULL WHERE obligation_id=?",
            ("ob-1",),
        )

        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-1")["state"] == "failed"

    def test_missing_current_process_start_stamp_fails_closed(self, monkeypatch):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _execute(
            "UPDATE delivery_obligations SET owner_started_at=NULL "
            "WHERE obligation_id=?",
            ("ob-1",),
        )
        monkeypatch.setattr(dl, "_owner_stamp", lambda: (os.getpid(), None))

        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-1")["state"] == "failed"

    def test_same_pid_with_different_start_stamp_is_not_claimed(self, monkeypatch):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _execute(
            "UPDATE delivery_obligations SET owner_pid=?, owner_started_at=? "
            "WHERE obligation_id=?",
            (os.getpid(), 101, "ob-1"),
        )
        monkeypatch.setattr(dl, "_owner_stamp", lambda: (os.getpid(), 202))

        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-1")["state"] == "failed"

    def test_runtime_sweep_never_claims_past_an_outstanding_earlier_row(self, monkeypatch):
        monkeypatch.setattr(dl, "_owner_stamp", lambda: (os.getpid(), 202))
        for oid in ("ob-1", "ob-2", "ob-3"):
            _record(oid=oid, platform="telegram", content=oid)
            time.sleep(0.002)
        for oid in ("ob-1", "ob-2", "ob-3"):
            dl.mark_failed(oid, "timed out")
        # ob-1 already spent a retry, so its backoff is longer than ob-2/ob-3's first one.
        _execute("UPDATE delivery_obligations SET attempts=1 WHERE obligation_id='ob-1'")
        now = time.time() + 31  # past the first backoff, inside the second
        assert dl.sweep_failed_for_runtime("telegram", now=now) == []
        assert [_row(oid)["state"] for oid in ("ob-1", "ob-2", "ob-3")] == ["failed"] * 3
        claimed = dl.sweep_failed_for_runtime("telegram", now=time.time() + 10_000)
        assert [row["obligation_id"] for row in claimed][:1] == ["ob-1"]

    def test_parked_earlier_row_never_holds_a_later_due_row(self, monkeypatch):
        monkeypatch.setattr(dl, "_owner_stamp", lambda: (os.getpid(), 202))
        _record(oid="ob-1", platform="telegram", content="old")
        time.sleep(0.002)
        _record(oid="ob-2", platform="telegram", content="new")
        dl.mark_failed("ob-1", "timed out")
        dl.mark_failed("ob-2", "flood_control:1")
        # ob-1 kept its last attempt for boot recovery: no runtime deadline at all.
        _execute("UPDATE delivery_obligations SET attempts=2 WHERE obligation_id='ob-1'")
        claimed = dl.sweep_failed_for_runtime("telegram", now=time.time() + 5)
        assert [row["obligation_id"] for row in claimed] == ["ob-2"]
        assert _row("ob-1")["state"] == "failed"

    def test_orphaned_in_flight_row_holds_its_chat_only_briefly(self, monkeypatch):
        monkeypatch.setattr(dl, "_owner_stamp", lambda: (os.getpid(), 202))
        _record(oid="ob-1", platform="telegram", content="cancelled mid-send")
        time.sleep(0.002)
        _record(oid="ob-2", platform="telegram", content="later reply")
        dl.mark_attempting("ob-1")  # a /stop cancelled this send: it is never finalized
        dl.mark_failed("ob-2", "timed out")
        soon = time.time() + 31
        assert dl.sweep_failed_for_runtime("telegram", now=soon) == []
        later = time.time() + dl.ATTEMPT_ORDER_HOLD_SECONDS + 31
        assert [r["obligation_id"] for r in dl.sweep_failed_for_runtime("telegram", now=later)] == ["ob-2"]

    def test_profile_scope_never_claims_another_bot_identity(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _record(
            oid="ob-2",
            session_key="agent:reviewer:telegram:dm:C2",
            platform="telegram",
            chat_id="C2",
            adapter_profile="reviewer",
        )
        dl.mark_failed("ob-2", "send_path_degraded")

        claimed = dl.sweep_failed_for_runtime("telegram", profile="reviewer")

        assert [row["obligation_id"] for row in claimed] == ["ob-2"]
        assert claimed[0]["profile"] == "reviewer"
        assert _row("ob-1")["state"] == "failed"

    def test_current_owner_row_at_attempt_cap_is_abandoned(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _execute(
            "UPDATE delivery_obligations SET attempts=? WHERE obligation_id=?",
            (dl.MAX_ATTEMPTS, "ob-1"),
        )

        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-1")["state"] == "abandoned"

    def test_delivered_row_is_never_reclaimed_by_reconnect_sweep(self):
        """Idempotency: once delivered, a reconnect sweep must not re-send.

        Strongest form: the row previously failed with the allowlisted
        transient error and is force-restamped with that ``last_error`` even
        after delivery, so the ONLY guard standing between the sweep and a
        duplicate send is the ``state='delivered'`` filter itself.
        """
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")

        # First reconnect legitimately claims and (successfully) redelivers.
        assert len(dl.sweep_failed_for_runtime("telegram")) == 1
        dl.mark_delivered("ob-1")
        # Simulate a mark_delivered that leaves the retryable error string
        # behind: even then, a delivered row must never be reclaimed.
        _execute(
            "UPDATE delivery_obligations SET last_error=? "
            "WHERE obligation_id=?",
            ("send_path_degraded", "ob-1"),
        )

        assert dl.sweep_failed_for_runtime("telegram") == []
        row = _row("ob-1")
        assert row is not None
        assert row["state"] == "delivered"
        assert row["attempts"] == 1

    def test_current_owner_stale_row_is_abandoned(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        now = time.time()
        _execute(
            "UPDATE delivery_obligations SET created_at=? WHERE obligation_id=?",
            (now - dl.STALE_AFTER_SECONDS - 1, "ob-1"),
        )

        assert dl.sweep_failed_for_runtime("telegram", now=now) == []
        assert _row("ob-1")["state"] == "abandoned"


class TestPrune:
    def test_old_delivered_rows_pruned(self):
        _record()
        dl.mark_delivered("ob-1")
        _execute(
            "UPDATE delivery_obligations SET updated_at=? WHERE obligation_id=?",
            (time.time() - OBLIGATION_RETENTION_SECONDS - 60, "ob-1"),
        )
        # Prune has no wrapper of its own: it runs inside the next record's write.
        _record(oid="ob-2", session_key="agent:main:slack:channel:C2")
        assert _row("ob-1") is None




class TestGatewayRedeliverySweep:
    """Drive the real GatewayRunner._redeliver_pending_obligations."""

    @staticmethod
    def _runner(adapter=None):
        from gateway.config import Platform
        runner = object.__new__(GatewayRunner)
        runner.adapters = {Platform.SLACK: adapter} if adapter else {}
        runner._profile_adapters = {}
        runner._active_profile_name = lambda: "default"
        _store = MagicMock()
        _store.clear_resume_pending = AsyncMock()
        _store._store = None
        runner.session_store = None
        runner._async_session_store = _store
        return runner

    @staticmethod
    def _adapter(success=True):
        adapter = MagicMock()
        adapter.send = AsyncMock(
            return_value=MagicMock(success=success, error="" if success else "nope")
        )
        return adapter

    @pytest.mark.asyncio
    async def test_one_bots_refusal_never_holds_another_bots_rows(self):
        from gateway.config import Platform
        runner = self._runner()
        bad, good = self._adapter(success=False), self._adapter()
        runner._obligation_adapter = AsyncMock(side_effect=lambda row: bad if row["profile"] == "a" else good)
        runner._redelivery_restart_note_event = AsyncMock(return_value=None)
        runner._arm_flood_timers_for_waiting_rows = AsyncMock()
        _record(oid="ob-a", platform="telegram", content="from a", adapter_profile="a")
        _record(oid="ob-b", platform="telegram", content="from b", adapter_profile="b")
        rows = [{"obligation_id": oid, "platform": "telegram", "chat_id": "C1", "thread_id": "171.001",
                 "profile": prof, "content": content, "attempts": 1, "session_key": "s"}
                for oid, prof, content in (("ob-a", "a", "from a"), ("ob-b", "b", "from b"))]

        n = await runner._redeliver_claimed_obligations(rows)

        assert n == 1
        assert [c.kwargs["content"] for c in good.send.call_args_list] == ["from b"]
        assert _row("ob-b")["state"] == "delivered"

    @pytest.mark.asyncio
    async def test_refused_row_holds_later_rows_for_the_same_chat(self):
        # Equal timestamps exercise the ledger's stable rowid tie-breaker.
        with patch("gateway.delivery_ledger.time.time", return_value=time.time()):
            for oid, content in (("ob-1", "first"), ("ob-2", "second"), ("ob-3", "third")):
                _record(oid, content=content)
                _orphan(oid)
        adapter = self._adapter(success=False)
        runner = self._runner(adapter)

        n = await runner._redeliver_pending_obligations()

        assert n == 0
        assert [c.kwargs["content"] for c in adapter.send.call_args_list] == ["first"]
        # Later messages were never sent ahead of the refused one; all three wait to retry in order.
        assert [_row(oid)["state"] for oid in ("ob-1", "ob-2", "ob-3")] == ["failed"] * 3
        assert _row("ob-2")["attempts"] == 0 and _row("ob-3")["attempts"] == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("dead_part", [None, "first", "copy"])
    @pytest.mark.parametrize("chat_id", ["123", "-1001"], ids=["dm", "forum"])
    async def test_telegram_replays_only_in_the_original_topic(self, dead_part, chat_id):
        from types import SimpleNamespace
        from telegram.error import BadRequest
        from gateway.config import PlatformConfig
        from gateway.copy_blocks import wrap_copy_block
        from plugins.platforms.telegram.adapter import TelegramAdapter

        adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
        calls = []

        async def send_message(**kwargs):
            calls.append(kwargs)
            if ((dead_part == "first" or (dead_part == "copy" and kwargs["text"] == "exact"))
                    and kwargs.get("message_thread_id") == 456):
                raise BadRequest("Message thread not found")
            return SimpleNamespace(message_id=len(calls))

        adapter._bot = SimpleNamespace(send_message=send_message)
        runner = self._runner()
        runner._obligation_adapter = AsyncMock(return_value=adapter)
        runner._redelivery_restart_note_event = AsyncMock(return_value=None)
        runner._arm_flood_timers_for_waiting_rows = AsyncMock()
        _record(platform="telegram", chat_id=chat_id, thread_id="456",
                content="The answer\n" + wrap_copy_block("exact"))
        _orphan("ob-1")
        rows = dl.sweep_recoverable(deliverable_platforms={"telegram"})

        assert await runner._redeliver_claimed_obligations(rows) == int(dead_part is None)
        assert _row("ob-1")["state"] == ("delivered" if dead_part is None else "failed")
        assert calls and all(c.get("message_thread_id") == 456 for c in calls)
        if dead_part != "first":
            assert calls[-1]["text"] == "exact"

    @pytest.mark.asyncio
    async def test_recovery_renders_copy_blocks_inline_where_unsupported(self):
        _record(content="Explanation\n[[copy]]\nexact\n[[/copy]]\n")
        _orphan("ob-1")
        adapter = self._adapter()
        adapter.platform = "slack"
        runner = self._runner(adapter)

        assert await runner._redeliver_pending_obligations() == 1
        assert [c.kwargs["content"] for c in adapter.send.call_args_list] == ["Explanation\nexact\n"]

    def test_crash_adoption_owes_only_unrecorded_parts_of_a_split_reply(self):
        from types import SimpleNamespace
        from gateway.copy_blocks import wrap_copy_block
        from gateway.run import GatewayRunner
        started = time.time() - 1
        key = "agent:main:telegram:dm:C1"
        _record(oid="reply", session_key=key, platform="telegram", content="Intro")
        _record(oid="copy0", session_key=key, platform="telegram", content=wrap_copy_block("one"))
        origin = SimpleNamespace(platform="telegram")
        text = "Intro\n[[copy]]\none\n[[/copy]]\n[[copy]]\ntwo\n[[/copy]]\n"
        parts = GatewayRunner._crash_left_parts(key, "tok", text, started, origin)
        assert parts == [("crash:tok#copy1", wrap_copy_block("two"))]
        # Two blocks with the same body are two messages: one recorded leaves the other owed.
        same = "Intro\n[[copy]]\nsame\n[[/copy]]\n[[copy]]\nsame\n[[/copy]]\n"
        key2 = "agent:main:telegram:dm:C2"
        _record(oid="r2", session_key=key2, platform="telegram", content="Intro")
        _record(oid="c2", session_key=key2, platform="telegram", content=wrap_copy_block("same"))
        assert GatewayRunner._crash_left_parts(key2, "tok", same, started, origin) == [
            ("crash:tok#copy1", wrap_copy_block("same"))]
        dl.record_crash_left_reply(
            obligation_id="adopted", session_key=key2, platform="telegram", chat_id="C1", thread_id=None,
            content=wrap_copy_block("same"), since=started, part=True)
        assert _row("adopted") is not None
        # Nothing of this turn was ledgered yet: every message is owed, one row each, so a retry
        # of a refused part never resends the parts that landed.
        assert GatewayRunner._crash_left_parts("agent:other", "tok", text, started, origin) == [
            ("crash:tok", "Intro"), ("crash:tok#copy0", wrap_copy_block("one")),
            ("crash:tok#copy1", wrap_copy_block("two"))]
        # A queued follow-up after a delivered first answer still owes its own ordinary text.
        key3 = "agent:main:telegram:dm:C3"
        _record(oid="first", session_key=key3, platform="telegram", content="The first answer.")
        follow = "The follow-up answer.\n[[copy]]\nnew payload\n[[/copy]]\n"
        assert GatewayRunner._crash_left_parts(key3, "tok", follow, started, origin) == [
            ("crash:tok", "The follow-up answer."), ("crash:tok#copy0", wrap_copy_block("new payload"))]
        # Inline platforms never split.
        slack = SimpleNamespace(platform="slack")
        assert GatewayRunner._crash_left_parts(key, "tok", text, started, slack) == [("crash:tok", text)]

    @pytest.mark.asyncio
    async def test_crash_left_split_reply_retry_resends_only_the_refused_part(self):
        from types import SimpleNamespace
        from gateway.config import Platform
        from gateway.run import GatewayRunner
        key = "agent:main:telegram:dm:C9"
        started = time.time() - 1
        text = "Intro\n[[copy]]\none\n[[/copy]]\n[[copy]]\ntwo\n[[/copy]]\n"
        origin = SimpleNamespace(platform="telegram")
        with patch("gateway.delivery_ledger.time.time", return_value=time.time()):
            for ref, content in GatewayRunner._crash_left_parts(key, "tok", text, started, origin):
                dl.record_crash_left_reply(
                    obligation_id=dl.compute_obligation_id(key, ref, content), session_key=key,
                    platform="telegram", chat_id="C9", thread_id=None, content=content, since=started,
                    part=True)
        sends = []
        refuse = {"two": 1}

        async def send(*, chat_id, content, metadata=None, **_kw):
            body = content.split("\n")[-1] if "\n" in content else content
            sends.append(body)
            if refuse.get(body):
                refuse[body] -= 1
                return MagicMock(success=False, error="nope")
            return MagicMock(success=True, error="")

        adapter = MagicMock()
        adapter.platform = "telegram"
        adapter.send = AsyncMock(side_effect=send)
        runner = self._runner()
        runner.adapters = {Platform.TELEGRAM: adapter}
        await runner._redeliver_pending_obligations()
        _execute("UPDATE delivery_obligations SET owner_pid=2147483647, owner_started_at=1, "
                 "updated_at=0 WHERE state='failed'")
        await runner._redeliver_pending_obligations()
        assert [s for s in sends if s in ("Intro", "one", "two") or s.endswith("Intro")][-1] == "two"
        assert sum(1 for s in sends if s == "one") == 1
        assert sum(1 for s in sends if s.endswith("Intro")) == 1
        assert sends.count("two") == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("routed", [None, "satellite", "default"])
    async def test_reconnected_cron_chunks_are_past_reports(self, monkeypatch, tmp_path, routed):
        from types import SimpleNamespace
        from gateway.inbound_reply_context import reply_pointer

        # A standalone gateway may have a named launch home even for its primary adapter.
        monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda _: tmp_path / "other")
        report = "Cronjob Response: nightly\n(job_id: j1)\nReport text"
        _record(session_key="cron:slack:C1", content=report,
                routing_metadata={"profile": routed} if routed else {})
        dl.mark_failed("ob-1", "send_path_degraded")
        adapter = self._adapter()
        adapter.send.return_value = SimpleNamespace(
            success=True, message_id="first", continuation_message_ids=["second"])
        claimed = dl.sweep_failed_for_runtime("slack")
        assert await self._runner(adapter)._redeliver_claimed_obligations(claimed) == 1
        sent = adapter.send.call_args.kwargs["content"]
        assert sent == dl.RECONNECTED_MARKER + report
        for mid, text in [("first", sent), ("second", "Report text")]:
            pointer = reply_pointer(text, replied_to=("slack", "C1", mid))
            if routed:
                assert "a past report" not in pointer
                from gateway.run import _profile_runtime_scope
                with _profile_runtime_scope(tmp_path / "other", hydrate_secrets=False):
                    pointer = reply_pointer(text, replied_to=("slack", "C1", mid))
            assert "a past report" in pointer

    @pytest.mark.asyncio
    async def test_pending_redelivers_plain_and_clears_resume(self):
        _record()  # pending
        _orphan("ob-1")
        adapter = self._adapter()
        runner = self._runner(adapter)

        n = await runner._redeliver_pending_obligations()

        assert n == 1
        sent = adapter.send.call_args.kwargs
        assert sent["content"] == "the final answer"  # no marker
        assert sent["metadata"] == {"thread_id": "171.001"}
        assert _row("ob-1")["state"] == "delivered"
        runner._async_session_store.clear_resume_pending.assert_awaited_once_with(
            "agent:main:slack:channel:C1"
        )

    @pytest.mark.asyncio
    async def test_startup_redelivery_uses_persisted_transport_owner(self):
        from gateway.config import Platform

        _record(
            session_key="agent:routed-profile:slack:channel:C1",
            adapter_profile="credential-owner",
        )
        _orphan("ob-1")
        default_adapter = self._adapter()
        owner_adapter = self._adapter()
        runner = self._runner(default_adapter)
        runner._profile_adapters = {
            "credential-owner": {Platform.SLACK: owner_adapter}
        }

        n = await runner._redeliver_pending_obligations()

        assert n == 1
        default_adapter.send.assert_not_awaited()
        owner_adapter.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_startup_does_not_claim_disconnected_transport_owner(self):
        _record(
            session_key="agent:routed-profile:slack:channel:C1",
            adapter_profile="credential-owner",
        )
        _orphan("ob-1")
        default_adapter = self._adapter()
        runner = self._runner(default_adapter)

        n = await runner._redeliver_pending_obligations()

        assert n == 0
        default_adapter.send.assert_not_awaited()
        assert _row("ob-1")["state"] == "pending"
        assert _row("ob-1")["attempts"] == 0

    @pytest.mark.asyncio
    async def test_attempting_redelivers_with_marker(self):
        _record()
        dl.mark_attempting("ob-1")
        _orphan("ob-1")
        adapter = self._adapter()
        runner = self._runner(adapter)

        await runner._redeliver_pending_obligations()

        sent = adapter.send.call_args.kwargs
        assert sent["content"].startswith(dl.RECOVERED_MARKER)
        assert sent["content"].endswith("the final answer")

    @pytest.mark.parametrize("earlier_boot", ["killed_inside_send", "older_build_left_pending"])
    @pytest.mark.asyncio
    async def test_redelivery_after_an_earlier_boot_claim_is_marked(self, earlier_boot):
        """Once a boot has claimed a row it may have sent it: every later copy carries the marker."""
        import asyncio

        _record()
        _orphan("ob-1")
        if earlier_boot == "killed_inside_send":
            # The platform accepts the plain resend, then the boot dies before mark_delivered.
            first = MagicMock()
            first.send = AsyncMock(side_effect=asyncio.CancelledError)
            with pytest.raises(asyncio.CancelledError):
                await self._runner(first)._redeliver_pending_obligations()
            assert first.send.call_args.kwargs["content"] == "the final answer"
        else:
            _execute("UPDATE delivery_obligations SET attempts=1 WHERE obligation_id='ob-1'")
        _orphan("ob-1")
        second = self._adapter()

        await self._runner(second)._redeliver_pending_obligations()

        sent = second.send.call_args.kwargs["content"]
        assert sent == dl.RECOVERED_MARKER + "the final answer"
        assert _row("ob-1")["state"] == "delivered"

    def test_boot_claimed_row_is_not_reclaimed_by_runtime_sweep_mid_send(self):
        """A boot claim is exclusive while its send is in flight: the reconnect sweep must not resend it."""
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _orphan("ob-1")

        assert [r["obligation_id"] for r in dl.sweep_recoverable()] == ["ob-1"]

        assert dl.sweep_failed_for_runtime("telegram") == []

    @pytest.mark.parametrize("claimed_state", ["pending", "failed"])
    @pytest.mark.asyncio
    async def test_boot_claim_whose_adapter_vanishes_is_left_for_the_reconnect_sweep(self, claimed_state):
        """A boot claim never sent (platform went away before dispatch) must not strand in 'attempting'."""
        _record()
        if claimed_state == "failed":
            dl.mark_failed("ob-1", "send_path_degraded")
        _orphan("ob-1")
        runner = self._runner(self._adapter())
        claimed = await runner._claim_pending_obligations()
        assert [r["obligation_id"] for r in claimed] == ["ob-1"]
        runner.adapters = {}  # platform went fatal during the restart notification / flood sleep

        await runner._redeliver_claimed_obligations(claimed)

        assert _row("ob-1")["state"] == "failed" and _row("ob-1")["attempts"] == 0
        assert [r["obligation_id"] for r in dl.sweep_failed_for_runtime("slack")] == ["ob-1"]

    @pytest.mark.asyncio
    async def test_boot_replays_relay_reply_with_saved_destination(self, monkeypatch):
        from types import SimpleNamespace

        from gateway.config import GatewayConfig, Platform, PlatformConfig
        from gateway.relay.adapter import RelayAdapter
        from gateway.session import SessionSource
        from tests.gateway.relay.stub_connector import StubConnector
        from tests.gateway.relay.test_relay_adapter import make_desc

        _record(routing_metadata={"scope_id": "workspace", "user_id": "sender"})
        dl.mark_failed("ob-1", "send_path_degraded")
        _orphan("ob-1")
        _record("secondary", adapter_profile="reviewer")
        _orphan("secondary")
        descriptor = make_desc(platform="discord")
        transport = StubConnector(descriptor)
        transport._identities.append(("slack", "slack-bot"))
        relay = RelayAdapter(PlatformConfig(), descriptor)
        monkeypatch.setattr(relay, "_transport", transport)
        runner = self._runner()
        runner.adapters = {Platform.RELAY: relay}
        origin = SessionSource(
            platform=Platform.SLACK, chat_id="C1", thread_id="171.001",
            scope_id="workspace", user_id="sender",
        )
        runner._async_session_store.lookup_by_session_key = AsyncMock(
            return_value=SimpleNamespace(origin=origin),
        )

        assert await runner._redeliver_pending_obligations() == 1
        assert _row("ob-1")["state"] == "delivered"
        assert _row("secondary")["attempts"] == 0
        assert transport.sent_platforms == ["slack"]
        metadata = transport.sent[0]["metadata"]
        assert metadata["thread_id"] == "171.001"
        assert metadata["scope_id"] == "workspace"
        assert metadata["user_id"] == "sender"

        runner.config = GatewayConfig(platforms={Platform.SLACK: PlatformConfig(enabled=True)})
        _record("offline-native")
        _orphan("offline-native")
        assert await runner._redeliver_pending_obligations() == 0
        assert _row("offline-native")["attempts"] == 0

    @pytest.mark.asyncio
    async def test_reconnect_replays_definite_relay_failure(self, monkeypatch):
        import asyncio
        import json

        from gateway.config import Platform, PlatformConfig
        from gateway.relay.adapter import RelayAdapter
        from gateway.relay.obligation_replay import wire_relay_obligation_replay
        from gateway.relay.ws_transport import WebSocketRelayTransport
        from tests.gateway.relay.test_relay_adapter import make_desc
        from tests.gateway.relay.test_relay_going_idle import _IdleAwareServer
        from tests.waiting import async_wait_until

        connector = _IdleAwareServer()
        original_on_frame = connector._on_frame
        outbound = []

        async def on_frame(ws, frame):
            if frame["type"] == "hello":
                await ws.send(json.dumps({
                    "type": "descriptor", "descriptor": json.loads(descriptor.to_json()),
                }) + "\n")
            elif frame["type"] == "outbound":
                outbound.append(frame)
                metadata = frame["action"].get("metadata", {})
                routed = metadata.get("scope_id") == "workspace" and metadata.get("user_id") == "sender"
                await ws.send(json.dumps({
                    "type": "outbound_result", "requestId": frame["requestId"],
                    "result": {"success": routed, **({} if routed else {
                        "error": "target not routed to an onboarded tenant",
                    })},
                }) + "\n")
            else:
                await original_on_frame(ws, frame)

        descriptor = make_desc(platform="slack")
        monkeypatch.setattr(connector, "_on_frame", on_frame)
        await connector.start()
        transport = WebSocketRelayTransport(connector.url, "slack", "bot", reconnect=True)
        transport._dormant_redial_s = 0
        relay = RelayAdapter(PlatformConfig(), descriptor, transport)
        runner = self._runner()
        runner._running = True
        runner._background_tasks = set()
        runner._async_session_store.lookup_by_session_key = AsyncMock(return_value=None)
        wire_relay_obligation_replay(runner, relay)
        try:
            await transport.connect()
            await transport.handshake()
            runner.adapters = {Platform.RELAY: relay}
            transport.hold_redial()
            assert await transport.go_dormant()
            await async_wait_until(lambda: transport._ws is None, timeout=5, what="dormant socket")
            _record(routing_metadata={"scope_id": "workspace", "user_id": "sender"})
            dl.mark_failed("ob-1", "send_path_degraded")
            assert await runner._redeliver_failed_obligations_for_platform(Platform.SLACK) == 0
            assert not outbound and _row("ob-1")["attempts"] == 0
            assert _row("ob-1")["last_error"] == "relay transport not connected"

            transport.release_redial()
            await async_wait_until(
                lambda: _row("ob-1")["state"] == "delivered", timeout=5, what="relay replay",
            )
            assert _row("ob-1")["attempts"] == 1
            assert len(outbound) == 1
            assert outbound[0]["platform"] == "slack"
            assert outbound[0]["action"]["content"] == dl.RECONNECTED_MARKER + "the final answer"
        finally:
            runner._running = False
            await transport.disconnect()
            pending = list(runner._background_tasks)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await connector.stop()

    @pytest.mark.asyncio
    async def test_runtime_failed_redelivery_clears_resume_before_send(self):
        from gateway.config import Platform

        _record(platform="slack")
        dl.mark_failed("ob-1", "send_path_degraded")
        adapter = self._adapter()
        runner = self._runner(adapter)

        n = await runner._redeliver_failed_obligations_for_platform(Platform.SLACK)

        assert n == 1
        runner._async_session_store.clear_resume_pending.assert_awaited_once_with(
            "agent:main:slack:channel:C1"
        )
        assert adapter.send.await_count == 1
        assert adapter.send.call_args.kwargs["content"].startswith(
            dl.RECOVERED_MARKER
        )
        assert _row("ob-1")["state"] == "delivered"

    @pytest.mark.asyncio
    async def test_runtime_profile_redelivery_uses_matching_bot_adapter(self):
        from gateway.config import Platform

        _record(
            session_key="agent:reviewer:slack:channel:C1",
            platform="slack",
            adapter_profile="reviewer",
        )
        dl.mark_failed("ob-1", "send_path_degraded")
        default_adapter = self._adapter()
        reviewer_adapter = self._adapter()
        runner = self._runner(default_adapter)
        runner._profile_adapters = {
            "reviewer": {Platform.SLACK: reviewer_adapter}
        }

        n = await runner._redeliver_failed_obligations_for_platform(
            Platform.SLACK, profile="reviewer"
        )

        assert n == 1
        default_adapter.send.assert_not_awaited()
        reviewer_adapter.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_runtime_missing_adapter_releases_unsent_claim(self):
        from gateway.config import Platform

        _record(platform="slack")
        dl.mark_failed("ob-1", "send_path_degraded")
        runner = self._runner()

        n = await runner._redeliver_failed_obligations_for_platform(Platform.SLACK)

        assert n == 0
        assert _row("ob-1")["state"] == "failed"
        assert _row("ob-1")["attempts"] == 0
        assert _row("ob-1")["last_error"] == "send_path_degraded"

    @pytest.mark.asyncio
    async def test_runtime_clear_failure_does_not_send_or_lose_retry(self):
        from gateway.config import Platform

        _record(platform="slack")
        dl.mark_failed("ob-1", "send_path_degraded")
        adapter = self._adapter()
        runner = self._runner(adapter)
        runner._async_session_store.clear_resume_pending.side_effect = RuntimeError(
            "session store unavailable"
        )

        n = await runner._redeliver_failed_obligations_for_platform(Platform.SLACK)

        assert n == 0
        adapter.send.assert_not_awaited()
        assert _row("ob-1")["state"] == "failed"
        assert _row("ob-1")["attempts"] == 0
        assert _row("ob-1")["last_error"] == "send_path_degraded"

    @pytest.mark.parametrize(
        ("send_success", "ledger_method"),
        [(True, "mark_delivered"), (False, "mark_failed")],
    )
    @pytest.mark.asyncio
    async def test_slow_state_update_does_not_block_event_loop(
        self, send_success, ledger_method
    ):
        import asyncio

        _record()
        _orphan("ob-1")
        runner = self._runner(self._adapter(success=send_success))
        slow_update, event_loop_witness, blocked_event_loop = _blocking_probe()

        with patch.object(dl, ledger_method, side_effect=slow_update):
            await asyncio.gather(
                runner._redeliver_pending_obligations(), event_loop_witness()
            )

        assert blocked_event_loop == []

    @pytest.mark.asyncio
    async def test_clear_resume_pending_before_send_so_a_hang_cannot_also_resume(
        self,
    ):
        """A hung redelivery send must still clear resume_pending.

        Otherwise a timed-out startup-restore gate would schedule resume and
        replay a turn whose answer is already in the ledger (#91969).
        """
        import asyncio

        _record()
        _orphan("ob-1")
        hang = asyncio.Event()

        async def hanging_send(**_kwargs):
            await hang.wait()
            return MagicMock(success=True, error="")

        adapter = MagicMock()
        adapter.send = hanging_send
        runner = self._runner(adapter)
        task = asyncio.create_task(runner._redeliver_pending_obligations())

        deadline = asyncio.get_running_loop().time() + 2
        while runner._async_session_store.clear_resume_pending.await_count == 0:
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("resume_pending was not cleared before send")
            await asyncio.sleep(0)

        runner._async_session_store.clear_resume_pending.assert_awaited_once_with(
            "agent:main:slack:channel:C1"
        )
        assert not task.done()

        hang.set()
        assert await task == 1


class TestAttemptsOnlySpentOnRealSends:
    """``attempts`` is the redelivery budget — it must buy a send.

    ``self.adapters`` only holds a platform after its ``connect()`` succeeded,
    and the sweep claimed every dead-owner row regardless. A platform that
    failed to connect this boot therefore burned one attempt per boot while
    the caller's ``adapter is None`` branch skipped it without sending — so
    after MAX_ATTEMPTS boots the row abandoned having never been sent once,
    losing exactly the response the ledger exists to guarantee. That failure
    correlates with the crash that created the obligation: the network
    trouble that killed the send tends to still be there on the next boot.
    """

    def test_absent_platform_does_not_burn_attempts(self):
        _record(platform="telegram")
        dl.mark_attempting("ob-1")

        for _ in range(dl.MAX_ATTEMPTS + 2):
            _orphan("ob-1")
            assert dl.sweep_recoverable(deliverable_platforms={"discord"}) == []

        with _holder()._read_ctx() as conn:
            state, attempts = conn.execute(
                "SELECT state, attempts FROM delivery_obligations "
                "WHERE obligation_id=?", ("ob-1",),
            ).fetchone()
        assert attempts == 0, "an unsendable boot must not spend the budget"
        assert state == "attempting"

    def test_row_still_delivers_once_its_platform_returns(self):
        _record(platform="telegram")
        for _ in range(dl.MAX_ATTEMPTS + 2):
            _orphan("ob-1")
            dl.sweep_recoverable(deliverable_platforms={"discord"})

        _orphan("ob-1")
        claimed = dl.sweep_recoverable(deliverable_platforms={"telegram"})
        assert len(claimed) == 1
        assert claimed[0]["attempts"] == 1


class TestUnconnectedPlatformKeepsItsBudget:
    """End-to-end through the real runner: boots where the platform failed to
    connect must not consume the row's redelivery budget."""

    @staticmethod
    def _runner_without_slack():
        from gateway.run import GatewayRunner

        runner = object.__new__(GatewayRunner)
        runner.adapters = {}  # slack failed to connect this boot
        _store = MagicMock()
        _store.clear_resume_pending = AsyncMock()
        _store._store = None
        runner.session_store = None
        runner._async_session_store = _store
        return runner

    @pytest.mark.asyncio
    async def test_row_survives_boots_where_its_platform_is_down(self):
        _record(platform="slack")
        dl.mark_attempting("ob-1")

        for _ in range(dl.MAX_ATTEMPTS + 1):
            _orphan("ob-1")
            runner = self._runner_without_slack()
            assert await runner._redeliver_pending_obligations() == 0

        assert _row("ob-1")["state"] != "abandoned", (
            "the obligation was abandoned without a single send being attempted"
        )
        assert _row("ob-1")["attempts"] == 0



class TestOwnerAlivePidProbe:
    """_owner_alive's no-start-time fallback must route through
    gateway.status._pid_exists, never a raw ``os.kill(pid, 0)`` probe.

    On Windows ``os.kill(pid, 0)`` is NOT a no-op: CPython maps sig=0 to
    ``GenerateConsoleCtrlEvent(0, pid)`` (bpo-14484), so probing a LIVE pid
    whose start time psutil could not read would Ctrl+C its console group.
    Pattern per the windows-native-support reference: patch
    ``gateway.status._pid_exists``, not ``os.kill``.
    """

    def _no_start_time(self, monkeypatch):
        from gateway import status

        monkeypatch.setattr(status, "get_process_start_time", lambda pid: None)

    def test_alive_when_pid_exists(self, monkeypatch):
        from gateway import status

        self._no_start_time(monkeypatch)
        monkeypatch.setattr(status, "_pid_exists", lambda pid: True)
        assert dl._owner_alive(12345, 999) is True

    def test_dead_when_pid_gone(self, monkeypatch):
        from gateway import status

        self._no_start_time(monkeypatch)
        monkeypatch.setattr(status, "_pid_exists", lambda pid: False)
        assert dl._owner_alive(12345, 999) is False

    def test_raw_os_kill_probe_never_used(self, monkeypatch):
        """Regression guard: the probe must not touch os.kill when
        gateway.status._pid_exists is importable (i.e. always in-tree)."""
        from gateway import status

        self._no_start_time(monkeypatch)
        calls = []
        monkeypatch.setattr(status, "_pid_exists", lambda pid: calls.append(pid) or True)
        monkeypatch.setattr(
            dl.os, "kill", lambda *a, **k: (_ for _ in ()).throw(AssertionError("raw os.kill probe used"))
        )
        assert dl._owner_alive(4242, 999) is True
        assert calls == [4242]

    def test_probe_exception_means_dead(self, monkeypatch):
        from gateway import status

        self._no_start_time(monkeypatch)

        def boom(pid):
            raise RuntimeError("probe blew up")

        monkeypatch.setattr(status, "_pid_exists", boom)
        assert dl._owner_alive(12345, 999) is False

    def test_fallback_uses_pid_exists_stdlib_when_status_unavailable(self, monkeypatch):
        import builtins
        import sys
        from hermes_cli import _subprocess_compat as compat

        real_import = builtins.__import__

        def fail_gateway_status(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "gateway.status":
                raise ImportError("gateway.status unavailable")
            return real_import(name, globals, locals, fromlist, level)

        seen: list[int] = []
        self._no_start_time(monkeypatch)
        monkeypatch.setattr(builtins, "__import__", fail_gateway_status)
        monkeypatch.delitem(sys.modules, "gateway.status", raising=False)
        monkeypatch.setattr(compat, "pid_exists_stdlib", lambda pid: (seen.append(pid), pid == 5151)[1])

        assert dl._owner_alive(5151, None) is True
        assert dl._owner_alive(6161, None) is False
        assert seen == [5151, 6161]


class TestFloodDeadlineExactness:
    """Redelivery happens at the platform's own deadline, and absurd penalties are bounded."""

    def test_long_penalty_is_never_sent_before_the_servers_deadline(self):
        """The 15-minute timer cap is a WAKE interval, not an eligibility grant.

        A 30-minute penalty must not produce a send at 15 minutes: retrying inside the window is a
        fresh violation that can extend the penalty. The timer may wake early and re-sleep; the row's
        own deadline decides.
        """
        _record(platform="telegram")
        dl.mark_failed("ob-1", "flood_control:1800")
        _execute("UPDATE delivery_obligations SET updated_at=1000.0 WHERE obligation_id='ob-1'")

        # Anywhere inside the penalty: no claim.
        for elapsed in (0, 60, 900, 1799):
            assert dl.sweep_failed_for_runtime("telegram", now=1000.0 + elapsed) == [], f"sent at {elapsed}s"
            assert _row("ob-1")["state"] == "failed"

        # The timer keeps the exact deadline available so it can re-arm rather than drop the row.
        assert dl.pending_retries(now=1000.0 + 900) == [
            {"platform": "telegram", "profile": "default", "not_before": 1000.0 + 1800}]

        claimed = dl.sweep_failed_for_runtime("telegram", now=1000.0 + 1801)
        assert [row["obligation_id"] for row in claimed] == ["ob-1"]

    def test_absurd_penalty_is_abandoned_once_instead_of_churning(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", f"flood_control:{dl.FLOOD_ABSURD_WAIT_SECONDS + 60}")
        _execute("UPDATE delivery_obligations SET updated_at=1000.0 WHERE obligation_id='ob-1'")

        assert dl.pending_retries(now=1000.0) == []
        assert dl.sweep_failed_for_runtime("telegram", now=1000.0) == []
        assert _row("ob-1")["state"] == "abandoned"

    def test_absurd_penalty_is_abandoned_when_the_failure_is_recorded(self, caplog):
        """The runtime timer only sweeps rows with a deadline, so the failure write itself must abandon.

        Without this, a lone absurd refusal stays 'failed' with no warning: pending_retries() skips it,
        the redelivery timer exits, and sweep_failed_for_runtime() never runs to abandon it.
        """
        _record(platform="telegram")
        with caplog.at_level("WARNING", logger=dl.logger.name):
            dl.mark_failed("ob-1", "Flood control exceeded. Retry in 90000 seconds")

        assert _row("ob-1")["state"] == "abandoned"
        assert dl.pending_retries() == []
        assert any("abandoned" in r.getMessage() and "90000" in r.getMessage() for r in caplog.records)

    def test_a_long_but_sane_penalty_is_still_retried(self):
        """The bound must not swallow an ordinary multi-minute penalty."""
        _record(platform="telegram")
        dl.mark_failed("ob-1", f"flood_control:{dl.FLOOD_ABSURD_WAIT_SECONDS - 60}")
        _execute("UPDATE delivery_obligations SET updated_at=1000.0 WHERE obligation_id='ob-1'")

        assert _row("ob-1")["state"] == "failed"
        claimed = dl.sweep_failed_for_runtime("telegram", now=1000.0 + dl.FLOOD_ABSURD_WAIT_SECONDS)
        assert [row["obligation_id"] for row in claimed] == ["ob-1"]

    def test_raw_platform_wording_keeps_the_same_deadline(self):
        """A row carrying PTB's own text states its delay as precisely as the canonical prefix."""
        _record(platform="telegram")
        dl.mark_failed("ob-1", "Flood control exceeded. Retry in 900 seconds")
        _execute("UPDATE delivery_obligations SET updated_at=1000.0 WHERE obligation_id='ob-1'")

        assert dl.sweep_failed_for_runtime("telegram", now=1000.0 + 899) == []
        assert [r["obligation_id"] for r in dl.sweep_failed_for_runtime("telegram", now=1000.0 + 901)] == ["ob-1"]


@pytest.fixture
def open_gateway_ledger(_fresh_db):
    # GatewayRunner keeps one profile handle open. Time ledger writes and
    # cancellation against that store without timing the initial schema build.
    storage_handle(dl._scope().profile_dir).ready()


class _LedgerAdapter:
    """Minimal adapter for the ledger bracket. Transport is injected per test."""

    def __init__(self, send):
        from gateway.config import Platform, PlatformConfig
        from gateway.platforms.base import BasePlatformAdapter, SendResult

        class _Concrete(BasePlatformAdapter):
            async def connect(self, *, is_reconnect=False):
                return True

            async def disconnect(self):
                return None

            async def get_chat_info(self, chat_id):
                return None

            async def send(self, chat_id, content, reply_to=None, metadata=None):
                return SendResult(success=True, message_id="unused")

        self._base = _Concrete(PlatformConfig(enabled=True), Platform.TELEGRAM)
        self._base.gateway_runner = None
        self._base.send = send
        self._base._final_delivery_adapter = lambda source: self._base

    def send_final_ledgered(self, *args, **kwargs):
        return self._base.send_final_ledgered(*args, **kwargs)


def _telegram_event(text="queued first response", message_id="m-queued"):
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.session import SessionSource
    from gateway.config import Platform

    return MessageEvent(
        text=text,
        message_type=MessageType.TEXT,
        message_id=message_id,
        source=SessionSource(platform=Platform.TELEGRAM, chat_id="2027045491", chat_type="dm", thread_id="113596"),
    )


@pytest.mark.asyncio
async def test_cancel_after_successful_send_still_marks_delivered():
    """A queued-lane interrupt after Telegram accepts must not leave attempts=0 attempting.

    The live rows stayed attempting with attempts=0 after '[Telegram] Sending response'
    and a confirmed topic message. The interrupt cancels the turn at the next await after
    the platform returns, which used to skip the ledger write. The send already happened,
    so the row must be delivered, not resent.
    """
    import asyncio
    from gateway.platforms.base import SendResult

    sent = []

    async def send_then_cancel(**kwargs):
        sent.append(kwargs["content"])
        asyncio.current_task().cancel()
        return SendResult(success=True, message_id="362092")

    adapter = _LedgerAdapter(send_then_cancel)
    event = _telegram_event()
    with pytest.raises(asyncio.CancelledError):
        await adapter.send_final_ledgered(
            event, "agent:main:telegram:dm:2027045491:113596", "landed text", {}, reply_to=None,
        )

    assert sent == ["landed text"]
    row = _row(dl.compute_obligation_id(
        "agent:main:telegram:dm:2027045491:113596", "m-queued", "landed text"))
    assert row is not None
    assert row["state"] == "delivered"
    assert row["attempts"] == 0


@pytest.mark.asyncio
async def test_cancel_during_send_leaves_attempting_for_ambiguous_recovery():
    """A cancel that lands inside the transport must not invent a delivery.

    The platform may have accepted the request. Leaving the row attempting keeps the
    boot sweep's duplicate-marked redelivery instead of a silent second copy or a
    false delivered mark.
    """
    import asyncio
    from gateway.platforms.base import SendResult

    sent = []

    async def send_and_raise_cancel(**kwargs):
        sent.append(kwargs["content"])
        raise asyncio.CancelledError()

    adapter = _LedgerAdapter(send_and_raise_cancel)
    event = _telegram_event(message_id="m-ambiguous")
    with pytest.raises(asyncio.CancelledError):
        await adapter.send_final_ledgered(
            event, "agent:main:telegram:dm:2027045491:113596", "maybe landed", {}, reply_to=None,
        )

    assert sent == ["maybe landed"]
    row = _row(dl.compute_obligation_id(
        "agent:main:telegram:dm:2027045491:113596", "m-ambiguous", "maybe landed"))
    assert row["state"] == "attempting"
    assert row["attempts"] == 0
    assert dl.sweep_recoverable() == []  # live owner: do not resend while this process still holds it


@pytest.mark.asyncio
async def test_concurrent_final_sends_settle_only_their_own_obligation():
    """One adapter serves many sessions. A cancel in one turn must settle that turn's row only."""
    import asyncio
    from gateway.platforms.base import SendResult

    release_other = asyncio.Event()
    other_started = asyncio.Event()

    async def send(**kwargs):
        if kwargs["content"] == "other text":
            other_started.set()
            await release_other.wait()
            raise ConnectionError("network down")
        await other_started.wait()
        asyncio.current_task().cancel()
        return SendResult(success=True, message_id="1")

    adapter = _LedgerAdapter(send)
    adapter._base._send_with_retry_body = lambda chat_id, content, **kw: send(content=content)
    key_a = "agent:main:telegram:dm:2027045491:113596"
    key_b = "agent:main:telegram:dm:2027045491:345546"
    other = asyncio.create_task(adapter.send_final_ledgered(
        _telegram_event(message_id="m-other"), key_b, "other text", {}, reply_to=None))
    with pytest.raises(asyncio.CancelledError):
        await adapter.send_final_ledgered(
            _telegram_event(message_id="m-landed"), key_a, "landed text", {}, reply_to=None)
    assert _row(dl.compute_obligation_id(key_a, "m-landed", "landed text"))["state"] == "delivered"
    assert _row(dl.compute_obligation_id(key_b, "m-other", "other text"))["state"] == "attempting"
    release_other.set()
    with pytest.raises(ConnectionError):
        await other


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [False, True])
async def test_cancel_after_captured_send_preserves_accounting_and_settlement(success, open_gateway_ledger):
    """Captured results are counted before cancellation, without caller failure handling."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from gateway.platforms.base import SendResult
    from hermes_cli.observability import shared_metrics_gateway as metrics

    async def send_then_cancel(**kwargs):
        asyncio.current_task().cancel()
        return SendResult(
            success=success,
            error=None if success else "Flood control exceeded. Retry in 30 seconds",
        )

    adapter = _LedgerAdapter(send_then_cancel)
    adapter._base._send_with_retry_body = lambda chat_id, content, **kw: send_then_cancel(content=content)
    key = "agent:main:telegram:dm:2027045491:113596"
    refused = []

    async def on_refused(result, transport):
        refused.append(result)

    # A worker may finish before the event loop observes the pending cancel.
    # Force that legal ordering, with real ledger writes on a real worker, so
    # the assertion cannot pass merely because a cancelled future won the race.
    with ThreadPoolExecutor(max_workers=1) as worker, \
            patch.object(dl, "mark_failed", wraps=dl.mark_failed) as mark_failed, \
            patch.object(metrics, "_submit") as submit_metrics:
        def submit_and_finish(executor, func, *args):
            result = worker.submit(func, *args).result(timeout=5)
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            loop.call_soon(lambda: None if future.cancelled() else future.set_result(result))
            return future

        with patch.object(asyncio.get_running_loop(), "run_in_executor", submit_and_finish):
            send = asyncio.create_task(adapter.send_final_ledgered(
                _telegram_event(message_id="m-refused"), key, "refused text", {}, reply_to=None,
                on_refused=on_refused))
            with pytest.raises(asyncio.CancelledError):
                await send
    row = _row(dl.compute_obligation_id(key, "m-refused", "refused text"))
    assert row is not None
    assert row["state"] == ("delivered" if success else "attempting")
    assert row["attempts"] == 0
    mark_failed.assert_not_called()
    assert refused == []
    delivery_metrics = [
        call for call in submit_metrics.call_args_list
        if len(call.args) >= 5 and call.args[2] is metrics._record_delivery
    ]
    assert len(delivery_metrics) == 1
    assert delivery_metrics[0].args[4].success is success


@pytest.mark.asyncio
async def test_blocking_outbound_stamp_cannot_strand_a_delivered_ledger(open_gateway_ledger):
    """A slow transcript stamp must not sit between send success and ledger finalization."""
    import asyncio
    import threading
    from gateway.platforms.base import SendResult

    gate = threading.Event()
    started = threading.Event()

    def block_record(*_args, **_kwargs):
        started.set()
        if not gate.wait(timeout=5):
            raise TimeoutError("stamp gate was not released")
        return True

    async def send(**kwargs):
        return SendResult(success=True, message_id="362092")

    adapter = _LedgerAdapter(send)
    adapter._base._session_store = type("Store", (), {
        "record_outbound_platform_message": staticmethod(block_record),
        "_outbound_stamp_tasks": set(),
    })()
    event = _telegram_event()
    event._transcript_message_uid = "row-1"  # type: ignore[attr-defined]
    key = "agent:main:telegram:dm:2027045491:113596"
    try:
        await asyncio.wait_for(adapter.send_final_ledgered(
            event, key, "landed text", {}, reply_to=None,
        ), timeout=2)
    finally:
        gate.set()
        tasks = list(getattr(adapter._base._session_store, "_outbound_stamp_tasks", ()))
        if tasks:
            await asyncio.wait(tasks, timeout=2)
    row = _row(dl.compute_obligation_id(key, "m-queued", "landed text"))
    assert row is not None
    assert row["state"] == "delivered"
    await asyncio.sleep(0)
    assert started.is_set()
