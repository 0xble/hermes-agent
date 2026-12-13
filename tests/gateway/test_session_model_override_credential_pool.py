"""Session /model overrides must attach credential_pool for 402 rotation."""

from __future__ import annotations

from gateway.run import GatewayRunner


def test_fast_session_override_includes_credential_pool(monkeypatch):
    runner = object.__new__(GatewayRunner)
    runner._session_model_overrides = {
        "sess-1": {
            "model": "kimi-k2.7",
            "provider": "custom:hyper",
            "api_key": "sk-test",
            "base_url": "https://hyper.charm.land/v1",
            "api_mode": "chat_completions",
        },
    }
    fake_pool = object()

    monkeypatch.setattr(
        "gateway.run._resolve_gateway_model",
        lambda _uc=None: "default-model",
    )
    monkeypatch.setattr(
        "gateway.run._credential_pool_for_provider",
        lambda provider, *_model, **kwargs: fake_pool if provider == "custom:hyper" else None,
    )

    model, runtime = runner._resolve_session_agent_runtime(session_key="sess-1")

    assert model == "kimi-k2.7"
    assert runtime.get("credential_pool") is fake_pool


def test_reattached_pool_is_selected_for_the_session_model_not_the_default(monkeypatch):
    """#132232: the pool a /model session re-attaches is resolved for the session's model; resolved for
    config's default, accounts benched only for the default vanish from the session's rotation."""
    seen: list = []

    def resolver(provider, target_model=None):
        seen.append((provider, target_model))
        return {"provider": provider, "api_key": "sk-refreshed",
                "base_url": "https://chatgpt.com/backend-api/codex", "credential_pool": f"pool-for-{target_model}"}

    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", resolver)
    monkeypatch.setattr("gateway.run._resolve_gateway_model", lambda _uc=None: "benched-default")
    runner = object.__new__(GatewayRunner)
    runner._session_model_overrides = {"sess-1": {
        "model": "allowed-override", "provider": "openai-codex", "api_key": "sk-session",
        "base_url": "https://chatgpt.com/backend-api/codex", "api_mode": "codex_responses"}}

    _, runtime = runner._resolve_session_agent_runtime(session_key="sess-1")
    _, cached = runner._apply_session_model_override("sess-1", "benched-default", {})

    assert runtime["credential_pool"] == cached["credential_pool"] == "pool-for-allowed-override"
    assert seen and set(seen) == {("openai-codex", "allowed-override")}


def test_restored_cross_origin_alias_does_not_rebind_provider_pool(monkeypatch):
    from gateway.run_turn_prepare import resolve_override_runtime_kwargs, resolve_stored_override
    from hermes_cli.runtime_provider_missing_key import NO_KEY_PLACEHOLDER

    target = "https://alias.example/v1"
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider",
                        lambda *a, **kw: {"provider": "openai", "base_url": "https://api.openai.com/v1",
                                          "api_key": "provider-only", "credential_pool": object()})
    monkeypatch.setattr("gateway.run._credential_pool_for_provider", lambda *a, **kw: object())
    resolved = resolve_override_runtime_kwargs("openai", "m", target)
    assert resolved["api_key"] == NO_KEY_PLACEHOLDER and resolved["credential_pool"] is None
    _, restored = resolve_stored_override({**resolved, "base_url": target}, "m")
    assert restored["api_key"] == NO_KEY_PLACEHOLDER and restored["credential_pool"] is None
    _, cached = GatewayRunner._apply_model_override({**resolved, "base_url": target}, "m", {"credential_pool": object()})
    assert cached["api_key"] == NO_KEY_PLACEHOLDER and cached["credential_pool"] is None
