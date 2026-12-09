"""Typed turn origin controls progress without changing the final response."""

import importlib
import sys
import types

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from tests.gateway.test_run_progress_topics import FakeAgent, ProgressCaptureAdapter, _make_runner


@pytest.mark.asyncio
@pytest.mark.parametrize("internal,allow_control,expected,visible", [
    (False, True, None, True),
    (True, False, None, False),
    (False, False, False, False),
    (True, False, True, True),
])
async def test_telegram_turn_origin_controls_progress(monkeypatch, tmp_path, internal, allow_control, expected, visible):
    monkeypatch.setenv("HERMES_TOOL_PROGRESS_MODE", "new")
    fake_run_agent = types.ModuleType("run_agent")
    monkeypatch.setattr(fake_run_agent, "AIAgent", FakeAgent, raising=False)
    monkeypatch.setitem(sys.modules, "run_agent", fake_run_agent)
    adapter = ProgressCaptureAdapter()
    runner = _make_runner(adapter)
    gateway_run = importlib.import_module("gateway.run")
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm", thread_id="456")
    event = MessageEvent(text="Same input", source=source, internal=internal,
                         allow_gateway_control=allow_control, reply_expected=expected)

    result = await runner._run_agent(
        message=event.text, context_prompt="", history=[], source=source,
        session_id="progress-test", quiet_progress=runner._quiet_turn_progress(event),
    )

    assert result["final_response"] == "done"
    assert bool(adapter.sent) is visible


@pytest.mark.asyncio
@pytest.mark.parametrize("human,visible", [(True, True), (False, False)])
async def test_restart_resume_keeps_progress_only_for_a_persons_turn(monkeypatch, tmp_path, human, visible):
    """A restart auto-resume continues the interrupted turn: attended when a person started it."""
    from gateway.run_startup import GatewayStartupMixin

    monkeypatch.setenv("HERMES_TOOL_PROGRESS_MODE", "new")
    fake_run_agent = types.ModuleType("run_agent")
    monkeypatch.setattr(fake_run_agent, "AIAgent", FakeAgent, raising=False)
    monkeypatch.setitem(sys.modules, "run_agent", fake_run_agent)
    adapter = ProgressCaptureAdapter()
    runner = _make_runner(adapter)
    gateway_run = importlib.import_module("gateway.run")
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm", thread_id="456")
    event = GatewayStartupMixin._build_startup_resume_event(source, "marker", human=human)
    assert event.internal is True and getattr(event, "_outbox_admission_id", None) == "resume:marker"

    result = await runner._run_agent(
        message="Same input", context_prompt="", history=[], source=source,
        session_id="progress-test", quiet_progress=runner._quiet_turn_progress(event),
    )

    assert result["final_response"] == "done"
    assert bool(adapter.sent) is visible


@pytest.mark.parametrize("human", [True, False])
def test_resume_event_attended_flag_matches_the_interrupted_turn(human):
    """Durable turn and restart markers persist this flag; it must survive the internal resume."""
    from gateway.run_startup import GatewayStartupMixin

    runner = _make_runner(ProgressCaptureAdapter())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm", thread_id="456")
    event = GatewayStartupMixin._build_startup_resume_event(source, "marker", human=human)

    assert runner._is_attended_turn_event(event) is human
    assert runner._quiet_turn_progress(event) is (not human)
