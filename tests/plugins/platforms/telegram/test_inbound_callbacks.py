"""Check media intake and prompt identity at the Telegram adapter."""
from datetime import datetime, UTC
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.event import MessageType
from plugins.platforms.telegram import adapter as telegram


def message(**changes):
    values = dict(
        message_id=42, text=None, caption=None, date=datetime.now(UTC),
        chat=SimpleNamespace(id=100, type="private", title=None, full_name="Tester", is_forum=False),
        from_user=SimpleNamespace(id=1, full_name="Tester", first_name="Tester", is_bot=False),
        message_thread_id=7, is_topic_message=True, reply_to_message=None, quote=None,
        entities=[], caption_entities=[], api_kwargs={}, forum_topic_created=None,
        photo=None, video=None, audio=None, voice=None, document=None, sticker=None,
        media_group_id=None, chat_id=100,
    )
    values.update(changes)
    return SimpleNamespace(**values)


def update(msg=None, query=None):
    return SimpleNamespace(message=msg, effective_message=msg, callback_query=query, update_id=12)


@pytest.fixture
def adapter(monkeypatch):
    instance = telegram.TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    monkeypatch.setattr(instance, "_is_callback_user_authorized", lambda *args, **kwargs: True)
    monkeypatch.setattr(instance, "_is_user_authorized_from_message", lambda msg: True)
    instance._ensure_forum_commands = AsyncMock()
    if telegram.ParseMode is None:
        monkeypatch.setattr(telegram, "ParseMode", SimpleNamespace(HTML="HTML"))
    return instance


def key_for(adapter, msg):
    event = adapter._build_message_event(msg, MessageType.TEXT)
    event = adapter._apply_telegram_group_observe_attribution(event)
    return adapter._source_session_key(event.source)


@pytest.mark.asyncio
async def test_public_photo_uses_existing_cache_and_batch_route(adapter, monkeypatch):
    file_obj = SimpleNamespace(file_path="photo.jpg", download_as_bytearray=AsyncMock(return_value=bytearray(b"image")))
    photo = SimpleNamespace(get_file=AsyncMock(return_value=file_obj))
    cache = AsyncMock(return_value="/public/image.jpg")
    monkeypatch.setattr(telegram, "cache_image_from_bytes_async", cache)
    adapter._route_photo_event = AsyncMock()
    await adapter._handle_media_message(update(message(photo=[photo], caption="PUBLIC_CAPTION")), None)
    cache.assert_awaited_once_with(b"image", ext=".jpg")
    event = adapter._route_photo_event.call_args.args[1]
    assert event.media_urls == ["/public/image.jpg"]
    assert event.text == "PUBLIC_CAPTION" and event.message_type == MessageType.PHOTO
@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["0", "other"])
async def test_clarify_callbacks_keep_answers_functional(
    adapter, choice,
):
    from approval import clarify_gateway as clarify
    msg = message(text="SAMPLE_QUESTION")
    key = key_for(adapter, msg)
    clarify_id = f"clarify-{choice}"
    clarify.register(clarify_id, key, "SAMPLE_QUESTION", ["SAMPLE_CHOICE"])
    adapter._clarify_state[clarify_id] = telegram.ClarifyPrompt.from_sent(key, msg)
    query = SimpleNamespace(
        data=f"cl:{clarify_id}:{choice}", message=msg, from_user=msg.from_user,
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    try:
        await adapter._handle_callback_query(update(query=query), None)
        entry = clarify._entries[clarify_id]
        if choice == "0":
            assert entry.response == "SAMPLE_CHOICE" and entry.event.is_set()
            assert "SAMPLE_CHOICE" in query.answer.call_args.kwargs["text"]
        else:
            assert entry.awaiting_text and not entry.event.is_set()
            assert clarify_id in adapter._clarify_state
    finally:
        with clarify._lock:
            clarify._entries.pop(clarify_id, None)
            clarify._session_index.pop(key, None)


def picker_query(adapter, kind, session_key, *, prompt_id=42, callback_id=42, chat_id=100):
    callback = AsyncMock(return_value="Selected")
    state = {
        "msg_id": prompt_id, "session_key": session_key,
        "choices": [{"value": "enabled"}], "on_choice_selected": callback,
        "model_list": ["fixture-model"], "on_model_selected": callback,
        "selected_provider": "fixture-provider", "providers": [],
    }
    getattr(adapter, f"_{kind}_picker_state")["100"] = state
    msg = message(message_id=callback_id, message_thread_id=99, chat_id=chat_id)
    msg.chat.id = chat_id
    query = SimpleNamespace(
        data="cp:0" if kind == "choice" else "mc:0", message=msg,
        from_user=SimpleNamespace(id=2, first_name="Tester"),
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    return query, state, callback


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["model", "choice"])
async def test_picker_selection_uses_matching_prompt(adapter, kind):
    query, _state, callback = picker_query(adapter, kind, key_for(adapter, message()))
    await adapter._handle_callback_query(update(query=query), None)
    callback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["model", "choice"])
@pytest.mark.parametrize("mismatch", ["message", "chat"])
async def test_stale_picker_never_selects_or_consumes_a_newer_prompt(adapter, kind, mismatch):
    query, state, callback = picker_query(
        adapter, kind, key_for(adapter, message()),
        prompt_id=43 if mismatch == "message" else 42,
        chat_id=200 if mismatch == "chat" else 100,
    )
    await adapter._handle_callback_query(update(query=query), None)
    callback.assert_not_awaited()
    query.edit_message_text.assert_not_awaited()
    query.answer.assert_awaited_once()
    assert getattr(adapter, f"_{kind}_picker_state")["100"] is state


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["model", "choice"])
@pytest.mark.parametrize("callback_id", [None, True, "42"])
async def test_picker_without_a_real_message_id_is_unattributed_and_cannot_select(
    adapter, kind, callback_id,
):
    query, state, callback = picker_query(adapter, kind, key_for(adapter, message()), callback_id=callback_id)
    await adapter._handle_callback_query(update(query=query), None)
    callback.assert_not_awaited()
    query.edit_message_text.assert_not_awaited()
    query.answer.assert_awaited_once()
    assert getattr(adapter, f"_{kind}_picker_state")["100"] is state
