"""Real SQLite privacy canaries. These also run with stdlib unittest."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agent.incognito import incognito_scope, register_session
from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import DelegationDelivery, NewMessage, ReplaceMode, RewindTargetUnavailable
from persistence.conversation.sessions import NewSession, ReplaceSessionConfig
from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


CANARY = "PRIVATE_STATE_CANARY_7f34b86ad20c"


class IncognitoStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="incognito-state-", dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.db = open_persistence(profile_scope(home=self.home))
        self.addCleanup(self.db.close)
        self.raw = raw_holder(self.db)
        self.sid = "incognito-saved-prefix"
        self.db.sessions.create(NewSession(session_id=self.sid, source="cli", system_prompt="saved prompt"))
        self.message_id = self.db.messages.append(self.sid, NewMessage(role="user", content="saved prefix"))
        self.db.sessions.set_title(self.sid, "saved title")
        self.addCleanup(register_session, self.sid, False)

    def assertNoCanaryOnDisk(self):
        # Inspect open WAL, before close/checkpoint can hide an accidental write.
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertNotIn(CANARY.encode(), path.read_bytes(), str(path))

    def snapshot(self):
        return tuple(self.raw._conn.iterdump())

    def mutations(self):
        db, sid = self.db, self.sid
        msg = NewMessage(role="user", content=CANARY)
        private_route = json.dumps({"session_id": sid, "preview": CANARY})
        return [
            lambda: db.sessions.create(NewSession(session_id=sid, source="cli", model=CANARY, system_prompt=CANARY)),
            lambda: db.sessions.create(NewSession(session_id="incognito-child", source="cli", parent_session_id=sid,
                                                  system_prompt=CANARY)),
            lambda: db.messages.append(sid, NewMessage(role="assistant", content=CANARY, reasoning=CANARY,
                                                       api_content=CANARY)),
            lambda: db.messages.append_batch(sid, [msg]),
            lambda: db.messages.append_delegation_delivery(
                sid, DelegationDelivery(content=CANARY, metadata={"delegation_id": "private-delegation"})),
            lambda: db.messages.replace_transcript(sid, [msg], ReplaceMode.DESTRUCTIVE),
            lambda: db.sessions.update_system_prompt(sid, CANARY),
            lambda: db.sessions.update_tool_pin(sid, [{"name": CANARY}]),
            lambda: db.sessions.set_title(sid, CANARY),
            lambda: db.sessions.touch_activity(sid, description=CANARY),
            lambda: db.sessions.replace_session_config(sid, ReplaceSessionConfig(model_config={"key": CANARY},
                                                                                 model=CANARY)),
            lambda: db.sessions.update_model(sid, CANARY),
            lambda: db.messages.set_message_api_content(sid, self.message_id, "saved prefix", CANARY),
            lambda: db.messages.set_user_message_content(sid, self.message_id, CANARY),
            lambda: db.coordination.fail_handoff(session_id=sid, error=CANARY),
            lambda: db.routing.upsert_routing_entry("private-key", private_route),
            lambda: db.routing.replace_routing_entries({"private-key": private_route}),
            lambda: db.usage.queue_usage(sid, UsageDelta(tokens=TokenCounts(input_tokens=1),
                                                         route=BillingRoute(model=CANARY, billing_provider=CANARY))),
            lambda: db.usage.flush_usage(),
            lambda: db.usage.record_auxiliary_usage(sid, "title", model=CANARY, tokens=TokenCounts(input_tokens=1)),
            lambda: db.lineage.publish_compression_child(
                sid, CompressionChild(session_id="private-rotation", source="cli", system_prompt=CANARY), [msg],
                require_compression_lease=False),
            lambda: db.coordination.try_acquire_compression_lock(session_id=sid, holder=CANARY),
            lambda: db.coordination.try_acquire_turn_lease(session_id=sid, holder=CANARY),
            # The rewind refuses typed (nothing was rewound) instead of answering a rewind it withheld.
            lambda: self.assertRaises(RewindTargetUnavailable, db.messages.rewind_user_turn, sid, -1),
            lambda: db.sessions.end(sid, CANARY),
            lambda: db.sessions.delete(sid, media_root=str(self.home / "media")),
        ]

    def exercise_private_mutations(self, scope):
        before = self.snapshot()
        with scope:
            for mutation in self.mutations():
                with self.subTest(operation=mutation.__code__.co_firstlineno):
                    mutation()
                    self.assertEqual(before, self.snapshot())
                    self.assertNoCanaryOnDisk()
            self.assertEqual(self.saved_messages()[0]["content"], "saved prefix")
        self.assertNoCanaryOnDisk()
        self.raw._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.assertNoCanaryOnDisk()

    def saved_messages(self):
        return [message.as_openai_message() for message in self.db.messages.read_conversation(self.sid)]

    def test_turn_context_blocks_before_sqlite_and_preserves_prefix(self):
        self.exercise_private_mutations(incognito_scope())

    def test_registered_session_blocks_delayed_callbacks_without_context(self):
        register_session(self.sid)
        self.exercise_private_mutations(contextlib.nullcontext())

    def test_registered_session_withholds_every_session_scoped_write_verb(self):
        """A session registered private, with no turn scope, leaves every SQLite row unchanged."""
        from persistence.core.errors import AuthorityRefusal
        db, sid, media = self.db, self.sid, str(self.home / "media")
        exclusive = "incognito-exclusive"
        register_session(sid)
        register_session(exclusive)
        self.addCleanup(register_session, exclusive, False)
        before = self.snapshot()
        verbs = [
            lambda: db.sessions.patch_model_config(sid, {"key": CANARY}),
            lambda: db.sessions.set_archived(sid, True),
            lambda: db.sessions.set_pinned(sid, True),
            lambda: db.sessions.set_hidden(sid, True),
            lambda: db.sessions.reopen(sid),
            lambda: db.sessions.promote_to_reset(sid),
            lambda: db.sessions.retire_undrained_queue_rows(sid),
            lambda: db.sessions.retitle_canonical_bot_chat(sid, CANARY),
            lambda: db.sessions.discard_unadmitted(sid, media_root=media),
            lambda: db.sessions.delete_if_empty(sid, media_root=media),
            lambda: db.sessions.delete_many([sid], media_root=media),
            lambda: self.assertRaises(AuthorityRefusal, db.sessions.create_exclusive, exclusive, source="cli",
                                      system_prompt=CANARY),
            lambda: db.messages.clear_transcript(sid),
            lambda: db.messages.set_latest_matching_message_display_kind(
                sid, role="user", content="saved prefix", display_kind=CANARY),
            lambda: db.messages.set_reaction(sid, self.message_id, CANARY, author="user"),
            lambda: db.messages.take_unseen_reactions(sid),
            lambda: db.messages.compact(sid, [NewMessage(role="user", content=CANARY)]),
            lambda: db.messages.record_compression_cooldown(sid, 1.0, CANARY),
            lambda: db.lineage.increment_compression_overload_streak(sid),
            lambda: db.lineage.reopen_orphaned_compression(sid),
            lambda: db.usage.set_billing_route(sid, provider=CANARY, base_url=CANARY),
            lambda: db.coordination.refresh_turn_lease(session_id=sid, holder=CANARY),
            lambda: db.coordination.release_turn_lease(session_id=sid, holder=CANARY),
            lambda: db.coordination.request_handoff(session_id=sid, platform=CANARY),
        ]
        for verb in verbs:
            with self.subTest(operation=verb.__code__.co_firstlineno):
                verb()
                self.assertEqual(before, self.snapshot())
                self.assertNoCanaryOnDisk()
        self.assertEqual(self.saved_messages()[0]["content"], "saved prefix")

    def test_mixed_routing_preserves_private_prefix_and_saves_normal_rows(self):
        routing = self.db.routing
        saved = json.dumps({"session_id": self.sid, "preview": "saved", "active_turn_token": "saved-token"})
        routing.upsert_routing_entry("private-key", saved)
        register_session(self.sid)
        normal = json.dumps({"session_id": "normal", "preview": "normal preview"})
        routing.replace_routing_entries({
            "private-key": json.dumps({"session_id": self.sid, "preview": CANARY}),
            "normal-key": normal,
        })
        self.assertEqual(routing.load_routing_entries().get("private-key"), saved)
        self.assertEqual(routing.load_routing_entries().get("normal-key"), normal)
        self.assertFalse(routing.clear_routing_active_turn("private-key", "saved-token"))
        routing.replace_routing_entries({"normal-key": normal})
        self.assertEqual(routing.load_routing_entries().get("private-key"), saved)
        self.assertNoCanaryOnDisk()

    def test_flag_boundary_cannot_race_an_admitted_commit(self):
        import threading
        entered, release, attempted, enabled = (threading.Event() for _ in range(4))
        failures = []

        def write(conn):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test writer was not released")
            conn.execute("UPDATE sessions SET title = 'before on' WHERE id = ?", (self.sid,))

        def writer():
            try:
                self.raw._execute_write(write, session_ids=(self.sid,))
            except Exception as exc:
                failures.append(exc)

        def turn_on():
            attempted.set()
            register_session(self.sid)
            enabled.set()

        worker = threading.Thread(target=writer)
        toggle = threading.Thread(target=turn_on)
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            toggle.start()
            self.assertTrue(attempted.wait(5))
            self.assertFalse(enabled.wait(0.05))
        finally:
            release.set()
            worker.join(5)
            if toggle.ident is not None:
                toggle.join(5)
        self.assertFalse(worker.is_alive())
        self.assertFalse(toggle.is_alive())
        self.assertFalse(failures)
        self.assertTrue(enabled.is_set())
        self.db.sessions.set_title(self.sid, CANARY)
        self.assertEqual(self.db.sessions.get(self.sid).title, "before on")
        self.assertNoCanaryOnDisk()

    def test_privacy_reads_and_logging_do_not_wait_for_an_admitted_commit(self):
        import logging
        import threading
        import time

        from agent.incognito import install_logging_filter, is_incognito
        entered, release = threading.Event(), threading.Event()

        def write(conn):
            entered.set()
            release.wait(5)
            conn.execute("UPDATE sessions SET title = 'held' WHERE id = ?", (self.sid,))

        worker = threading.Thread(target=self.raw._execute_write, args=(write,))
        install_logging_filter()
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            started = time.monotonic()
            self.assertFalse(is_incognito(self.sid))
            logging.getLogger(__name__).info("public diagnostic while a commit is held")
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.db.sessions.get(self.sid).title, "held")

    def test_new_private_session_is_never_inserted(self):
        with incognito_scope():
            self.db.sessions.create(NewSession(session_id="private-new", source="cli", system_prompt=CANARY))
            self.assertEqual(self.db.messages.append("private-new", NewMessage(role="user", content=CANARY)), 0)
            self.db.state_meta.set("private-key", CANARY)
            self.db.state_meta.transaction(lambda cursor: cursor.set("private-cursor", CANARY))
        self.assertIsNone(self.db.sessions.get("private-new"))
        self.assertNoCanaryOnDisk()

    def test_privacy_lookup_failure_skips_callback_and_hides_exception(self):
        before = self.snapshot()
        callback = mock.Mock(side_effect=AssertionError("must not run"))
        with mock.patch("agent.incognito.is_incognito", side_effect=RuntimeError(CANARY)):
            with self.assertLogs("hermes_state_incognito", level="WARNING") as logs:
                self.assertEqual(self.raw._execute_write(callback, skip_result=0), 0)
        callback.assert_not_called()
        self.assertNotIn(CANARY, "\n".join(logs.output))
        self.assertEqual(before, self.snapshot())

    def test_queued_private_metadata_does_not_flush_after_off(self):
        with incognito_scope():
            self.db.usage.queue_usage(self.sid, UsageDelta(tokens=TokenCounts(input_tokens=4),
                                                           route=BillingRoute(model=CANARY)))
        self.assertFalse(self.raw._token_queue)
        self.assertTrue(self.db.usage.flush_usage())
        self.assertNoCanaryOnDisk()
        self.db.messages.append(self.sid, NewMessage(role="assistant", content="normal after off"))
        self.assertEqual(self.saved_messages()[-1]["content"], "normal after off")


if __name__ == "__main__":
    unittest.main()
