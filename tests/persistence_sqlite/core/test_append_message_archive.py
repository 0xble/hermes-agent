"""Rejected user input is durable display history, never active model replay."""

import os

import pytest

from persistence.sqlite._state.errors import CompressionSessionClosedError, SessionTurnLeaseLostError
from persistence.sqlite.conversation._store.messages import (
    append_message,
    get_messages,
    get_messages_as_conversation,
    get_resume_conversations,
)
from persistence.sqlite.conversation._store.sessions import create_session, end_session
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


@pytest.fixture
def store(tmp_path):
    handle = open_persistence(profile_scope(home=tmp_path))
    yield handle
    handle.close()


@pytest.fixture
def db(store):
    holder = raw_holder(store)
    create_session(holder, "s", "cli")
    return holder


def test_archived_append_preserves_identity_and_live_history(db):
    append_message(db, "s", "user", "previous ask")
    append_message(db, "s", "assistant", "previous answer")
    replay_before = get_messages_as_conversation(db, "s")
    resume_before = get_resume_conversations(db, "s")[0]
    uid = "a" * 32
    row_id = append_message(db, 
        "s", "user", "rejected needle", archived=True, message_uid=uid,
        timestamp=1700000000.5, platform_message_id="platform-123",
        display_kind="text", display_metadata={"source": "test"},
    )
    assert get_messages_as_conversation(db, "s") == replay_before
    rows = get_messages(db, "s", include_compacted=True)
    assert [row["content"] for row in rows] == ["previous ask", "previous answer", "rejected needle"]
    row = rows[-1]
    assert row["id"] == row_id
    assert row["message_uid"] == uid
    assert row["timestamp"] == 1700000000.5
    assert row["platform_message_id"] == "platform-123"
    assert row["display_kind"] == "text"
    assert row["display_metadata"] == {"source": "test"}
    flags = db._conn.execute("SELECT active, compacted FROM messages WHERE id = ?", (row_id,)).fetchone()
    assert tuple(flags) == (0, 1)
    model, display = get_resume_conversations(db, "s")
    assert model == resume_before
    assert display[-1]["content"] == "rejected needle"


def test_archived_append_keeps_session_closed_guard(db):
    end_session(db, "s", "compression")
    with pytest.raises(CompressionSessionClosedError):
        append_message(db, "s", "user", "rejected", archived=True)
    assert get_messages(db, "s", include_compacted=True) == []


def test_archived_append_keeps_turn_lease_guard(db, store):
    stale = f"pid={os.getpid()}:turn=stale"
    owner = f"pid={os.getpid()}:turn=owner"
    assert store.coordination.try_acquire_turn_lease(session_id="s", holder=stale, ttl_seconds=5)
    store.coordination.release_turn_lease(session_id="s", holder=stale)
    assert store.coordination.try_acquire_turn_lease(session_id="s", holder=owner, ttl_seconds=5)
    with pytest.raises(SessionTurnLeaseLostError):
        append_message(db, "s", "user", "rejected", archived=True, turn_lease_holder=stale)
    assert get_messages(db, "s", include_compacted=True) == []
    store.coordination.release_turn_lease(session_id="s", holder=owner)
