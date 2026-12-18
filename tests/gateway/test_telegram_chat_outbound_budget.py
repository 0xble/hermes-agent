"""Exercise Telegram's shared chat slot, tool cleanup and typing through the real adapter."""

import asyncio
import datetime as dt
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.telegram.adapter import TelegramAdapter


def _adapter(**bot_methods) -> TelegramAdapter:
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    adapter._rich_messages_enabled = False
    adapter._rich_send_disabled = True
    adapter._bot = MagicMock()
    adapter._bot.send_chat_action = AsyncMock(return_value=True)
    adapter._bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=1))
    adapter._bot.edit_message_text = AsyncMock(return_value=MagicMock())
    for name, value in bot_methods.items():
        setattr(adapter._bot, name, value)
    return adapter


@pytest.mark.asyncio
async def test_concurrent_typing_loops_share_one_chat_budget():
    """Thirty sessions' typing loops in one private chat make ONE chat action, not thirty: typing is
    budgeted per chat and shed when that budget is spent, never per session or queued."""
    adapter = _adapter()
    await asyncio.gather(*(adapter.send_typing("12345", metadata={"thread_id": str(n)}) for n in range(30)))
    assert adapter._bot.send_chat_action.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("production_slot", [False, True])
async def test_concurrent_topics_keep_each_reply_and_progress_without_typing(production_slot):
    adapter = _adapter(delete_messages=AsyncMock(return_value=True))
    adapter.config.typing_indicator = False
    seen = []
    reserved = []
    arrivals = []
    reserve = adapter._hold_chat_outbound_slot

    def record_slot(chat_id):
        reserved.append(asyncio.get_running_loop().time())
        reserve(chat_id)

    adapter._hold_chat_outbound_slot = record_slot
    ready = asyncio.Event()

    async def send(**kw):
        arrivals.append(asyncio.get_running_loop().time())
        seen.append((kw["message_thread_id"], kw["text"]))
        if len(seen) == 1:
            await ready.wait()
        return SimpleNamespace(message_id=len(seen))

    adapter._bot.send_message.side_effect = send
    # Exercise the real slot and the first-send/queued-send race on one shared chat.
    if not production_slot:
        adapter._telegram_chat_outbound_slot_secs = 0.03

    async def turn(thread):
        meta = {"thread_id": str(thread)}
        await adapter.send_typing("12345", metadata=meta)
        progress = await adapter.send("12345", "working", metadata=meta)
        assert progress.success and progress.message_id
        reply = await adapter.send("12345", "done", metadata=meta)
        assert reply.success and reply.message_id
        assert await adapter.delete_messages("12345", [progress.message_id]) == {progress.message_id: True}

    turns = [asyncio.create_task(turn(thread)) for thread in range(2, 8)]
    await asyncio.sleep(0)
    ready.set()
    await asyncio.wait_for(asyncio.gather(*turns), 21 if production_slot else 10)
    for thread in range(2, 8):
        assert [body for tid, body in seen if tid == thread] == ["working", "done"]
    # The native slot starts before formatting, so transport arrival times include variable preparation.
    assert len(seen) == len(reserved) == 12
    minimum = 0.995 if production_slot else 0.025
    assert all(b - a >= minimum for a, b in pairwise(reserved)), reserved
    if production_slot:
        assert all(b - a >= 0.95 for a, b in pairwise(arrivals)), arrivals
    adapter._bot.send_chat_action.assert_not_awaited()
    assert adapter._bot.delete_messages.await_count == 6


@pytest.mark.asyncio
async def test_bubble_cleanup_uses_one_batch_request_per_hundred_ids():
    adapter = _adapter(delete_messages=AsyncMock(return_value=True))
    ids = [str(n) for n in range(1, 151)]
    outcome = await adapter.delete_messages("2027045491", ids)
    assert adapter._bot.delete_messages.await_count == 2
    assert all(outcome[mid] for mid in ids)


@pytest.mark.asyncio
async def test_batch_cleanup_flood_refusal_keeps_every_id_for_retry(tmp_path):
    from telegram.error import RetryAfter

    adapter = _adapter(delete_messages=AsyncMock(side_effect=RetryAfter(dt.timedelta(seconds=900))))
    adapter._update_receipt_dir = tmp_path
    outcome = await adapter.delete_messages("2027045491", ["1", "2", "3"])
    assert outcome == {"1": False, "2": False, "3": False}
    assert adapter._send_flood_cooldown_remaining("2027045491") > 800
