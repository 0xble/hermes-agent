"""One structured timing line per turn, from receipt to the transport acknowledgement."""

import json
import threading
from contextvars import copy_context
from types import SimpleNamespace

import pytest

from agent import turn_timing
from gateway.reply_latency import bind_agent_start, current_receipt, record_admitted
from tests.gateway.test_reply_latency_logs import Adapter, event


def timing_lines(caplog):
    return [json.loads(r.message.split("gateway_turn_timing ", 1)[1])
            for r in caplog.records if "gateway_turn_timing " in r.message]


@pytest.mark.asyncio
async def test_turn_emits_one_timing_line_with_startup_delivery_and_waits(caplog, monkeypatch):
    caplog.set_level("INFO", logger="gateway.reply_latency")
    clock = [1800000000.0]
    fake_time = SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0])
    monkeypatch.setattr("gateway.reply_latency.time", fake_time)
    monkeypatch.setattr("agent.turn_timing.time", fake_time)
    adapter = Adapter()
    incoming = event(adapter, "inbound", "topic")
    record_admitted(incoming)
    clock[0] += 2
    bind_agent_start(incoming)

    def executor_body():
        # The executor and its tool threads inherit the turn through copied context.
        clock[0] += 1
        turn_timing.mark("executor_entry")
        turn_timing.add_wait("state_mutex", 4.0)
        clock[0] += 5
        worker = threading.Thread(target=copy_context().run, args=(turn_timing.mark, "api_dispatch"))
        worker.start()
        worker.join()
        turn_timing.add_wait("state_mutex", 1.5)
        clock[0] += 10
        turn_timing.mark("api_dispatch")  # a later call does not move the first dispatch
        turn_timing.mark("response_ready")

    copy_context().run(executor_body)
    receipt = current_receipt()
    assert receipt is not None and receipt.timing is not None
    receipt.timing.mark("response_ready", clock[0])
    clock[0] += 3
    await adapter.send_final_ledgered(incoming, "route", "Answer", {}, reply_to=None)
    await adapter.send_final_ledgered(incoming, "route", "Answer again", {}, reply_to=None)

    lines = timing_lines(caplog)
    assert len(lines) == 1
    line = lines[0]
    assert line["message_id"] == "inbound" and line["thread_id"] == "topic"
    marks = line["marks"]
    assert marks["received"] == 0.0 and marks["agent_start"] == 2.0
    assert marks["executor_entry"] == 3.0 and marks["api_dispatch"] == 8.0
    assert marks["response_ready"] == 18.0 and marks["final_delivery"] == 21.0
    assert "send_enqueue" in marks
    assert line["startup_s"] == 6.0 and line["delivery_s"] == 3.0
    assert line["waits"] == {"executor_entry.state_mutex": 4.0, "api_dispatch.state_mutex": 1.5}


def test_waits_outside_a_turn_are_ignored():
    def body():
        turn_timing.bind(None)
        turn_timing.add_wait("state_mutex", 3.0)
        turn_timing.mark("api_dispatch")
        return turn_timing.current()

    assert copy_context().run(body) is None
