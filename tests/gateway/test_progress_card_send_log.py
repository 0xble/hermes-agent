"""Temporary progress and status cards log what became of their message ids."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock


import pytest

from gateway.config import Platform
from gateway.platforms.base import SendResult
from gateway.session import SessionSource
from gateway.status_delivery import StatusDelivery
from gateway.turn_context import TurnContext

KEY = "agent:main:telegram:dm:1:7"


def _ctx(cleanup=True):
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="1", thread_id="7")
    return TurnContext(source=source, session_key=KEY, run_generation=4, _run_still_current=lambda: True,
                       _cleanup_progress=cleanup)


def _cards(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Progress card send:")]


async def _send(delivery, adapter, result):
    adapter.send = AsyncMock(return_value=result)
    await delivery.send(adapter, "1", "lifecycle", "Working", {})


def _delivery(ctx, adapter):
    return StatusDelivery(ctx, lambda: adapter)


@pytest.mark.asyncio
async def test_tracked_card_is_logged_with_its_id(caplog):
    caplog.set_level(logging.INFO, logger="gateway.run")
    ctx, adapter = _ctx(), SimpleNamespace()
    await _send(_delivery(ctx, adapter), adapter, SendResult(success=True, message_id="55"))

    assert ctx._cleanup_msg_ids == ["55"]
    (line,) = _cards(caplog)
    assert f"session={KEY} generation=4 event=lifecycle success=True message_id=55 outcome=tracked reason=-" in line


@pytest.mark.asyncio
async def test_card_whose_receipt_lands_after_cleanup_is_logged_late_deleted(caplog):
    caplog.set_level(logging.INFO, logger="gateway.run")
    ctx, adapter = _ctx(), SimpleNamespace(delete_message=AsyncMock(return_value=True))
    delivery = _delivery(ctx, adapter)
    delivery.cleaned = True
    await _send(delivery, adapter, SendResult(success=True, message_id="56"))
    await asyncio.gather(*delivery.tasks)

    assert ctx._cleanup_msg_ids == []
    adapter.delete_message.assert_awaited_once_with("1", "56")
    assert "outcome=cleaned-late-deleted" in _cards(caplog)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("result, reason", [
    (SendResult(success=True, message_id=None), "no_message_id"),
    (SendResult(success=True, deferred=True), "deferred_to_outbox"),
    (SendResult(success=True, raw_response={"skipped": True}), "provider_skipped"),
    (SendResult(success=False, error="flood_control:9"), "send_failed"),
    (None, "no_result"),
])
async def test_card_without_a_usable_id_is_logged_skipped_with_the_reason(caplog, result, reason):
    caplog.set_level(logging.INFO, logger="gateway.run")
    ctx, adapter = _ctx(), SimpleNamespace()
    await _send(_delivery(ctx, adapter), adapter, result)

    assert ctx._cleanup_msg_ids == []
    (line,) = _cards(caplog)
    assert f"outcome=skipped reason={reason}" in line


@pytest.mark.asyncio
async def test_send_fenced_off_by_a_stale_turn_is_logged_skipped(caplog):
    caplog.set_level(logging.INFO, logger="gateway.run")
    ctx, adapter = _ctx(), SimpleNamespace(send=AsyncMock())
    delivery = _delivery(ctx, adapter)
    delivery.closed = True
    await delivery.send(adapter, "1", "lifecycle", "Working", {})

    adapter.send.assert_not_awaited()
    assert "outcome=skipped reason=not_live" in _cards(caplog)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [
    SendResult(success=True, message_id="61", raw_response={"message_ids": ["61", "62"]}),
    SendResult(success=False, raw_response={
        "partial_overflow": True, "last_message_id": "62", "continuation_message_ids": ("62",),
        "delivered_message_ids": ("61", "62"),
    }),
])
async def test_telegram_chunk_receipts_track_every_delivered_card(caplog, result):
    caplog.set_level(logging.INFO, logger="gateway.run")
    ctx, adapter = _ctx(), SimpleNamespace()
    await _send(_delivery(ctx, adapter), adapter, result)

    assert ctx._cleanup_msg_ids == ["61", "62"]
    (line,) = _cards(caplog)
    assert f"success={result.success}" in line
    assert "message_ids=61,62" in line and "outcome=tracked" in line


@pytest.mark.asyncio
async def test_late_card_is_not_logged_as_deleted_when_delete_refuses(caplog):
    caplog.set_level(logging.INFO, logger="gateway.run")
    ctx, adapter = _ctx(), SimpleNamespace(delete_message=AsyncMock(return_value=False))
    delivery = _delivery(ctx, adapter)
    delivery.cleaned = True
    await _send(delivery, adapter, SendResult(success=True, message_id="56"))
    await asyncio.gather(*delivery.tasks)

    (line,) = _cards(caplog)
    assert "outcome=cleaned-late-delete-failed reason=delete_refused" in line


@pytest.mark.asyncio
async def test_tool_progress_bubble_send_is_logged_and_cleanup_off_is_not_tracked(caplog):
    from gateway.run_turn_runner import TurnRunner

    caplog.set_level(logging.INFO, logger="gateway.run")
    for cleanup, tracked, outcome in ((True, ["77"], "outcome=tracked"), (False, [], "reason=cleanup_off")):
        caplog.clear()
        ctx = _ctx(cleanup)
        runner = object.__new__(TurnRunner)
        runner._ctx = ctx
        adapter = SimpleNamespace(send=AsyncMock(return_value=SendResult(success=True, message_id="77")))
        await runner._send_progress_text(SimpleNamespace(adapter=adapter), "Working")
        assert ctx._cleanup_msg_ids == tracked
        assert "event=tool_progress" in _cards(caplog)[0] and outcome in _cards(caplog)[0]


@pytest.mark.asyncio
async def test_the_send_log_never_breaks_a_send_from_a_context_without_turn_identity(caplog):
    from gateway.run_turn_runner import TurnRunner

    caplog.set_level(logging.INFO, logger="gateway.run")
    ctx = SimpleNamespace(source=SimpleNamespace(chat_id="1"), _progress_reply_to=None,
                          _progress_metadata=None, _cleanup_progress=False)
    runner = object.__new__(TurnRunner)
    setattr(runner, "_ctx", ctx)  # the partial context older progress tests build
    adapter = SimpleNamespace(send=AsyncMock(return_value=SendResult(success=True, message_id="78")))
    await runner._send_progress_text(SimpleNamespace(adapter=adapter), "Working")

    adapter.send.assert_awaited_once()
    assert "session=None generation=None event=tool_progress" in _cards(caplog)[0]


@pytest.mark.asyncio
async def test_overflow_edit_cancelled_mid_split_logs_and_keeps_landed_continuations_for_cleanup(caplog):
    """The real Telegram split edit, cancelled after continuation 1 landed, leaves no orphan."""
    import queue
    import time

    from plugins.platforms.telegram.adapter import TelegramAdapter
    from gateway.config import PlatformConfig
    from gateway.run_turn_progress import GatewayTurnProgressMixin

    caplog.set_level(logging.INFO, logger="gateway.run")
    sends = []

    async def send_message(**kwargs):
        sends.append(kwargs)
        if len(sends) == 2:
            raise asyncio.CancelledError
        return SimpleNamespace(message_id=100 + len(sends))

    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="fake-token", typing_indicator=False))
    adapter._bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message),
                                   edit_message_text=AsyncMock(return_value=True))
    ctx = _ctx()
    ctx._progress_metadata, ctx._progress_reply_to = {}, None
    ctx.progress_grouping, ctx.progress_queue = "edit", queue.Queue()
    ctx.agent_holder = [SimpleNamespace(is_interrupted=False)]
    ctx.last_progress_msg, ctx.repeat_count, ctx.last_was_terminal_block = [None], [0], [False]
    loop = GatewayTurnProgressMixin()
    loop._ctx = ctx
    st = loop._progress_edit_state(adapter)

    with pytest.raises(asyncio.CancelledError):
        await loop._edit_progress_message(st, "7", "word " * 2200)

    assert ctx._cleanup_msg_ids == ["101"]
    (line,) = _cards(caplog)
    assert "event=tool_progress_overflow" in line and "outcome=tracked" in line and "message_ids=101" in line


@pytest.mark.asyncio
async def test_late_multi_id_receipt_is_deleted_in_one_batch_call(caplog):
    caplog.set_level(logging.INFO, logger="gateway.run")
    ids = ["61", "62", "63"]
    adapter = SimpleNamespace(delete_message=AsyncMock(return_value=True),
                              delete_messages=AsyncMock(return_value={"61": True, "62": False, "63": True}))
    ctx = _ctx()
    delivery = _delivery(ctx, adapter)
    delivery.cleaned = True
    await _send(delivery, adapter, SendResult(success=True, message_id="61", raw_response={"message_ids": ids}))
    await asyncio.gather(*delivery.tasks)

    adapter.delete_messages.assert_awaited_once_with("1", ids)
    adapter.delete_message.assert_not_awaited()
    (line,) = _cards(caplog)
    assert "outcome=cleaned-late-delete-failed reason=62:delete_refused" in line
