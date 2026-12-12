"""Inherited turn context cannot attribute unrelated transport confirmations."""

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from gateway.reply_latency import bind_agent_start, current_receipt, delivery_scope
from tests.gateway.test_reply_latency_logs import event, records
from tests.gateway.test_telegram_progress_literals import _telegram


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("destination", ["chat", "thread", "same"])
@pytest.mark.parametrize("path", ["send", "rich", "overflow"])
async def test_worker_send_to_another_destination_cannot_stamp_turn(caplog, scoped, destination, path):
    from model_tools import _run_async
    from gateway.outbound.send import _dispatch_on_gateway_loop

    caplog.set_level("INFO", logger="gateway.reply_latency")
    adapter = _telegram("always" if path == "rich" else "never")
    incoming = event(adapter, "inbound", "77")
    bind_agent_start(incoming)
    receipt = current_receipt()
    runner = SimpleNamespace(_gateway_loop=asyncio.get_running_loop())
    chat = "other-chat" if destination == "chat" else "chat"
    metadata = {"thread_id": "88" if destination == "thread" else "77"}

    def worker():
        make_coro = (lambda: adapter._edit_overflow_split(
            chat, "123", "word " * 1500, finalize=False, metadata=metadata)) if path == "overflow" else (
                lambda: adapter.send(chat, "unrelated", metadata=metadata))
        return _run_async(_dispatch_on_gateway_loop(runner, make_coro, "test send"))

    with delivery_scope(receipt, "text_send") if scoped else nullcontext():
        result = await asyncio.to_thread(worker)
    assert result.success
    if scoped and destination == "same":
        assert len([r for r in records(caplog) if r["event"] == "first_reply"]) == 1
        assert result.raw_response["reply_latency_confirmed_at"] == receipt.last_delivery_at
        return
    assert not [r for r in records(caplog) if r["event"] == "first_reply"]
    assert receipt.last_delivery_at is None
    assert "reply_latency_confirmed_at" not in (result.raw_response or {})


def test_receipt_log_directory_is_created_once(monkeypatch, tmp_path):
    from pathlib import Path
    from gateway.reply_latency import record_admitted

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    directory = tmp_path / "logs" / "reply-latency"
    directory.parent.mkdir()
    mkdir = Path.mkdir
    creations = []

    def counted(path, *args, **kwargs):
        if path == directory:
            creations.append(path)
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", counted)
    incoming = event(_telegram("never"), "inbound")
    bind_agent_start(incoming)
    record_admitted(incoming)
    assert len(creations) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("same_destination", [False, True])
async def test_outbox_sweep_cannot_borrow_scheduling_turn_receipt(caplog, tmp_path, same_destination):
    from gateway import outbox

    caplog.set_level("INFO", logger="gateway.reply_latency")
    adapter = _telegram("never")
    bind_agent_start(event(adapter, "inbound", "77"))
    receipt = current_receipt()
    store = outbox.Outbox(tmp_path)
    row = store.enqueue("another-turn", "send", {
        "chat_id": "chat" if same_destination else "other-chat", "content": "old reply",
        "metadata": {"thread_id": "77"},
    })
    assert store.begin_send(row)
    assert store.receipt(row, message_id=None, success=False, uncertain=False, retry_after=0.0)
    with delivery_scope(receipt, "text_send"):
        await outbox._schedule_retry(store, adapter)
    key = (store.identity, adapter.platform, None)
    task, _ = outbox._SWEEPS[key]
    await asyncio.wait_for(task, timeout=5)
    assert store.pending() == []
    assert store.all_rows()[0].state == "delivered"
    adapter._bot.send_message.assert_awaited_once()
    assert not [r for r in records(caplog) if r["event"] == "first_reply"]
    assert receipt.last_delivery_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("already_replied", [False, True])
async def test_outbox_redelivery_is_first_reply_of_the_input_it_answers(caplog, tmp_path, already_replied):
    """A reply deferred by a Telegram send outage still answers its input once redelivered."""
    from gateway import outbox
    from gateway.platforms.base import SendResult

    caplog.set_level("INFO", logger="gateway.reply_latency")
    adapter = _telegram("never")
    bind_agent_start(event(adapter, "inbound", "77"))
    receipt = current_receipt()
    receipt.replied = already_replied
    outbox.bind_turn(tmp_path, "turn-1")
    try:
        async def deferred(_payload):
            return SendResult(success=False, error="flood", retry_after=0.0)

        with delivery_scope(receipt, "text_send"):
            result = await outbox.deliver(adapter, "send", {"chat_id": "chat", "content": "late reply", "metadata": {"thread_id": "77"}}, deferred)
    finally:
        outbox.clear_turn()
    assert result.deferred
    assert not [r for r in records(caplog) if r["event"] == "first_reply"]

    store = outbox.Outbox(tmp_path)
    assert await outbox.recover(store, adapter, startup=False) == (1, 0)
    adapter._bot.send_message.assert_awaited_once()
    replies = [r for r in records(caplog) if r["event"] == "first_reply"]
    if already_replied:
        assert not replies
        return
    assert [(r["message_id"], r["chat_id"], r["thread_id"], r["turn_id"]) for r in replies] == [
        (receipt.identity["message_id"], "chat", "77", receipt.identity["turn_id"])]
    assert not receipt.replied  # the redelivery never touches the dead turn's live receipt


async def _drain(outbox, adapter, tmp_path):
    """Redeliver every deferred row, whether the retry sweep or this call gets to it."""
    store = outbox.Outbox(tmp_path)
    await outbox.recover(store, adapter, startup=False)
    for _ in range(100):
        if not [row for row in store.all_rows() if row.state in {"pending", "sending"}]:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("outbox rows were not redelivered")


async def _defer_sends(outbox, adapter, tmp_path, receipt, kind, texts, *, extra=None, top=None):
    from gateway.platforms.base import SendResult

    outbox.bind_turn(tmp_path, "turn-1")
    try:
        async def deferred(_payload):
            return SendResult(success=False, error="flood", retry_after=0.0)

        for text in texts:
            with delivery_scope(receipt, kind):
                assert (await outbox.deliver(adapter, "send", {"chat_id": "chat", "content": text, "metadata": {"thread_id": "77", **(extra or {})}, **(top or {})}, deferred)).deferred
    finally:
        outbox.clear_turn()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["progress_send", "interim_send"])
async def test_redelivered_non_final_send_is_not_a_first_reply(caplog, tmp_path, kind):
    from gateway import outbox

    caplog.set_level("INFO", logger="gateway.reply_latency")
    adapter = _telegram("never")
    bind_agent_start(event(adapter, "inbound", "77"))
    await _defer_sends(outbox, adapter, tmp_path, current_receipt(), kind, ["working on it"])
    await _drain(outbox, adapter, tmp_path)
    adapter._bot.send_message.assert_awaited_once()
    assert not [r for r in records(caplog) if r["event"] == "first_reply"]


@pytest.mark.asyncio
async def test_two_deferred_rows_of_one_turn_emit_one_first_reply(caplog, tmp_path):
    from gateway import outbox

    caplog.set_level("INFO", logger="gateway.reply_latency")
    adapter = _telegram("never")
    bind_agent_start(event(adapter, "inbound", "77"))
    await _defer_sends(outbox, adapter, tmp_path, current_receipt(), "text_send", ["part 1", "part 2"])
    await _drain(outbox, adapter, tmp_path)
    assert adapter._bot.send_message.await_count == 2
    assert len([r for r in records(caplog) if r["event"] == "first_reply"]) == 1


@pytest.mark.asyncio
async def test_live_first_reply_before_redelivery_is_not_repeated(caplog, tmp_path):
    from gateway import outbox
    from gateway.reply_latency import record_first_reply

    caplog.set_level("INFO", logger="gateway.reply_latency")
    adapter = _telegram("never")
    bind_agent_start(event(adapter, "inbound", "77"))
    receipt = current_receipt()
    await _defer_sends(outbox, adapter, tmp_path, receipt, "text_send", ["early"])
    record_first_reply(receipt, "later live send")
    await _drain(outbox, adapter, tmp_path)
    adapter._bot.send_message.assert_awaited_once()
    assert len([r for r in records(caplog) if r["event"] == "first_reply"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["outbound_class", "other_chat"])
async def test_redelivered_non_reply_payload_is_not_a_first_reply(caplog, tmp_path, variant):
    from gateway import outbox
    from gateway.platforms.base import OUTBOUND_PROGRESS, outbound_class

    caplog.set_level("INFO", logger="gateway.reply_latency")
    adapter = _telegram("never")
    bind_agent_start(event(adapter, "inbound", "77"))
    receipt = current_receipt()
    extra = None
    top = {"chat_id": "other-chat"} if variant == "other_chat" else None
    if variant == "outbound_class":
        with outbound_class(OUTBOUND_PROGRESS):
            await _defer_sends(outbox, adapter, tmp_path, receipt, "text_send", ["note"])
    else:
        await _defer_sends(outbox, adapter, tmp_path, receipt, "text_send", ["note"], extra=extra, top=top)
    await _drain(outbox, adapter, tmp_path)
    adapter._bot.send_message.assert_awaited_once()
    assert not [r for r in records(caplog) if r["event"] == "first_reply"]


@pytest.mark.asyncio
async def test_live_final_after_recovered_first_reply_is_not_repeated(caplog, tmp_path):
    from gateway import outbox
    from gateway.reply_latency import record_first_reply

    caplog.set_level("INFO", logger="gateway.reply_latency")
    adapter = _telegram("never")
    bind_agent_start(event(adapter, "inbound", "77"))
    receipt = current_receipt()
    await _defer_sends(outbox, adapter, tmp_path, receipt, "text_send", ["early"])
    await _drain(outbox, adapter, tmp_path)
    record_first_reply(receipt, "live final")
    assert len([r for r in records(caplog) if r["event"] == "first_reply"]) == 1


def test_interim_metadata_payload_is_not_final_text():
    from gateway.reply_latency import _is_final_text

    assert _is_final_text({"content": "x"})
    assert not _is_final_text({"content": "x", "metadata": {"_interim_send": True}})
    assert not _is_final_text({"content": "x", "_outbound_class": "progress"})
