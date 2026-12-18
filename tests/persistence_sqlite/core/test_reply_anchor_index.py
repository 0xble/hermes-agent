"""Reply-anchor binding: bounded seek on read-only handles, every deny case, and the offline upgrade."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from tests.persistence_sqlite.core.test_hermes_state import SessionDB
from gateway.reply_anchor import anchor_metadata
from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX
from persistence.sqlite._schema import _ensure_small_reply_anchor_index, build_reply_anchor_index


NAME = "hx-0123456789abcdef"
META = json.dumps({"reply_anchor": NAME, "reply_anchor_chat": "42"})


def _anchored(db, sid, *, message_id="123", chat="42"):
    row = {"role": "assistant", "content": "reply"}
    db.append_messages_batch(sid, [row])
    assert db.store.messages.record_outbound_platform_message(
        sid, message_id, "", message_uid=row["message_uid"], metadata=anchor_metadata({"name": NAME, "chat_id": chat}))
    return row["message_uid"]


def _legacy_store(path, count):
    """A store written before the index: 1 receipt, 1 malformed row and *count* other anchors."""
    with closing(SessionDB(db_path=path)) as db:
        db.create_session("s", "telegram", chat_id="42")
        db.create_session("other", "telegram", chat_id="99")
        conn = db._conn
        assert conn is not None
        conn.execute("DROP INDEX IF EXISTS idx_messages_reply_anchor")
        noise = [json.dumps({"reply_anchor": f"hx-{i:016x}", "reply_anchor_chat": "42"}) for i in range(1, count)]
        conn.executemany(
            "INSERT INTO messages(session_id, role, timestamp, platform_message_id, display_metadata) "
            "VALUES ('s','assistant',1,'123',?)",
            [(META,), ("not JSON",)] + [(meta,) for meta in noise],
        )


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "state.db"
    with closing(SessionDB(db_path=path)) as db:
        db.create_session("s", "telegram", chat_id="42")
        yield db, path


def _bind(path):
    with closing(SessionDB(db_path=path, read_only=True)) as reader:
        return reader.store.messages.reply_anchor_binding(NAME)


def test_read_only_binding_is_one_index_seek_on_hit_and_miss(tmp_path):
    path = tmp_path / "state.db"
    _legacy_store(path, 1500)
    with closing(SessionDB(db_path=path)) as db, closing(SessionDB(db_path=path, read_only=True)) as reader:
        conn = reader._conn
        assert conn is not None
        conn.set_progress_handler(lambda: 1, 2000)
        try:
            binding = reader.store.messages.reply_anchor_binding(NAME)
            assert binding and (binding["session_id"], binding["chat_id"]) == ("s", "42")
            assert reader.store.messages.reply_anchor_binding("hx-eeeeeeeeeeeeeeee") is None
        finally:
            conn.set_progress_handler(None, 0)
        # A newly written receipt for the same name in another chat makes it ambiguous.
        _anchored(db, "other", message_id="456", chat="99")
        assert reader.store.messages.reply_anchor_binding(NAME) is None
        assert db._conn is not None
        db._conn.execute("UPDATE messages SET active = 0 WHERE session_id = 's'")
        binding = reader.store.messages.reply_anchor_binding(NAME)
        assert binding and (binding["chat_id"], binding["platform_message_id"]) == ("99", "456")


DENY = {
    "malformed JSON": "UPDATE messages SET display_metadata = 'broken' WHERE id = :id",
    "chat is not a string": "UPDATE messages SET display_metadata = "
                            "json_set(display_metadata, '$.reply_anchor_chat', json('true')) WHERE id = :id",
    "blank chat": "UPDATE messages SET display_metadata = "
                  "json_set(display_metadata, '$.reply_anchor_chat', '') WHERE id = :id",
    "synthetic message id": "UPDATE messages SET platform_message_id = 'kanban-wake:1' WHERE id = :id",
    "inactive": "UPDATE messages SET active = 0 WHERE id = :id",
    "compacted": "UPDATE messages SET compacted = 1 WHERE id = :id",
    "summary row": "UPDATE messages SET _compressed_summary = 1 WHERE id = :id",
    "foreign source": "UPDATE sessions SET source = 'slack' WHERE id = 's'",
    "conflicting session chat": "UPDATE sessions SET chat_id = '7' WHERE id = 's'",
    "missing session": "UPDATE messages SET session_id = 'gone' WHERE id = :id",
    "retired session": f"INSERT INTO state_meta(key, value) VALUES ('{RETIRED_PREFIX}s', '1')",
    "duplicate elsewhere": "INSERT INTO messages(session_id, role, timestamp, platform_message_id, display_metadata) "
                           "SELECT 'other', role, timestamp, platform_message_id, display_metadata "
                           "FROM messages WHERE id = :id",
}


@pytest.mark.parametrize("case", sorted(DENY))
def test_unprovable_binding_denies(store, case):
    db, path = store
    db.create_session("other", "telegram", chat_id="42")
    _anchored(db, "s")
    binding = _bind(path)
    assert binding and binding["session_id"] == "s"
    assert db._conn is not None
    db._conn.execute("PRAGMA foreign_keys = OFF")
    db._conn.execute(DENY[case], {"id": binding["message_row_id"]})
    assert _bind(path) is None


def test_legacy_session_without_chat_still_binds(store):
    db, path = store
    db.create_session("legacy", "telegram")
    _anchored(db, "legacy")
    binding = _bind(path)
    assert binding and (binding["session_id"], binding["chat_id"]) == ("legacy", "42")


def _rotate_with_receipt_in_tail(db):
    db.append_message("s", role="user", content="before")
    watermark = db.get_active_message_watermark("s")
    uid = _anchored(db, "s")
    db.publish_compression_child(
        parent_session_id="s", child_session_id="child", source="telegram",
        messages=[{"role": "user", "content": "summary", "_compressed_summary": True}],
        watermark=watermark, require_compression_lease=False)
    return uid


def test_compression_tail_copy_binds_the_continuation(store):
    db, path = store
    uid = _rotate_with_receipt_in_tail(db)
    binding = _bind(path)
    assert binding and binding["session_id"] == "child"
    assert db._conn is not None
    row = db._conn.execute("SELECT message_uid FROM messages WHERE id = ?", (binding["message_row_id"],)).fetchone()
    assert row[0] == uid


@pytest.mark.parametrize("message_id, chat", [
    ("0", "42"), ("00", "42"), ("000123", "42"), ("１２３", "42"),
    ("123", "0"), ("123", "-0"), ("123", "00"), ("123", "-042"),
])
def test_noncanonical_receipts_deny_even_without_session_chat(store, message_id, chat):
    db, path = store
    db.create_session("legacy", "telegram")
    _anchored(db, "legacy", message_id=message_id, chat=chat)
    assert _bind(path) is None


@pytest.mark.parametrize("uid", [None, "", "  "])
def test_compression_copies_need_a_shared_identity(store, uid):
    db, path = store
    _rotate_with_receipt_in_tail(db)
    assert db._conn is not None
    updated = db._conn.execute("UPDATE messages SET message_uid = ? WHERE platform_message_id = '123'", (uid,))
    assert updated.rowcount == 2
    assert _bind(path) is None


def test_copy_outside_the_compression_chain_denies(store):
    db, path = store
    _rotate_with_receipt_in_tail(db)
    db.create_session("reset", "telegram", chat_id="42", parent_session_id="s", model_config={"_reset_from": "s"})
    assert db._conn is not None
    db._conn.execute(
        "INSERT INTO messages(session_id, role, timestamp, platform_message_id, display_metadata, message_uid) "
        "SELECT 'reset', role, timestamp, platform_message_id, display_metadata, message_uid FROM messages "
        "WHERE session_id = 'child' AND platform_message_id IS NOT NULL")
    assert _bind(path) is None


def test_large_upgrade_admission_neither_scans_nor_waits_for_writer(tmp_path):
    path = tmp_path / "state.db"
    _legacy_store(path, 2200)
    with closing(sqlite3.connect(path)) as writer, closing(sqlite3.connect(path, timeout=0)) as startup:
        writer.execute("BEGIN IMMEDIATE")
        startup.set_progress_handler(lambda: 1, 1000)
        _ensure_small_reply_anchor_index(startup.cursor(), path)
        assert not startup.in_transaction
        assert writer.in_transaction


@pytest.mark.platforms("linux", "macos", "windows")
def test_large_upgrade_defers_and_offline_build_refuses_any_holder(tmp_path, caplog):
    path = tmp_path / "state.db"
    _legacy_store(path, 2200)
    with closing(SessionDB(db_path=path)) as db:
        assert db.store.messages.reply_anchor_binding(NAME) is None
    assert str(path) in caplog.text and "build_reply_anchor_index" in caplog.text
    assert _bind(path) is None

    raw = sqlite3.connect(path)
    raw.execute("SELECT count(*) FROM messages").fetchone()
    with pytest.raises(RuntimeError, match="this process"):
        build_reply_anchor_index(path)
    raw.close()

    # The holder reports its own pid: a Windows venv python.exe is a launcher whose child
    # interpreter, not Popen.pid, opens the database.
    holder = subprocess.Popen(
        [sys.executable, "-c", "import os, sqlite3, sys; c = sqlite3.connect(sys.argv[1]); "
         "c.execute('SELECT 1 FROM messages LIMIT 1').fetchone(); print(os.getpid(), flush=True); sys.stdin.read()",
         str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout is not None
        holder_pid = int(holder.stdout.readline())
        with pytest.raises(RuntimeError, match=rf"pid {holder_pid}\b"):
            build_reply_anchor_index(path)
    finally:
        holder.communicate("")

    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        build_reply_anchor_index(path, budget_seconds=0)
    assert _bind(path) is None

    build_reply_anchor_index(path)
    binding = _bind(path)
    assert binding and binding["platform_message_id"] == "123"
