"""An alias named in a fallback entry reaches the provider as the alias's wire model.

Validation already expands aliases for identity and family checks. The chains the runtime
walks used to pass the alias name through unchanged, so a proxy answered 400
"unknown provider for model sonnet". These cover the shared boundary every chain uses.
"""

from hermes_cli.fallback_config import expand_fallback_chain, get_cron_fallback_chain, get_fallback_chain


def _config():
    return {
        "model": {"default": "opus", "provider": "custom:claude-proxy"},
        "model_aliases": {
            "opus": {"model": "claude-opus-5-5", "provider": "custom:claude-proxy"},
            "sonnet": {"model": "claude-sonnet-5-5", "provider": "custom:claude-proxy",
                       "reasoning_effort": "medium"},
            "grok": {"model": "grok-4.7", "provider": "xai-oauth"},
        },
        "fallback_providers": [
            {"provider": "custom:claude-proxy", "model": "sonnet", "reasoning_effort": "low"},
            {"model": "grok"},
        ],
        "cron": {"fallback_providers": [
            {"provider": "custom:claude-proxy", "model": "sonnet"},
        ]},
    }


def test_main_chain_expands_alias_to_wire_model_keeping_entry_effort():
    chain = get_fallback_chain(_config())
    assert [(e["provider"], e["model"]) for e in chain] == [
        ("custom:claude-proxy", "claude-sonnet-5-5"),
        ("xai-oauth", "grok-4.7"),
    ]
    # The entry's own effort wins over the alias's declared one.
    assert chain[0]["reasoning_effort"] == "low"
    # An alias with no effort of its own adds none, so per-model/global resolution still applies.
    assert "reasoning_effort" not in chain[1]


def test_cron_chain_expands_alias_and_takes_the_alias_effort():
    chain = get_cron_fallback_chain(_config())
    assert chain == [{
        "provider": "custom:claude-proxy", "model": "claude-sonnet-5-5", "reasoning_effort": "medium",
    }]


def test_aux_chain_expands_alias_only_entry():
    chain = expand_fallback_chain(
        [{"model": "sonnet", "reasoning_effort": "high"}], _config())
    assert chain[0]["provider"] == "custom:claude-proxy"
    assert chain[0]["model"] == "claude-sonnet-5-5"
    assert chain[0]["reasoning_effort"] == "high"


def test_raw_model_id_passes_through_unchanged():
    chain = get_fallback_chain({
        "fallback_providers": [
            {"provider": "xai-oauth", "model": "grok-4.3", "reasoning_effort": "low"},
        ],
    })
    assert chain == [{"provider": "xai-oauth", "model": "grok-4.3", "reasoning_effort": "low"}]


def test_unknown_alias_is_dropped_not_sent_to_the_wire():
    chain = get_fallback_chain({
        "model_aliases": {"sonnet": {"model": "claude-sonnet-5-5", "provider": "custom:claude-proxy"}},
        "fallback_providers": [{"model": "not-an-alias"}],
    })
    assert chain == []
