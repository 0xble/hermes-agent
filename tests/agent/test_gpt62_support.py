"""GPT-6.2 first-party request and billing contracts, with an empty registry cache."""

from datetime import datetime, UTC
from decimal import Decimal
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("model,codex_window", [("gpt-6.2-astra", 272_000), ("gpt-6.2-sol", 500_000)])
def test_first_party_model_routes_keep_capabilities_and_reasoning(monkeypatch, model, codex_window):
    from agent import models_dev
    from agent.model_metadata import _resolve_codex_oauth_context_length_with_source, has_codex_context_variant
    from agent.reasoning_effort import codex_supported_efforts, is_astra_model
    from hermes_cli.codex_models import get_codex_model_ids
    from hermes_cli.model_normalize import normalize_model_for_provider
    from hermes_cli import models
    from run_agent import AIAgent

    monkeypatch.setattr(models_dev, "fetch_models_dev", lambda *a, **k: {})
    monkeypatch.setattr("agent.process_bootstrap.OpenAI", lambda **k: SimpleNamespace())
    monkeypatch.setattr("model_tools.get_tool_definitions", lambda *a, **k: [])
    monkeypatch.setattr("hermes_cli.codex_models._read_default_model", lambda *a: None)
    monkeypatch.setattr("hermes_cli.codex_models._read_cache_models", lambda *a: [])
    monkeypatch.setattr(models, "fetch_api_models", lambda *a, **k: [model, "text-embedding-3-large"])
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    assert models.provider_model_ids("openai-api", force_refresh=True) == [model]
    # Offline hints and stale catalogs aren't proof that the account offers GPT-6.2.
    assert model not in get_codex_model_ids()
    monkeypatch.setattr("hermes_cli.codex_models._read_cache_models", lambda *a: [model, "gpt-6-sol"])
    monkeypatch.setattr("hermes_cli.codex_models._read_default_model", lambda *a: model)
    assert model not in get_codex_model_ids()
    monkeypatch.setattr("hermes_cli.codex_models._fetch_models_from_api", lambda *a, **k: [model])
    assert model in get_codex_model_ids(access_token="test-token")
    assert not is_astra_model(model)  # GPT-6 Astra's preview entitlement gate must not hide 6.2.
    assert not has_codex_context_variant(model)  # No unverified 900K opt-in.
    assert _resolve_codex_oauth_context_length_with_source(model) == (codex_window, "fallback")
    info = models_dev.get_model_info("openai", model)
    assert info is not None
    assert (info.context_window, info.max_input, info.max_output) == (1_050_000, 922_000, 128_000)
    assert info.supports_vision() and info.tool_call and info.reasoning and not info.temperature
    assert info.input_modalities == ("text", "image") and info.output_modalities == ("text",)

    agent = AIAgent(model=model, provider="openai", api_key="test-key", base_url="https://api.openai.com/v1",
                    quiet_mode=True, skip_memory=True, max_iterations=2)
    assert agent.api_mode == "codex_responses"  # Chat Completions cannot call tools on 6.2.
    assert agent.context_compressor.context_length == info.context_window
    transport = agent._get_transport()
    tool = {"type": "function", "function": {"name": "lookup", "description": "Look up a value",
            "parameters": {"type": "object", "properties": {}}}}
    for provider, url in (("openai", "https://api.openai.com/v1"),
                          ("openai", "https://us.api.openai.com/v1"),
                          ("openai", "https://eu.api.openai.com/v1"),
                          ("openai-codex", "https://chatgpt.com/backend-api/codex")):
        normalized = normalize_model_for_provider(f"openai/{model}", "openai-codex")
        assert normalized == model
        for effort in ("none", "minimal", "max", "ultra"):
            kwargs = transport.build_kwargs(
                normalized, [{"role": "user", "content": "Hi"}], tools=[tool], provider=provider,
                base_url=url, is_codex_backend=provider == "openai-codex", reasoning_config={"effort": effort},
            )
            assert kwargs["reasoning"]["effort"] == ("low" if effort in ("none", "minimal") else "max")
            assert kwargs["tools"][0]["name"] == "lookup"
        assert "none" not in codex_supported_efforts(f"openai/{model}")
        overrides = {"temperature": 0.5, "top_p": 0.5, "top_logprobs": 1, "logprobs": True,
                     "include": ["reasoning.encrypted_content", "message.output_text.logprobs"],
                     "reasoning": {"effort": "none"}, "prompt_cache_retention": "24h"}
        kwargs = transport.build_kwargs(model, [{"role": "user", "content": "Hi"}], provider=provider,
                                       base_url=url, is_codex_backend=provider == "openai-codex",
                                       request_overrides=overrides)
        wire = transport.preflight_kwargs(kwargs, sanitize_harmony_tokens=True)
        assert wire["reasoning"]["effort"] == "low"
        assert not ({"temperature", "top_p", "top_logprobs", "logprobs", "prompt_cache_retention"} & wire.keys())
        assert wire["include"] == ["reasoning.encrypted_content"]


@pytest.mark.parametrize("model,rate", [("gpt-6.2-astra", Decimal(8)), ("gpt-6.2-sol", Decimal(2))])
def test_published_tiers_price_the_served_request_not_the_subscription(monkeypatch, model, rate):
    from agent import usage_pricing as pricing
    from hermes_cli.models import resolve_fast_mode_overrides

    # The launch discount changes at midnight Pacific on March 1, not midnight UTC.
    for now, multiplier in ((datetime(2027, 3, 1, 7, 59, tzinfo=UTC), 3),
                            (datetime(2027, 3, 1, 8, 0, tzinfo=UTC), 6)):
        monkeypatch.setattr(pricing, "_UTC_NOW", lambda: now)
        for prompt in (272_000, 272_001):
            long = prompt > 272_000
            usage = pricing.CanonicalUsage(input_tokens=prompt - 1500, cache_read_tokens=1000,
                                           cache_write_tokens=500, output_tokens=2000)
            expected = (Decimal(usage.input_tokens) * rate * (2 if long else 1)
                        + Decimal(1000) * rate / 20 * (2 if long else 1)
                        + Decimal(500) * rate * Decimal("1.25") * (2 if long else 1)
                        + Decimal(2000) * rate * 5 * (Decimal("1.5") if long else 1)) / 1_000_000
            standard = pricing.estimate_usage_cost(model, usage, provider="openai-api")
            assert standard.status == "estimated" and standard.amount_usd == expected
            for tier in ("fast", "priority"):
                fast = pricing.with_served_service_tier(usage, SimpleNamespace(service_tier=tier))
                assert pricing.estimate_usage_cost(model, fast, provider="openai-api").amount_usd == expected * 2
            served = pricing.with_served_service_tier(usage, SimpleNamespace(service_tier="ultrafast"))
            ultra = pricing.estimate_usage_cost(f"openai/{model}", served, provider="openai-api")
            assert ultra.amount_usd == expected * multiplier
            assert pricing.estimate_usage_cost(model, served, provider="openai-codex").status == "included"
    for host in ("api.openai.com", "us.api.openai.com", "eu.api.openai.com"):
        route = {"provider": "openai-api", "base_url": f"https://{host}/v1"}
        assert resolve_fast_mode_overrides(model, **route) == {"service_tier": "priority"}
        ultra = resolve_fast_mode_overrides(model, tier="ultrafast", **route)
        assert ultra == (None if host.startswith("eu.") else {"service_tier": "ultrafast"})


def test_new_contract_does_not_capture_predecessors_or_invent_variants():
    from agent.reasoning_effort import CODEX_LEGACY_EFFORTS, codex_supported_efforts
    from hermes_cli.models import model_supports_ultrafast, resolve_fast_mode_overrides

    assert "none" in codex_supported_efforts("gpt-6-sol")
    for model in ("gpt-6.2-astra-pro", "gpt-6.2-sol-mini", "gpt-6.2-sol-900k", "gpt-6.20-sol"):
        assert codex_supported_efforts(model) == CODEX_LEGACY_EFFORTS
        assert not model_supports_ultrafast(model)
    for model in ("gpt-6.2-astra", "gpt-6.2-sol"):
        assert resolve_fast_mode_overrides(model, provider="openrouter", base_url="https://openrouter.ai/api/v1",
                                           tier="ultrafast") is None


@pytest.mark.parametrize(
    "model",
    [
        "gpt-6.2-sol",
        "gpt-6.2-astra",
        "gpt-6.2-sol-900k",
        "openai/gpt-6.2-sol",
        "us.openai.gpt-6.2-astra",
        "gpt-6.3-terra",
        "gpt-6.10-luna",
        "gpt-7-sol",
    ],
)
def test_gpt62_plus_moves_system_prompt_to_leading_developer_item(model):
    from agent.transports.codex import ResponsesApiTransport

    transport = ResponsesApiTransport()
    prompt = "You are Hermes. Follow repository conventions."
    msgs = [{"role": "system", "content": prompt}, {"role": "user", "content": "Hi"}]
    kwargs = transport.build_kwargs(
        model=model, messages=msgs, tools=[], session_id="sess-62",
        provider="openai-codex", base_url="https://chatgpt.com/backend-api/codex",
        is_codex_backend=True,
    )
    wire = transport.preflight_kwargs(kwargs, sanitize_harmony_tokens=True)

    assert "instructions" not in wire
    assert wire["input"][0] == {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": prompt}],
    }
    assert wire["input"][1]["role"] == "user"

    baseline = transport.build_kwargs(
        model="gpt-6.1-sol", messages=msgs, tools=[], session_id="sess-62",
        provider="openai-codex", base_url="https://chatgpt.com/backend-api/codex",
        is_codex_backend=True,
    )
    assert wire["prompt_cache_key"] == baseline["prompt_cache_key"]


@pytest.mark.parametrize(
    "model,is_xai",
    [
        ("gpt-6.1-sol", False),
        ("gpt-6-sol", False),
        ("gpt-6-astra", False),
        ("gpt-5.6-sol", False),
        ("gpt-5.5", False),
        ("grok-4.7", True),
        ("gpt-6.2-sol", True),
    ],
)
def test_pre_gpt62_and_xai_keep_top_level_instructions(model, is_xai):
    from agent.transports.codex import ResponsesApiTransport

    transport = ResponsesApiTransport()
    prompt = "You are Hermes."
    kwargs = transport.build_kwargs(
        model=model,
        messages=[{"role": "system", "content": prompt}, {"role": "user", "content": "Hi"}],
        tools=[],
        is_xai_responses=is_xai,
    )
    wire = transport.preflight_kwargs(kwargs)

    assert wire["instructions"] == prompt
    assert all(item.get("role") != "developer" for item in wire["input"])


def test_gpt62_places_developer_prompt_after_compaction_checkpoint():
    from agent.transports.codex import ResponsesApiTransport

    transport = ResponsesApiTransport()
    prompt = "You are Hermes."
    history = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": "Earlier ask"},
        {
            "role": "assistant",
            "content": "",
            "codex_reasoning_items": [
                {
                    "type": "compaction",
                    "encrypted_content": "enc_cp_1",
                    "_issuer_kind": "codex_backend",
                    "_issuer_model": "gpt-6.2-sol",
                }
            ],
        },
        {"role": "user", "content": "Post-compaction ask"},
    ]
    kwargs = transport.build_kwargs(
        model="gpt-6.2-sol",
        messages=history,
        tools=[],
        provider="openai-codex",
        base_url="https://chatgpt.com/backend-api/codex",
        is_codex_backend=True,
        context_management=[{"type": "compaction", "compact_threshold": 1000}],
    )
    wire = transport.preflight_kwargs(kwargs, sanitize_harmony_tokens=True)

    assert "instructions" not in wire
    assert wire["input"][0] == {"type": "compaction", "encrypted_content": "enc_cp_1"}
    assert wire["input"][1] == {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": prompt}],
    }


def test_gpt62_turn_instructions_override_and_harmony_sanitization_and_hooks():
    from agent.auxiliary_hooks import _system_prompt as aux_system_prompt
    from agent.conversation_loop import _system_prompt_for_hooks
    from agent.transports.codex import ResponsesApiTransport

    transport = ResponsesApiTransport()
    harmony_start = "<\x7cstart\x7c>"
    prompt = f"System prompt with {harmony_start} token."
    kwargs = transport.build_kwargs(
        model="gpt-6.2-sol",
        messages=[{"role": "system", "content": prompt}, {"role": "user", "content": "Hi"}],
        tools=[],
        request_overrides={"instructions": "Return JSON only for this turn."},
        provider="openai-codex",
        base_url="https://chatgpt.com/backend-api/codex",
        is_codex_backend=True,
    )
    wire = transport.preflight_kwargs(kwargs, sanitize_harmony_tokens=True)

    assert wire["instructions"] == "Return JSON only for this turn."
    expected_text = "System prompt with <\uff5cstart\uff5c> token."
    assert wire["input"][0]["role"] == "developer"
    assert wire["input"][0]["content"] == [{"type": "input_text", "text": expected_text}]
    assert _system_prompt_for_hooks(wire, wire["input"]) == expected_text
    assert aux_system_prompt(wire["input"], wire) == expected_text

    post_cp_input = [{"type": "compaction", "encrypted_content": "enc"}, *wire["input"]]
    post_cp_wire = {**wire, "input": post_cp_input}
    assert _system_prompt_for_hooks(post_cp_wire, post_cp_input) == expected_text
    assert aux_system_prompt(post_cp_input, post_cp_wire) == expected_text


def test_gpt62_preserves_developer_prompt_when_request_overrides_replaces_input():
    from agent.transports.codex import ResponsesApiTransport

    transport = ResponsesApiTransport()
    prompt = "You are Hermes."
    kwargs = transport.build_kwargs(
        model="gpt-6.2-sol",
        messages=[{"role": "system", "content": prompt}, {"role": "user", "content": "Original"}],
        tools=[],
        request_overrides={"input": [{"role": "user", "content": "Overridden"}]},
        provider="openai-codex",
        base_url="https://chatgpt.com/backend-api/codex",
        is_codex_backend=True,
    )
    wire = transport.preflight_kwargs(kwargs, sanitize_harmony_tokens=True)

    assert "instructions" not in wire
    assert wire["input"][0] == {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": prompt}],
    }
    assert wire["input"][1] == {"type": "message", "role": "user", "content": "Overridden"}

    both = transport.build_kwargs(
        model="gpt-6.2-sol",
        messages=[{"role": "system", "content": prompt}, {"role": "user", "content": "Original"}],
        tools=[],
        request_overrides={
            "input": [{"role": "user", "content": "Overridden"}],
            "instructions": "Turn-only guidance.",
        },
        provider="openai-codex",
        base_url="https://chatgpt.com/backend-api/codex",
        is_codex_backend=True,
    )
    both_wire = transport.preflight_kwargs(both, sanitize_harmony_tokens=True)

    assert both_wire["instructions"] == "Turn-only guidance."
    assert both_wire["input"][0] == {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": prompt}],
    }
    assert both_wire["input"][1] == {"type": "message", "role": "user", "content": "Overridden"}


def test_codex_auxiliary_moves_system_prompt_to_developer_item_for_gpt62_plus():
    from agent.auxiliary_client import _CodexCompletionsAdapter

    client = SimpleNamespace(
        responses=SimpleNamespace(),
        base_url="https://api.openai.com/v1",
        _hermes_aux_effective_provider="openai-api",
    )
    msgs = [
        {"role": "system", "content": "Summarize the transcript accurately."},
        {"role": "user", "content": "Transcript text"},
    ]

    kw_62, _, _ = _CodexCompletionsAdapter(client, "gpt-6.2-sol")._build_responses_kwargs({"messages": msgs})
    kw_62_prefixed, _, _ = _CodexCompletionsAdapter(client, "openai/gpt-6.2-astra")._build_responses_kwargs({"messages": msgs})
    kw_61, _, _ = _CodexCompletionsAdapter(client, "gpt-6.1-sol")._build_responses_kwargs({"messages": msgs})

    for kw in (kw_62, kw_62_prefixed):
        assert "instructions" not in kw
        assert kw["input"][0] == {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": "Summarize the transcript accurately."}],
        }
        assert kw["input"][1]["role"] == "user"
        assert kw["prompt_cache_key"] == kw_61["prompt_cache_key"]

    assert kw_61["instructions"] == "Summarize the transcript accurately."
    assert all(item.get("role") != "developer" for item in kw_61["input"])


def test_gpt62_official_sanitizer_uses_wire_model_and_cleans_extra_body():
    from agent.transports.codex import ResponsesApiTransport

    transport = ResponsesApiTransport()
    kwargs = transport.build_kwargs(
        model="gpt-6-sol",
        messages=[{"role": "system", "content": "Sys"}, {"role": "user", "content": "Hi"}],
        tools=[],
        request_overrides={
            "model": "gpt-6.2-sol",
            "extra_body": {"temperature": 0.2, "reasoning": {"effort": "none"}, "keep": 1},
        },
        provider="openai",
        base_url="https://api.openai.com/v1",
        reasoning_config={"effort": "none"},
    )

    assert kwargs["model"] == "gpt-6.2-sol"
    assert kwargs["reasoning"]["effort"] != "none"
    extra = kwargs["extra_body"]
    assert "temperature" not in extra
    assert extra["reasoning"]["effort"] != "none"
    assert extra["keep"] == 1


def _astra_override_kwargs(**overrides):
    from agent.transports.codex import ResponsesApiTransport

    return ResponsesApiTransport().build_kwargs(
        model=overrides.pop("model", "gpt-6.2-sol"),
        messages=[{"role": "system", "content": "Sys"}, {"role": "user", "content": "Hi"}],
        tools=[],
        provider="openai",
        base_url=overrides.pop("base_url", "https://api.openai.com/v1"),
        **overrides,
    )


def test_gpt62_keeps_system_prompt_beside_unrelated_override_developer_message():
    turn = {"type": "message", "role": "developer", "content": "Turn guidance"}
    kwargs = _astra_override_kwargs(request_overrides={"input": [turn, {"role": "user", "content": "Hi"}]})

    assert kwargs["input"][0]["content"] == [{"type": "input_text", "text": "Sys"}]
    assert kwargs["input"][1] == turn


def test_gpt62_prompt_reaches_wire_input_carried_in_extra_body():
    kwargs = _astra_override_kwargs(request_overrides={"extra_body": {"input": [{"role": "user", "content": "X"}]}})

    wire = kwargs["extra_body"]["input"]
    assert wire[0]["content"] == [{"type": "input_text", "text": "Sys"}]
    assert wire[1] == {"role": "user", "content": "X"}
    assert "instructions" not in kwargs


def test_gpt62_string_extra_body_input_keeps_system_prompt():
    kwargs = _astra_override_kwargs(request_overrides={"extra_body": {"input": "X"}})

    wire = kwargs["extra_body"]["input"]
    assert wire[0]["content"] == [{"type": "input_text", "text": "Sys"}]
    assert wire[1] == {"role": "user", "content": "X"}


def test_gpt62_model_override_keeps_max_effort_of_wire_model():
    kwargs = _astra_override_kwargs(
        model="gpt-5.5", request_overrides={"model": "gpt-6.2-sol"}, reasoning_config={"effort": "max"},
    )

    assert kwargs["model"] == "gpt-6.2-sol"
    assert kwargs["reasoning"]["effort"] == "max"


def test_gpt62_summary_only_extra_body_reasoning_does_not_invent_effort():
    kwargs = _astra_override_kwargs(
        request_overrides={"extra_body": {"reasoning": {"summary": "auto"}}},
        reasoning_config={"effort": "high"},
    )

    assert kwargs["reasoning"]["effort"] == "high"
    # extra_body replaces the typed object on the wire, so it must carry both fields.
    wire_reasoning = kwargs["extra_body"]["reasoning"]
    assert wire_reasoning["effort"] == "high"
    assert wire_reasoning["summary"] == "auto"


def test_gpt62_official_residency_hosts_get_standard_sanitization():
    kwargs = _astra_override_kwargs(
        base_url="https://jp.api.openai.com/v1", request_overrides={"temperature": 0.5},
    )

    assert "temperature" not in kwargs


def test_gpt62_extra_body_model_decides_wire_model_and_is_not_duplicated():
    kwargs = _astra_override_kwargs(
        model="gpt-6-sol",
        request_overrides={"extra_body": {"model": "gpt-6.2-sol", "temperature": 0.5}},
    )

    assert kwargs["model"] == "gpt-6.2-sol"
    assert "model" not in kwargs["extra_body"]
    assert "temperature" not in kwargs["extra_body"]


def test_gpt62_sanitizer_does_not_mutate_callers_reasoning_override():
    overrides = {"reasoning": {"effort": "none"}}
    kwargs = _astra_override_kwargs(request_overrides=overrides)

    assert kwargs["reasoning"]["effort"] != "none"
    assert overrides == {"reasoning": {"effort": "none"}}


def test_codex_auxiliary_response_carries_served_service_tier_into_accounting():
    from agent.auxiliary_client import _CodexCompletionsAdapter
    from agent.usage_pricing import normalize_usage, with_served_service_tier

    final = SimpleNamespace(
        output=[SimpleNamespace(
            type="message", role="assistant", status="completed",
            content=[SimpleNamespace(type="output_text", text="ok")],
        )],
        usage=SimpleNamespace(input_tokens=1, output_tokens=1, total_tokens=2),
        status="completed", service_tier="default",
    )
    client = SimpleNamespace(
        responses=SimpleNamespace(create=lambda **kw: final),
        base_url="https://api.openai.com/v1",
        _hermes_aux_effective_provider="openai-api",
    )
    response = _CodexCompletionsAdapter(client, "gpt-6.2-sol").create(
        messages=[{"role": "user", "content": "Hi"}], extra_body={"service_tier": "ultrafast"},
    )

    assert response.service_tier == "default"
    usage = with_served_service_tier(normalize_usage(response.usage, provider="openai"), response)
    assert usage.raw_usage["service_tier"] == "default"


def test_gpt62_extra_body_input_file_part_survives_prompt_prepend_and_preflight():
    from agent.codex_responses_adapter import _preflight_codex_api_kwargs

    file_msg = {"role": "user", "content": [{"type": "input_file", "file_id": "file-1"}]}
    kwargs = _astra_override_kwargs(request_overrides={"extra_body": {"input": [file_msg]}})

    assert kwargs["extra_body"]["input"][0]["content"] == [{"type": "input_text", "text": "Sys"}]
    assert kwargs["extra_body"]["input"][1] == file_msg
    # Preflight validates the typed input only; the verbatim extra_body input must not raise.
    assert _preflight_codex_api_kwargs(kwargs)["extra_body"]["input"][1] == file_msg


def test_codex_auxiliary_usage_keeps_cache_breakdown_for_pricing():
    from agent.auxiliary_codex_response import _parse_codex_final_response
    from agent.auxiliary_client import _CodexCompletionsAdapter
    from agent.usage_pricing import estimate_usage_cost, normalize_usage

    final = SimpleNamespace(
        output=[SimpleNamespace(
            type="message", role="assistant", status="completed",
            content=[SimpleNamespace(type="output_text", text="ok")],
        )],
        usage=SimpleNamespace(
            input_tokens=1000, output_tokens=10, total_tokens=1010,
            input_tokens_details=SimpleNamespace(cached_tokens=600, cache_write_tokens=100),
        ),
        status="completed", service_tier="default",
    )
    client = SimpleNamespace(
        responses=SimpleNamespace(create=lambda **kw: final), base_url="https://api.openai.com/v1",
        _hermes_aux_effective_provider="openai-api",
    )
    response = _CodexCompletionsAdapter(client, "gpt-6.2-sol").create(messages=[{"role": "user", "content": "Hi"}])
    usage = normalize_usage(response.usage, provider="openai")

    assert (usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens) == (300, 600, 100)
    assert estimate_usage_cost("gpt-6.2-sol", usage, provider="openai", base_url="https://api.openai.com/v1").amount_usd is not None


def test_gpt62_bundled_rates_and_tier_multiplier_skip_custom_openai_api_endpoint():
    from agent.usage_pricing import get_pricing_entry, resolve_billing_route

    assert get_pricing_entry("gpt-6.2-sol", provider="openai-api", base_url="https://api.openai.com/v1") is not None
    route = resolve_billing_route("gpt-6.2-sol", provider="openai-api", base_url="https://proxy.example.com/v1")
    assert route.provider == "openai"
    from unittest.mock import patch
    with patch("agent.usage_pricing.fetch_endpoint_model_metadata", return_value={}), patch(
        "agent.usage_pricing._models_dev_pricing_entry", return_value=None
    ):
        assert get_pricing_entry("gpt-6.2-sol", provider="openai-api", base_url="https://proxy.example.com/v1") is None
