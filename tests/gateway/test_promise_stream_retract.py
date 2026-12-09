"""A streamed promise reply held by the stop gate must not stay on screen (#6647)."""
import pytest

from agent.promise_stop import PROMISE_STOP_BLOCKER
from gateway.platforms.event import MessageEvent
from tests.agent.test_promise_stop import IO_DEC3_PROMISE
from tests.agent.test_run_agent import _mock_response, _mock_tool_call
from tests.gateway import test_folded_steer_silence_reprompt as steer

_run = steer._run
harness = steer.harness  # shared gateway harness fixture

ANSWER = "The No-Show workflow sends the replay email. The 6 contacts failed the Demio sync."


def _visible(adapter) -> dict:
    """Final on-screen text per message id (sends, then edits), minus deleted previews."""
    # FinalizeCaptureAdapter mints ids m-1, m-2, ... in send order.
    shown = {f"m-{i}": sent["content"] for i, sent in enumerate(adapter.sent, start=1)}
    for edit in adapter.edits:
        shown[edit["message_id"]] = edit["content"]
    for mid in getattr(adapter, "deleted", []):
        shown.pop(mid, None)
    return shown


@pytest.mark.asyncio
async def test_streamed_unbacked_promise_is_retracted_before_the_recovered_answer(harness):
    h = harness
    h.event = MessageEvent(text="what happened with Joe?", source=h.event.source, message_id="ask-1")
    recovery_tool = _mock_response(content="", finish_reason="tool_calls",
                                   tool_calls=[_mock_tool_call(name="web_search", arguments="{}", call_id="t2")])
    result = await _run(h, [IO_DEC3_PROMISE, recovery_tool, ANSWER], typed=False, first_tool=False)

    assert result["final_response"] == ANSWER
    shown = " ".join(_visible(h.adapter).values())
    assert "I'll post both answers here" not in shown
    assert ANSWER in shown


@pytest.mark.asyncio
async def test_streamed_promise_repeated_after_recovery_ends_as_the_blocker(harness):
    h = harness
    h.event = MessageEvent(text="what happened with Joe?", source=h.event.source, message_id="ask-2")
    result = await _run(h, [IO_DEC3_PROMISE, IO_DEC3_PROMISE], typed=False, first_tool=False)

    assert result["final_response"].endswith(PROMISE_STOP_BLOCKER)
    # Both streamed promise previews are withdrawn; the blocker goes out as the normal final send.
    assert not _visible(h.adapter)
    assert "I'll post both answers here" not in result["final_response"]
