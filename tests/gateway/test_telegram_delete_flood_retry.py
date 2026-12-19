"""Only a confirmed deletion can release the local progress owner."""
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.adapter import TelegramAdapter


@pytest.mark.asyncio
async def test_flood_refused_delete_keeps_owner_until_actual_retry():
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="fixture"))
    adapter._bot = MagicMock()
    adapter._bot.delete_message = AsyncMock(return_value=True)
    key = ("4242", "", "progress")
    adapter._status_message_ids[key] = "55"
    adapter._record_send_flood_cooldown("4242", 240.0)
    tasks = set(adapter._background_tasks)
    assert await adapter.delete_message_confirmed("4242", "55") is False
    adapter._bot.delete_message.assert_not_awaited()
    assert adapter._status_message_ids[key] == "55"
    assert set(adapter._background_tasks) == tasks
    adapter.__dict__["_telegram_send_cooldown_until"].clear()
    assert await adapter.delete_message("4242", "55") is True
    adapter._bot.delete_message.assert_awaited_once_with(chat_id=4242, message_id=55)
    assert key not in adapter._status_message_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [True, False])
@pytest.mark.parametrize("again", [True, False])
async def test_short_flood_allows_one_delete_retry_after_the_deadline(batch, again, tmp_path):
    from telegram.error import RetryAfter

    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="fixture"))
    adapter._update_receipt_dir = tmp_path
    adapter._bot = MagicMock()
    key = ("4242", "", "progress")
    adapter._status_message_ids[key] = "55"
    attempts = []

    async def remove(**_kwargs):
        attempts.append(adapter._send_flood_cooldown_remaining("4242"))
        if len(attempts) == 1 or again:
            raise RetryAfter(timedelta(milliseconds=50))
        return True

    adapter._bot.delete_message = adapter._bot.delete_messages = remove
    if batch:
        outcome = await adapter.delete_messages("4242", ["55", "56"])
        assert outcome == {"55": not again, "56": not again}
    else:
        assert await adapter.delete_message("4242", "55") is (not again)
    assert attempts == [None, None]
    assert (key in adapter._status_message_ids) is again
    assert (adapter._send_flood_cooldown_remaining("4242") is not None) is again


@pytest.mark.asyncio
async def test_message_only_long_retry_does_not_use_the_short_fallback(tmp_path):
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="fixture"))
    adapter._update_receipt_dir = tmp_path
    adapter._bot = MagicMock()
    adapter._bot.delete_message = AsyncMock(side_effect=RuntimeError("Too many requests: retry after 180"))
    assert await adapter.delete_message("4242", "55") is False
    adapter._bot.delete_message.assert_awaited_once()
    assert adapter._send_flood_cooldown_remaining("4242") > 170
