"""An operator can disable Telegram typing while leaving progress enabled."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.adapter import TelegramAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_configured_typing_flag_reaches_the_bot_api(enabled):
    config = PlatformConfig.from_dict({"enabled": True, "typing_indicator": enabled})
    adapter = TelegramAdapter(config)
    adapter._bot = SimpleNamespace(send_chat_action=AsyncMock())
    await adapter.send_typing("12345", metadata={"thread_id": "123"})
    assert adapter._bot.send_chat_action.await_count == int(enabled)
