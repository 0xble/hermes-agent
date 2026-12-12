"""Outbound platform ids attach to the exact persisted assistant row."""

from __future__ import annotations

import json

from persistence.sqlite.conversation._store.messages import append_messages_batch
from persistence.sqlite.conversation._store.sessions import create_session
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


def test_message_uid_selects_the_exact_duplicate_reply(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    try:
        db = raw_holder(store)
        create_session(db, "session", "telegram")
        first = {"role": "assistant", "content": "same answer"}
        second = {"role": "assistant", "content": "same answer"}
        append_messages_batch(db, "session", [first, second])

        assert store.messages.record_outbound_platform_message(
            "session", "telegram-2", "same answer", message_uid=second["message_uid"],
        ) is True

        rows = db._conn.execute(  # type: ignore[union-attr]
            "SELECT message_uid, platform_message_id FROM messages WHERE session_id = ? ORDER BY id",
            ("session",),
        ).fetchall()
    finally:
        store.close()

    assert [tuple(row) for row in rows] == [
        (first["message_uid"], None),
        (second["message_uid"], "telegram-2"),
    ]


def test_outbound_anchor_merges_once_with_the_first_receipt(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    try:
        db = raw_holder(store)
        create_session(db, "session", "telegram")
        row = {"role": "assistant", "content": "reply", "display_metadata": {"kept": True}}
        append_messages_batch(db, "session", [row])
        for receipt in ("first", "duplicate"):
            assert store.messages.record_outbound_platform_message(
                "session", receipt, "", message_uid=row["message_uid"], metadata={"reply_anchor": receipt})
        actual = db._conn.execute(
            "SELECT platform_message_id, display_metadata FROM messages WHERE message_uid = ?",
            (row["message_uid"],)).fetchone()
        assert actual[0] == "first"
        assert json.loads(actual[1]) == {"kept": True, "reply_anchor": "first"}
    finally:
        store.close()


def test_missing_message_uid_does_not_content_match(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    try:
        db = raw_holder(store)
        create_session(db, "session", "telegram")
        append_messages_batch(db, "session", [{"role": "assistant", "content": "same answer"}])
        assert store.messages.record_outbound_platform_message("session", "telegram-1", "same answer") is False
    finally:
        store.close()


def test_message_uid_ignores_inactive_compaction_copy(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    try:
        db = raw_holder(store)
        create_session(db, "session", "telegram")
        row = {"role": "assistant", "content": "same answer"}
        append_messages_batch(db, "session", [row])
        uid = row["message_uid"]
        db._conn.execute(  # type: ignore[union-attr]
            "UPDATE messages SET active = 0 WHERE session_id = ? AND message_uid = ?",
            ("session", uid),
        )
        db._conn.commit()  # type: ignore[union-attr]
        active = {"role": "assistant", "content": "same answer", "message_uid": uid}
        append_messages_batch(db, "session", [active])

        assert store.messages.record_outbound_platform_message(
            "session", "telegram-active", "different delivered text", message_uid=uid,
        ) is True
        rows = db._conn.execute(  # type: ignore[union-attr]
            "SELECT active, platform_message_id FROM messages WHERE session_id = ? ORDER BY id",
            ("session",),
        ).fetchall()
    finally:
        store.close()

    assert [tuple(row) for row in rows] == [(0, None), (1, "telegram-active")]
