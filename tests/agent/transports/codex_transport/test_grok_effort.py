import pytest

from agent.transports.codex import ResponsesApiTransport


@pytest.mark.parametrize("model,effort,wire_effort", [
    ("grok-4.7", "low", "low"),
    ("x-ai/grok-4.7-latest", "medium", "medium"),
    ("grok-4.7", "high", "high"),
    ("grok-4.7", "xhigh", "xhigh"),
    ("grok-4.7", "max", "xhigh"),
])
def test_grok_47_sends_supported_effort(model, effort, wire_effort):
    kwargs = ResponsesApiTransport().build_kwargs(
        model=model,
        messages=[{"role": "user", "content": "Reply 1."}],
        tools=[],
        is_xai_responses=True,
        reasoning_config={"effort": effort},
    )
    assert kwargs["reasoning"] == {"effort": wire_effort}