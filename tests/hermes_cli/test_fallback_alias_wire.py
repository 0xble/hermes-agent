"""An alias named in a fallback entry reaches the provider as the alias's wire model.

Validation already expands aliases for identity and family checks. The chains the runtime
walks used to pass the alias name through unchanged, so a proxy answered 400
"unknown provider for model sonnet". These cover the shared boundary every chain uses.
"""

from hermes_cli.fallback_config import expand_fallback_chain, get_cron_fallback_chain, get_fallback_chain, scoped_fallback_chain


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


def test_unresolved_entry_without_a_provider_is_dropped():
    chain = get_fallback_chain({
        "model_aliases": {"sonnet": {"model": "claude-sonnet-5-5", "provider": "custom:claude-proxy"}},
        "fallback_providers": [{"model": "not-an-alias"}],
    })
    assert chain == []


def test_delegation_alias_retargeting_reaches_the_new_wire_route(monkeypatch):
    from agent import auxiliary_client
    from agent.route_binding import resolve_route_entry_client
    from hermes_cli import config

    cfg = _config()
    cfg["model_aliases"]["sonnet"]["base_url"] = "https://relay.example/v1"
    monkeypatch.setattr(config, "load_config_readonly", lambda: cfg)
    chain = scoped_fallback_chain(None, [{
        "provider": "anthropic", "model": "sonnet", "reasoning_effort": False,
        "base_url": "https://old.example/v1", "key_env": "OLD_API_KEY",
    }], pinned=True, owner="delegation")
    assert chain is not None
    entry, = chain
    seen = {}

    def resolve(provider, **kwargs):
        seen.update(provider=provider, **kwargs)
        return object(), kwargs["model"]

    monkeypatch.setattr(auxiliary_client, "resolve_provider_client", resolve)
    bound = resolve_route_entry_client(entry, entry["provider"], entry["model"])
    assert bound.model == "claude-sonnet-5-5"
    assert seen["provider"] == "custom"
    assert seen["explicit_base_url"] == "https://relay.example/v1"
    assert seen["explicit_api_key"] is None
    assert entry["reasoning_effort"] is False


def test_same_provider_alias_keeps_entry_transport_fields():
    cfg = _config()
    entry = {"provider": "custom:claude-proxy", "model": "sonnet", "base_url": "https://old.example/v1",
             "api_mode": "anthropic_messages", "transport": "anthropic", "key_env": "OLD_KEY"}
    expanded = expand_fallback_chain([entry], cfg)
    assert expanded == [{**entry, "model": "claude-sonnet-5-5", "reasoning_effort": "medium"}]


def test_different_provider_alias_replaces_old_transport_fields():
    cfg = _config()
    entry = {"provider": "anthropic", "model": "grok", "base_url": "https://old.example/v1",
             "api_mode": "anthropic_messages", "transport": "anthropic", "key_env": "OLD_KEY"}
    expanded = expand_fallback_chain([entry], cfg)
    assert expanded == [{"provider": "xai-oauth", "model": "grok-4.7"}]


def test_default_alias_keeps_model_section_transport_when_same_provider():
    from hermes_cli.model_alias_runtime import read_default_route_field
    cfg = _config()
    cfg["model"].update(base_url="https://old.example/v1", api_mode="anthropic_messages")
    assert read_default_route_field(cfg, "model") == "claude-opus-5-5"
    assert read_default_route_field(cfg, "provider") == "custom:claude-proxy"
    assert read_default_route_field(cfg, "base_url") == "https://old.example/v1"
    assert read_default_route_field(cfg, "api_mode") == "anthropic_messages"


def test_aux_reads_default_alias_as_one_route(monkeypatch):
    from agent import auxiliary_client as aux
    from hermes_cli import config

    cfg = _config()
    cfg["model"]["provider"] = "old-provider"
    cfg["model"]["base_url"] = "https://old.example/v1"
    cfg["model_aliases"]["opus"]["base_url"] = "https://relay.example/v1"
    monkeypatch.setattr(config, "load_config_readonly", lambda: cfg)
    monkeypatch.setattr(config, "load_config", lambda: cfg)
    assert aux._read_main_model() == "claude-opus-5-5"
    assert aux._read_main_provider() == "custom"
    assert aux._read_main_base_url() == "https://relay.example/v1"


def test_session_model_settings_do_not_attach_old_url_to_retargeted_default_alias():
    from types import SimpleNamespace
    from gateway.platforms.session_model import _resolve_session_model_settings
    cfg = _config()
    cfg["model"].update(default="grok", base_url="https://old.example/v1")
    runner = SimpleNamespace(_session_key_for_source=lambda s: "k", _session_model_override=lambda k: None,
                             session_store=None, _channel_override_for=lambda s: None)
    settings = _resolve_session_model_settings(runner, object(), cfg)
    assert (settings["provider"], settings["model"], settings["base_url"]) == ("xai-oauth", "grok-4.7", "")


def test_keyed_same_provider_alias_replaces_only_the_credential():
    cfg = _config()
    cfg["model_aliases"]["keyed"] = {"model": "claude-haiku-5", "provider": "custom:claude-proxy", "api_key": "alias-key"}
    entry = {"provider": "custom:claude-proxy", "model": "keyed", "base_url": "https://proxy.example/v1",
             "api_mode": "anthropic_messages", "transport": "anthropic", "key_env": "OLD_KEY", "api": "old-inline"}
    expanded = expand_fallback_chain([entry], cfg)
    assert expanded == [{"provider": "custom:claude-proxy", "model": "claude-haiku-5",
                         "base_url": "https://proxy.example/v1", "api_mode": "anthropic_messages",
                         "transport": "anthropic", "api_key": "alias-key"}]


def test_retargeting_alias_drops_legacy_inline_api_key():
    cfg = _config()
    entry = {"provider": "anthropic", "model": "grok", "api": "old-inline"}
    assert expand_fallback_chain([entry], cfg) == [{"provider": "xai-oauth", "model": "grok-4.7"}]


def test_malformed_default_alias_falls_back_to_raw_default_in_lenient_readers():
    from hermes_cli.model_alias_runtime import default_route_or_raw
    from gateway.session_local_migration import _profile_defaults
    from gateway.slash_commands_session import _branch_session_model
    cfg = _config()
    cfg["model_aliases"]["opus"]["reasoning_effort"] = "not-an-effort"
    assert default_route_or_raw(cfg).name == ""
    assert _profile_defaults(cfg["model"], cfg) == {"opus"}
    assert _branch_session_model(cfg) == "opus"


def test_legacy_row_saved_with_default_alias_name_still_matches_profile_default():
    from gateway.session_local_migration import _profile_defaults
    cfg = _config()
    assert _profile_defaults(cfg["model"], cfg) == {"opus", "claude-opus-5-5"}
