"""The hygiene pre-check resolves the session's model/credential runtime off the event loop.

Before: it resolved synchronously on the gateway event loop (an auth-store lock, config and pool
reads, for Nous a TLS client), so every other session's frames and RPCs waited for it.
"""
import asyncio
from types import SimpleNamespace

from gateway.run import GatewayRunner


def test_the_hygiene_check_never_resolves_credentials_on_the_event_loop(monkeypatch):
    import gateway.run as gateway_run

    config = {"model": {"provider": "custom", "default": "m", "base_url": "http://127.0.0.1:9/v1"}}
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: config)
    on_loop: list[bool] = []

    def resolve(_runner, *, source, skey, user_config=None, **_kw):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return "m", {"provider": "custom", "base_url": "http://127.0.0.1:9/v1", "api_key": "k"}, None, False

    monkeypatch.setattr("gateway.run_turn_prepare.load_runtime_for_source", resolve)
    runner = GatewayRunner.__new__(GatewayRunner)
    hs = asyncio.run(runner._hmwa_hygiene_settings(SimpleNamespace(platform=None, chat_id="c"), "sk"))

    assert on_loop == [False], f"resolutions (True = on the event loop): {on_loop}"
    assert (hs.model, hs.api_key, hs.base_url) == ("m", "k", "http://127.0.0.1:9/v1")
