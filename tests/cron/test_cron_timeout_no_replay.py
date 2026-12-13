"""Ambiguous standalone sends must never become reconnect replay candidates."""
import asyncio
import concurrent.futures
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.config import Platform
import cron.scheduler_delivery as delivery
from cron import scheduler_delivery_reconnect as reconnect


@pytest.mark.parametrize("thread_fallback", [False, True])
def test_ambiguous_standalone_timeout_is_not_replayed(monkeypatch, thread_fallback):
    fields = {name: None for name in delivery._TargetDelivery.__dataclass_fields__}
    fields.update(job={"id": "timeout-job"}, platform=Platform.TELEGRAM,
                  platform_name="telegram", chat_id="42", thread_id=None,
                  live_error="send_path_degraded", transport=None,
                  pconfig=SimpleNamespace())
    target = delivery._TargetDelivery(**fields)
    queued = []
    monkeypatch.setattr(delivery._sched, "_interpreter_shutting_down", lambda *args: False)
    monkeypatch.setattr(delivery, "_get_standalone_send_timeout", lambda: 1)
    monkeypatch.setattr(reconnect, "queue_for_live_reconnect",
                        lambda *args, **kwargs: queued.append(args))

    def run(coro):
        coro.close()
        if thread_fallback:
            raise RuntimeError("asyncio.run() cannot be called from a running event loop")
        raise TimeoutError()

    monkeypatch.setattr(asyncio, "run", run)
    pool = MagicMock()
    if thread_fallback:
        def submit(_context, _run, coro):
            coro.close()
            future = MagicMock()
            future.result.side_effect = TimeoutError()
            return future

        pool.submit.side_effect = submit
        monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", lambda **kwargs: pool)
    target_errors, delivery_errors = [], []
    delivery._deliver_standalone(target, "answer", [], target_errors, delivery_errors)
    assert "may still be in flight" in target_errors[0]
    assert queued == []
    if thread_fallback:
        pool.shutdown.assert_called_once_with(wait=False)


@pytest.mark.parametrize("timed_out_payload", [0, 1, 2, 3])
def test_timeout_preserves_only_unattempted_payloads(monkeypatch, timed_out_payload):
    from gateway import delivery_ledger as ledger
    from gateway.copy_blocks import wrap_copy_block

    fields = {name: None for name in delivery._TargetDelivery.__dataclass_fields__}
    fields.update(job={"id": "multipart-timeout"}, platform=Platform.TELEGRAM,
                  platform_name="telegram", chat_id="42", thread_id=None,
                  live_error="send_path_degraded", transport=None,
                  pconfig=SimpleNamespace())
    target = delivery._TargetDelivery(**fields)
    copies, media = ["first copy", "second copy"], [("attachment.png", "image")]
    attempted = []

    async def send(platform, config, chat_id, content, **kwargs):
        attempted.append((content, kwargs["media_files"]))
        if len(attempted) - 1 == timed_out_payload:
            raise TimeoutError
        return {}

    monkeypatch.setattr("gateway.outbound.send._send_to_platform", send)
    queue = MagicMock(wraps=reconnect.queue_for_live_reconnect)
    monkeypatch.setattr(reconnect, "queue_for_live_reconnect", queue)
    target_errors, delivery_errors = [], []
    assert delivery._deliver_standalone(target, "answer", media, target_errors,
                                        delivery_errors, copy_blocks=copies)
    assert "_delivery_deferred_targets" not in target.job

    assert len(attempted) == timed_out_payload + 1
    from tests.fixtures.storage_holder import raw_holder
    ledger.pending_retries()  # the ledger creates its table on first use; a run that owed nothing never used it
    with ledger._store() as ledger_store, raw_holder(ledger_store)._read_ctx() as conn:
        recovered = [tuple(row) for row in conn.execute("SELECT content, state FROM delivery_obligations")]
    remaining_copies = copies[max(0, timed_out_payload):]
    assert recovered == [(wrap_copy_block(block), "failed") for block in remaining_copies]
    if timed_out_payload < 3:
        queue.assert_called_once()
        assert queue.call_args.args[1:3] == ("", media)
        assert queue.call_args.kwargs["copy_blocks"] == remaining_copies
        row_label = "row" if len(remaining_copies) == 1 else "rows"
        assert f"queued {len(remaining_copies)} delivery {row_label} for telegram:42" in delivery_errors[-1]
        assert "1 attachment(s) not queued" in delivery_errors[-1]
    else:
        queue.assert_not_called()
    assert "may still be in flight" in target_errors[0]


def test_a_real_sender_timeout_on_a_copy_block_keeps_the_untouched_suffix(monkeypatch):
    """Through the real standalone sender: the timed-out block is not replayed, later blocks are."""
    import gateway.outbound.send as smt
    from gateway import delivery_ledger as ledger
    from gateway.copy_blocks import wrap_copy_block

    async def send_to_platform(platform, pconfig, chat_id, message, **kwargs):
        if message == "first copy":
            await asyncio.Event().wait()  # only the send timeout ends it
        return {"success": True}

    monkeypatch.setattr(smt, "_send_to_platform", send_to_platform)
    monkeypatch.setattr(delivery._sched, "_interpreter_shutting_down", lambda *args: False)
    monkeypatch.setattr(delivery, "_get_standalone_send_timeout", lambda: 0.05)
    fields = {name: None for name in delivery._TargetDelivery.__dataclass_fields__}
    fields.update(job={"id": "real-timeout"}, platform=Platform.TELEGRAM, platform_name="telegram",
                  chat_id="42", thread_id=None, live_error="send_path_degraded", transport=None,
                  pconfig=SimpleNamespace(extra={}))
    target = delivery._TargetDelivery(**fields)
    target_errors, delivery_errors = [], []
    assert delivery._deliver_standalone(target, "answer", [], target_errors, delivery_errors,
                                        copy_blocks=["first copy", "second copy"])
    assert target.standalone_in_flight and "may still be in flight" in target_errors[0]
    from tests.fixtures.storage_holder import raw_holder
    with ledger._store() as ledger_store, raw_holder(ledger_store)._read_ctx() as conn:
        recovered = [tuple(row) for row in conn.execute("SELECT content, state FROM delivery_obligations")]
    assert recovered == [(wrap_copy_block("second copy"), "failed")]
    assert "_delivery_deferred_targets" not in target.job
