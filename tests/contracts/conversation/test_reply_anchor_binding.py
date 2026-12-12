"""A delivered reply anchor identifies exactly one active assistant row in the profile."""

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId

ANCHOR = "hx-1234567890abcdef"
META = {"reply_anchor": ANCHOR, "reply_anchor_chat": "42"}
FIRST = SessionId("first")
OTHER = SessionId("other")


def test_reply_anchor_requires_a_valid_delivered_assistant_row(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(session_id=FIRST, source="telegram"))
    repo = store.messages
    repo.append(FIRST, NewMessage(role="user", content="hello", platform_message_id="8", display_metadata=META))
    repo.append(FIRST, NewMessage(role="assistant", content="draft", display_metadata=META))
    repo.append(FIRST, NewMessage(role="assistant", content="archived", platform_message_id="9",
                                 display_metadata=META), archived=True)
    assert repo.reply_anchor_binding(ANCHOR) is None
    repo.append(FIRST, NewMessage(role="assistant", content="no chat", platform_message_id="10",
                                 display_metadata={"reply_anchor": ANCHOR}))
    assert repo.reply_anchor_binding(ANCHOR) is None
    repo.append(FIRST, NewMessage(role="assistant", content="invalid name", platform_message_id="11",
                                 display_metadata={**META, "reply_anchor": "bad"}))
    assert repo.reply_anchor_binding("bad") is None


def test_reply_anchor_is_unique_across_live_sessions_but_not_other_profiles(backend, scope_a, scope_b):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(session_id=FIRST, source="telegram"))
    repo = store.messages
    (result,) = repo.append_batch(FIRST, [NewMessage(role="assistant", content="sent")]).outcomes
    assert result.message_uid
    record = repo.record_outbound_platform_message
    assert not record(FIRST, "12", "sent", metadata=META)
    assert repo.reply_anchor_binding(ANCHOR) is None
    assert record(FIRST, "12", "sent", message_uid=result.message_uid, metadata=META)
    assert record(FIRST, "13", "sent", message_uid=result.message_uid, metadata={**META, "reply_anchor_chat": "99"})
    expected = {"anchor": ANCHOR, "chat_id": "42", "platform_message_id": "12",
                "session_id": FIRST, "message_row_id": result.id}
    assert repo.reply_anchor_binding(ANCHOR) == expected

    other = backend.open(scope_b)
    other.sessions.create(NewSession(session_id=OTHER, source="telegram"))
    duplicate = NewMessage(role="assistant", content="same name", platform_message_id="14", display_metadata=META)
    other.messages.append(OTHER, duplicate)
    assert other.messages.reply_anchor_binding(ANCHOR)["platform_message_id"] == "14"
    assert repo.reply_anchor_binding(ANCHOR) == expected

    store.sessions.create(NewSession(session_id=OTHER, source="telegram"))
    row_id = repo.append(OTHER, duplicate)
    assert repo.reply_anchor_binding(ANCHOR) is None
    assert repo.deactivate_message(OTHER, row_id)
    assert repo.reply_anchor_binding(ANCHOR) == expected
