"""Native adapters must translate the named custom profile's chat effort field."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import auxiliary_client as aux


@pytest.mark.parametrize("model,effort", [("gpt-6.2-sol", "high"), ("claude-sonnet-5-5", "low")])
def test_named_proxy_effort_reaches_native_wire(model, effort):
    client = SimpleNamespace(base_url="http://127.0.0.1:9/v1")
    with patch.object(aux, "_get_auxiliary_task_config", return_value={"reasoning_effort": effort}):
        kwargs = aux._build_call_kwargs(
            "custom:proxy", model, [{"role": "user", "content": "hello"}], base_url=client.base_url,
            extra_body=aux._get_task_extra_body("goal_judge"), task="goal_judge",
        )
    if model.startswith("gpt"):
        body, _, _ = aux._CodexCompletionsAdapter(client, model)._build_responses_kwargs(kwargs)
        assert body["reasoning"]["effort"] == effort
    else:
        with patch("agent.anthropic_adapter.create_anthropic_message", side_effect=RuntimeError("offline")) as send:
            with pytest.raises(RuntimeError, match="offline"):
                aux._AnthropicCompletionsAdapter(client, model, base_url=client.base_url).create(**kwargs)
        assert send.call_args.args[1]["output_config"]["effort"] == effort
