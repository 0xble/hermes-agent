"""A deleted private topic must not strand a completed Telegram reply."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.base import SendResult
from persistence_assembly import open_persistence, profile_scope
from plugins.platforms.telegram.adapter import TelegramAdapter
from tests.fixtures.storage_seed import seed_session


@pytest.mark.asyncio
async def test_deleted_private_topic_delivers_final_at_chat_root():
    from telegram.error import BadRequest

    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    send_message = AsyncMock(side_effect=[
        BadRequest("Message thread not found"),
        BadRequest("Message thread not found"),
        SimpleNamespace(message_id=120),
    ])
    adapter._bot = SimpleNamespace(send_message=send_message)
    result = await adapter._send_with_retry(
        chat_id="2027045491", content="Completed response", reply_to="150565",
        metadata={
            "notify": True, "thread_id": "150565",
            "telegram_reply_to_message_id": "150565",
            "telegram_dm_topic_reply_fallback": True,
        },
    )
    assert result.success is True
    assert result.message_id == "120"
    assert send_message.await_count == 3
    assert all((c.kwargs.get("message_thread_id") or c.kwargs.get("direct_messages_topic_id")) == 150565
               for c in send_message.await_args_list[:2])
    root = send_message.await_args_list[2].kwargs
    assert root["reply_to_message_id"] is None
    assert root.get("message_thread_id") is None and root.get("direct_messages_topic_id") is None
    assert root["text"].startswith("Recovered response from a deleted Telegram topic:")
    assert result.raw_response["thread_fallback"] is True
    assert str(result.raw_response["requested_thread_id"]) == "150565"
    assert adapter.is_dm_topic_stale("2027045491", "150565") is True

    send_message.reset_mock(side_effect=True)
    send_message.side_effect = BadRequest("Message thread not found")
    interim = await adapter.send(
        chat_id="2027045491", content="Interim commentary", reply_to="150565",
        metadata={"_interim_send": True, "thread_id": "150565",
                  "telegram_reply_to_message_id": "150565", "telegram_dm_topic_reply_fallback": True},
    )
    assert not interim.success
    assert send_message.await_count == 2
    assert all((c.kwargs.get("message_thread_id") or c.kwargs.get("direct_messages_topic_id")) == 150565
               for c in send_message.await_args_list)


@pytest.mark.asyncio
async def test_partial_final_recovers_without_repeating_text_and_interim_stays_in_topic():
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    adapter.send = AsyncMock(side_effect=[
        SendResult(success=False, error="Bad Request: message thread not found",
                   raw_response={"partial_overflow": True, "delivered_chunks": 1,
                                 "total_chunks": 2, "undelivered_chunks": ("SECOND",)}),
        SendResult(success=True, message_id="root-notice"),
        SendResult(success=False, error="Bad Request: message thread not found"),
        SendResult(success=False, error="Bad Request: message thread not found"),
    ])
    metadata = {
        "notify": True, "thread_id": "150565", "telegram_reply_to_message_id": "150565",
        "telegram_dm_topic_reply_fallback": True,
    }
    result = await adapter._send_with_retry(
        "2027045491", "FIRST SECOND", reply_to="150565", metadata=metadata)
    assert result.success is True
    root = adapter.send.await_args_list[1].kwargs
    assert root["content"] == (
        "A response was partially delivered before its Telegram topic was deleted. "
        "The complete response remains in Hermes session history."
    )
    assert root["reply_to"] is None
    assert "thread_id" not in root["metadata"]

    interim = await adapter._send_with_retry(
        "2027045491", "Interim commentary", metadata={**metadata, "_interim_send": True})
    assert interim.success is False
    assert all(call.kwargs.get("metadata", {}).get("thread_id") == "150565"
               for call in adapter.send.await_args_list[2:])


@pytest.mark.asyncio
async def test_deleted_private_topic_final_prunes_only_its_stale_binding(tmp_path):
    """Stops a recovered final from leaving the deleted topic's binding in state.db, where inbound
    recovery keeps steering the chat's next messages back to the dead thread."""
    from telegram.error import BadRequest

    chat_id, deleted_topic, live_topic = "2027045491", "150565", "150999"
    db = open_persistence(profile_scope(home=tmp_path))
    try:
        for thread_id in (deleted_topic, live_topic):
            seed_session(db, f"session-{thread_id}", "telegram", user_id=chat_id)
            db.routing.bind_topic(
                chat_id=chat_id, thread_id=thread_id, user_id=chat_id,
                session_key=f"agent:main:telegram:dm:{chat_id}:{thread_id}", session_id=f"session-{thread_id}",
            )
        adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
        adapter.set_session_store(SimpleNamespace(_db=db, persistence=db))
        adapter._bot = SimpleNamespace(send_message=AsyncMock(side_effect=[
            BadRequest("Message thread not found"),
            BadRequest("Message thread not found"),
            SimpleNamespace(message_id=120),
        ]))

        result = await adapter._send_with_retry(
            chat_id=chat_id, content="Completed response", reply_to=deleted_topic,
            metadata={
                "notify": True, "thread_id": deleted_topic,
                "telegram_reply_to_message_id": deleted_topic,
                "telegram_dm_topic_reply_fallback": True,
            },
        )

        assert result.success is True
        assert db.routing.get_topic_binding(chat_id=chat_id, thread_id=deleted_topic) is None
        assert db.routing.get_topic_binding(chat_id=chat_id, thread_id=live_topic) is not None
    finally:
        db.close()
