"""Native adapters must translate the named custom profile's chat effort field."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import auxiliary_client as aux
from agent.auxiliary_wire import prepare_aux_request


@pytest.mark.parametrize("model,effort", [
    ("gpt-6.2-sol", "high"), ("gpt-6.2-sol", "none"), ("gpt-6.3-astra", "max"),
    ("claude-sonnet-5-5", "low"), ("claude-sonnet-4-5", "high"),
])
def test_named_proxy_effort_reaches_native_wire(model, effort):
    client = SimpleNamespace(base_url="http://127.0.0.1:9/v1")
    with patch.object(aux, "_get_auxiliary_task_config", return_value={"reasoning_effort": effort}):
        kwargs = aux._build_call_kwargs(
            "custom:proxy", model, [{"role": "user", "content": "hello"}], base_url=client.base_url,
            extra_body=aux._get_task_extra_body("goal_judge"), task="goal_judge",
        )
    if model.startswith("gpt"):
        client.api_key = "offline"
        wrapper = aux.CodexAuxiliaryClient(client, model)
        request = prepare_aux_request(wrapper, kwargs, provider="custom:proxy", api_mode=wrapper.api_mode, task="goal_judge")
        body, _, _ = wrapper.chat.completions._build_responses_kwargs(request)
        assert body["reasoning"]["effort"] == effort
    else:
        kwargs["temperature"] = 0.1
        with patch("agent.anthropic_adapter.create_anthropic_message", side_effect=RuntimeError("offline")) as send:
            with pytest.raises(RuntimeError, match="offline"):
                aux._AnthropicCompletionsAdapter(client, model, base_url=client.base_url).create(**kwargs)
        body = send.call_args.args[1]
        if model == "claude-sonnet-4-5":
            assert body["thinking"]["type"] == "enabled" and body["temperature"] == 1
        else:
            assert body["output_config"]["effort"] == effort and "temperature" not in body
