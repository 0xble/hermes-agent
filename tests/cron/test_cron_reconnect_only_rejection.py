"""A cron payload the live lane rejected as reconnect-only is not lost when standalone fails (#125363).

``send_path_degraded`` means the adapter that owns the connection will deliver after it reconnects.
The router raises that rejection (``DeliveryRouter._deliver_to_platform`` -> RuntimeError), so it
reaches the cron lane on the EXCEPTION arm of ``_deliver_via_live_adapter``. A satellite profile's
cron worker has no platform token, so the standalone fallback fails; the payload must then wait in
the delivery ledger for that adapter's post-reconnect sweep. Any other failure still falls through
to standalone exactly as before and queues nothing.
"""

import asyncio
import threading

import pytest

import cron.scheduler_delivery as sd
from gateway import delivery_ledger as dl
from gateway.config import GatewayConfig, Platform
from gateway.platforms.base import SendResult
from persistence_assembly import profile_scope


@pytest.fixture(autouse=True)
def _fresh_ledger(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setattr(dl, "_scope", lambda: profile_scope(home=home))
    monkeypatch.setattr(dl, "ledger_enabled", lambda config=None: True)
    monkeypatch.setattr(sd, "_maybe_mirror_cron_delivery", lambda *a, **k: None)


@pytest.fixture
def gateway_loop():
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)


def _deliver_through_router(monkeypatch, loop, *, live_error: str):
    """Run the live lane against a transport whose send is rejected with ``live_error`` (the router
    raises it), then the standalone lane on a token-less worker. Returns (standalone calls, errors)."""
    class Transport:
        adapter = type("Adapter", (), {"_owner_profile": "satellite"})()
        is_relay = False

        async def send(self, platform, chat_id, content, metadata=None):
            return SendResult(success=False, error=live_error, retryable=live_error == "send_path_degraded")

    fields = {name: None for name in sd._TargetDelivery.__dataclass_fields__}
    fields.update(job={"id": "job-1"}, platform=Platform.TELEGRAM, platform_name="telegram", chat_id="-100",
                  thread_id="42", transport=Transport(), config=GatewayConfig(), loop=loop,
                  target_adapters={}, mirror_text="", origin={})
    t = sd._TargetDelivery(**fields)
    standalone_calls = []
    monkeypatch.setattr(
        sd, "_standalone_send",
        lambda t, content, media: standalone_calls.append(content) or (None, "You must pass the token from BotFather"))
    target_errors, delivery_errors = [], []
    assert not sd._deliver_via_live_adapter(
        t, "the report", [], target_errors=target_errors, delivery_errors=delivery_errors, unverified_targets=[])
    reached_or_pending = sd._deliver_standalone(t, "the report", [], target_errors, delivery_errors)
    assert bool(reached_or_pending) == (live_error == "send_path_degraded")
    _deliver_through_router.last_job = t.job
    return standalone_calls, delivery_errors


def test_reconnect_only_rejection_survives_a_failed_standalone_for_the_sweep(monkeypatch, gateway_loop):
    monkeypatch.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "job-owner")
    standalone_calls, errors = _deliver_through_router(monkeypatch, gateway_loop, live_error="send_path_degraded")
    assert standalone_calls == ["the report"]  # standalone still gets its chance first
    assert any("queued 1 delivery row for telegram:-100:42" in e for e in errors)
    # A deferral the ledger will redeliver, so the cron queue does not tell the owner it failed.
    assert _deliver_through_router.last_job["_delivery_deferred_targets"] == ["telegram:-100:42"]
    claimed = dl.sweep_failed_for_runtime("telegram", profile="satellite")
    assert claimed[0]["routing_metadata"]["profile"] == "job-owner"
    assert [(row["chat_id"], row["thread_id"], row["content"]) for row in claimed] == [("-100", "42", "the report")]


def test_live_partial_failure_falls_back_only_to_undelivered_parts(monkeypatch, gateway_loop):
    class Transport:
        adapter = type("Adapter", (), {"_owner_profile": "satellite"})()
        is_relay = False

        def __init__(self):
            self.calls = []

        async def send(self, platform, chat_id, content, metadata=None):
            self.calls.append((content, metadata or {}))
            if content == "second":
                return SendResult(success=False, error="blocked")
            return SendResult(success=True, message_id=str(len(self.calls)))

    transport = Transport()
    fields = {name: None for name in sd._TargetDelivery.__dataclass_fields__}
    fields.update(job={"id": "job-partial"}, platform=Platform.TELEGRAM, platform_name="telegram", chat_id="-100",
                  thread_id="42", transport=transport, config=GatewayConfig(), loop=gateway_loop,
                  target_adapters={}, mirror_text="", origin={})
    t = sd._TargetDelivery(**fields)
    fallback_calls = []
    monkeypatch.setattr(
        sd, "_standalone_send",
        lambda _t, content, media, **kwargs: fallback_calls.append((content, kwargs.get("copy_block")))
        or ({"success": True}, None),
    )
    target_errors, delivery_errors = [], []
    assert not sd._deliver_via_live_adapter(
        t, "reply", [], target_errors=target_errors, delivery_errors=delivery_errors,
        unverified_targets=[], copy_blocks=["first", "second"],
    )
    sd._deliver_standalone(
        t, "", [], target_errors, delivery_errors, copy_blocks=["second"])
    assert [content for content, _metadata in transport.calls] == ["reply", "first", "second"]
    assert fallback_calls == [("second", True)]


def test_reconnect_queue_preserves_copy_block_markers_and_order(monkeypatch):
    fields = {name: None for name in sd._TargetDelivery.__dataclass_fields__}
    fields.update(job={"id": "job-copy-queue"}, platform=Platform.TELEGRAM, platform_name="telegram", chat_id="-100",
                  thread_id="42", transport=None, config=GatewayConfig(), loop=None,
                  target_adapters={}, mirror_text="", origin={}, live_error="send_path_degraded")
    t = sd._TargetDelivery(**fields)
    errors = []
    from cron.scheduler_delivery_reconnect import queue_for_live_reconnect

    queue_for_live_reconnect(t, "reply", [], errors, copy_blocks=["first", "second"])
    claimed = dl.sweep_failed_for_runtime("telegram", profile=None)
    # One row per logical message: a replay that fails one part retries only that part.
    assert sorted(row["content"] for row in claimed) == sorted([
        "reply", "[[copy]]\nfirst\n[[/copy]]", "[[copy]]\nsecond\n[[/copy]]"])
    assert len({row["obligation_id"] for row in claimed}) == 3


def test_reconnect_only_rejection_retries_live_before_standalone(monkeypatch, gateway_loop):
    """A reconnect-only refusal must keep the rich live lane in charge before fallback."""
    class Transport:
        adapter = type("Adapter", (), {"_owner_profile": "satellite"})()
        is_relay = False

        def __init__(self):
            self.calls = 0

        async def send(self, platform, chat_id, content, metadata=None):
            self.calls += 1
            if self.calls == 1:
                return SendResult(success=False, error="send_path_degraded", retryable=True)
            return SendResult(success=True, message_id="99")

    transport = Transport()
    fields = {name: None for name in sd._TargetDelivery.__dataclass_fields__}
    fields.update(job={"id": "job-retry"}, platform=Platform.TELEGRAM, platform_name="telegram", chat_id="-100",
                  thread_id="42", transport=transport, config=GatewayConfig(), loop=gateway_loop,
                  target_adapters={}, mirror_text="", origin={})
    t = sd._TargetDelivery(**fields)
    monkeypatch.setattr(sd, "_LIVE_RECONNECT_WAIT_BUDGET_SECS", 0.1, raising=False)
    monkeypatch.setattr(sd, "_LIVE_RECONNECT_BACKOFF_SECS", (0.001,), raising=False)
    standalone_calls = []
    monkeypatch.setattr(sd, "_standalone_send", lambda *args: standalone_calls.append(True) or ({"success": True}, None))

    target_errors, delivery_errors = [], []
    assert sd._deliver_via_live_adapter(
        t, "the rich report", [], target_errors=target_errors,
        delivery_errors=delivery_errors, unverified_targets=[])
    assert transport.calls == 2
    assert standalone_calls == []


def test_transient_fallback_marks_formatting_degraded(monkeypatch, gateway_loop):
    """Only a Telegram fallback after a transient live rejection is formatting-degraded."""
    class Transport:
        adapter = type("Adapter", (), {"_owner_profile": "satellite"})()
        is_relay = False

        async def send(self, platform, chat_id, content, metadata=None):
            return SendResult(success=False, error="send_path_degraded", retryable=True)

    job = {"id": "job-degraded"}
    fields = {name: None for name in sd._TargetDelivery.__dataclass_fields__}
    fields.update(job=job, platform=Platform.TELEGRAM, platform_name="telegram", chat_id="-100",
                  thread_id="42", transport=Transport(), config=GatewayConfig(), loop=gateway_loop,
                  target_adapters={}, mirror_text="", origin={})
    t = sd._TargetDelivery(**fields)
    monkeypatch.setattr(sd, "_LIVE_RECONNECT_WAIT_BUDGET_SECS", 0.0, raising=False)
    monkeypatch.setattr(sd, "_standalone_send", lambda *args: ({"success": True}, None))

    target_errors, delivery_errors = [], []
    assert not sd._deliver_via_live_adapter(
        t, "the report", [], target_errors=target_errors,
        delivery_errors=delivery_errors, unverified_targets=[])
    sd._deliver_standalone(t, "the report", [], target_errors, delivery_errors)
    assert job["_formatting_degraded_targets"] == ["telegram:-100:42"]


def test_formatting_degraded_receipt_is_persisted(monkeypatch):
    job = {"id": "job-receipt", "_formatting_degraded_targets": ["telegram:-100:42"]}
    persisted = {}
    monkeypatch.setattr("cron.jobs.update_job", lambda job_id, values: persisted.update(values))

    sd._record_delivery_verification(job, [])

    assert job["last_delivery_formatting_degraded"] == ["telegram:-100:42"]
    assert persisted["last_delivery_formatting_degraded"] == ["telegram:-100:42"]


def test_non_telegram_reconnect_rejection_falls_back_without_waiting(monkeypatch, gateway_loop):
    """Discord also reports send_path_degraded; its cron delivery keeps the immediate fallback."""
    class Transport:
        adapter = type("Adapter", (), {"_owner_profile": "satellite"})()
        is_relay = False

        def __init__(self):
            self.calls = 0

        async def send(self, platform, chat_id, content, metadata=None):
            self.calls += 1
            return SendResult(success=False, error="send_path_degraded", retryable=True)

    transport = Transport()
    fields = {name: None for name in sd._TargetDelivery.__dataclass_fields__}
    fields.update(job={"id": "job-discord"}, platform=Platform.DISCORD, platform_name="discord", chat_id="555",
                  thread_id=None, transport=transport, config=GatewayConfig(), loop=gateway_loop,
                  target_adapters={}, mirror_text="", origin={})
    t = sd._TargetDelivery(**fields)
    sleeps = []
    monkeypatch.setattr(sd.time, "sleep", sleeps.append)

    assert not sd._deliver_via_live_adapter(
        t, "the report", [], target_errors=[], delivery_errors=[], unverified_targets=[])
    assert transport.calls == 1
    assert sleeps == []


def test_reconnect_waits_use_the_whole_budget():
    """The default backoff schedule reaches the full reconnect budget instead of stopping at 63s."""
    waited, attempt = 0.0, 0
    while (wait := sd._short_reconnect_wait(RuntimeError("send_path_degraded"), waited, attempt)) is not None:
        assert wait > 0
        waited += wait
        attempt += 1
    assert waited == sd._LIVE_RECONNECT_WAIT_BUDGET_SECS == 120.0
    assert sd._short_reconnect_wait(RuntimeError("chat not found"), 0.0, 0) is None


def test_pending_report_still_counts_when_retry_stamp_fails(monkeypatch, gateway_loop):
    def fail_stamp(*args):
        raise OSError("ledger temporarily unavailable")

    monkeypatch.setattr(dl, "mark_failed", fail_stamp)
    _deliver_through_router(monkeypatch, gateway_loop, live_error="send_path_degraded")

    monkeypatch.setattr(dl, "_owner_alive", lambda *_: False)
    assert [row["content"] for row in dl.sweep_recoverable()] == ["the report"]


def test_other_live_failures_still_fall_to_standalone_and_queue_nothing(monkeypatch, gateway_loop):
    standalone_calls, errors = _deliver_through_router(monkeypatch, gateway_loop, live_error="chat not found")
    assert standalone_calls == ["the report"]
    assert any("BotFather" in e for e in errors) and not any("queued" in e for e in errors)
    assert dl.sweep_failed_for_runtime("telegram", profile="satellite") == []
    assert "_delivery_deferred_targets" not in _deliver_through_router.last_job


def _degraded_target(monkeypatch, loop, job_id, *, runner=None):
    adapter = type("Adapter", (), {"_owner_profile": "satellite", "gateway_runner": runner})()
    fields = {name: None for name in sd._TargetDelivery.__dataclass_fields__}
    fields.update(job={"id": job_id}, platform=Platform.TELEGRAM, platform_name="telegram", chat_id="-100",
                  thread_id="42", transport=type("T", (), {"adapter": adapter, "is_relay": False})(),
                  config=GatewayConfig(), loop=loop, target_adapters={}, mirror_text="", origin={},
                  live_error="send_path_degraded")
    return sd._TargetDelivery(**fields)


@pytest.mark.parametrize("fail_on, expected", [
    ("the report", ["the report", "[[copy]]\nfirst\n[[/copy]]", "[[copy]]\nsecond\n[[/copy]]"]),
    ("first", ["[[copy]]\nfirst\n[[/copy]]", "[[copy]]\nsecond\n[[/copy]]"]),
])
def test_multipart_standalone_failure_queues_every_unsent_part(monkeypatch, gateway_loop, fail_on, expected):
    """Text plus copy blocks: the text and the block that failed are queued, not just later blocks."""
    t = _degraded_target(monkeypatch, gateway_loop, "job-multi")
    sent = []

    def standalone(_t, content, media, **kwargs):
        if content == fail_on:
            return None, "You must pass the token from BotFather"
        sent.append(content)
        return {"success": True}, None

    monkeypatch.setattr(sd, "_standalone_send", standalone)
    delivery_errors = []
    # True prevents the caller echoing a report that has landed or is already queued.
    assert sd._deliver_standalone(t, "the report", [], [], delivery_errors, copy_blocks=["first", "second"])
    assert sent == ([] if fail_on == "the report" else ["the report"])
    assert any("queued" in error for error in delivery_errors)
    claimed = dl.sweep_failed_for_runtime("telegram", profile="satellite")
    assert sorted(row["content"] for row in claimed) == sorted(expected)
    assert t.job["_delivery_deferred_targets"] == ["telegram:-100:42"]


def test_identical_executions_keep_separate_reconnect_rows(monkeypatch, gateway_loop):
    from cron.scheduler_delivery_reconnect import queue_for_live_reconnect

    for execution in ("run-1", "run-2"):
        t = _degraded_target(monkeypatch, gateway_loop, "same-job")
        t.job["execution_id"] = execution
        queue_for_live_reconnect(t, "answer", [], [], copy_blocks=["copy"])

    claimed = dl.sweep_failed_for_runtime("telegram", profile="satellite")
    assert sorted(row["content"] for row in claimed) == ["[[copy]]\ncopy\n[[/copy]]"] * 2 + ["answer"] * 2


def test_deferred_copy_does_not_hide_a_partial_text_send(monkeypatch, gateway_loop):
    from gateway.delivery import PartialDeliveryError

    t = _degraded_target(monkeypatch, gateway_loop, "partial")
    t.job.update(deliver="telegram:-100:42", wrap_response=False)
    t.live_adapter_ready = True

    async def send(platform, chat_id, content, metadata=None):
        if metadata.get("copy_block"):
            return SendResult(success=False, error="send_path_degraded", retryable=True)
        result = SendResult(success=False, raw_response={"delivered_chunks": 1, "total_chunks": 2})
        raise PartialDeliveryError("second chunk failed", result)

    t.transport.send = send
    monkeypatch.setattr(sd, "_prepare_target_delivery", lambda *a, **kw: t)
    monkeypatch.setattr(sd, "_short_reconnect_wait", lambda *a: None)
    monkeypatch.setattr(sd, "_standalone_send", lambda *a, **kw: (None, "no token"))
    error = sd._deliver_result(t.job, "answer\n[[copy]]\ncopy\n[[/copy]]")
    assert "delivered 1 of 2 chunks" in error
    assert [row["content"] for row in dl.sweep_failed_for_runtime("telegram", profile="satellite")] == [
        "[[copy]]\ncopy\n[[/copy]]"]
    assert not t.job["_delivery_deferred_only"]


def test_unqueued_media_keeps_the_target_lost(monkeypatch, gateway_loop):
    t = _degraded_target(monkeypatch, gateway_loop, "job-media")
    monkeypatch.setattr(sd, "_standalone_send", lambda *a, **k: (None, "You must pass the token from BotFather"))
    delivery_errors = []
    sd._deliver_standalone(t, "the report", ["/tmp/chart.png"], [], delivery_errors)
    assert any("attachment(s) not queued" in e for e in delivery_errors)
    assert "_delivery_deferred_targets" not in t.job


def test_rejected_wakeup_after_durable_admission_is_still_a_deferral(monkeypatch):
    """A loop shutting down cannot turn a durably queued result into a reported loss."""
    class ClosedLoop:
        def call_soon_threadsafe(self, *_a):
            raise RuntimeError("Event loop is closed")

    runner = type("Runner", (), {"_schedule_flood_redelivery": lambda self, *a, **k: None})()
    t = _degraded_target(monkeypatch, ClosedLoop(), "job-wake", runner=runner)
    from cron.scheduler_delivery_reconnect import queue_for_live_reconnect

    errors = []
    queue_for_live_reconnect(t, "the report", [], errors)
    assert [row["content"] for row in dl.sweep_failed_for_runtime("telegram", profile="satellite")] == ["the report"]
    assert t.job["_delivery_deferred_targets"] == ["telegram:-100:42"]
    assert any("queued 1 delivery row" in e for e in errors)


def test_a_wholly_reconnect_deferred_result_does_not_alert_through_the_full_router(monkeypatch, gateway_loop):
    """The live lane's expected reconnect rejection is not itself a loss: once standalone fails
    and every part is in the ledger, ``_deliver_result`` reports a deferral, so no owner notice."""
    t = _degraded_target(monkeypatch, gateway_loop, "full-router")
    t.job.update(deliver="telegram:-100:42", wrap_response=False)
    t.live_adapter_ready = True

    async def send(platform, chat_id, content, metadata=None):
        return SendResult(success=False, error="send_path_degraded", retryable=True)

    t.transport.send = send
    monkeypatch.setattr(sd, "_prepare_target_delivery", lambda *a, **kw: t)
    monkeypatch.setattr(sd, "_short_reconnect_wait", lambda *a: None)
    monkeypatch.setattr(sd, "_standalone_send", lambda *a, **kw: (None, "no token"))
    error = sd._deliver_result(t.job, "answer\n[[copy]]\ncopy\n[[/copy]]")
    assert "queued 2 delivery rows" in error
    assert sorted(row["content"].strip() for row in dl.sweep_failed_for_runtime("telegram", profile="satellite")) == [
        "[[copy]]\ncopy\n[[/copy]]", "answer"]
    assert t.job["_delivery_deferred_targets"] == ["telegram:-100:42"]
    assert t.job["_delivery_deferred_only"] is True
