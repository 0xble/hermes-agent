"""The main-agent last-resort fallback must rebuild the main runtime's own endpoint.

A named custom main provider runs as bare ``custom`` with its endpoint only in the live runtime's
``base_url``. Re-resolving the bare name scanned every credentialed API-key provider and built a
Gemini client for the main model, so the hop could never succeed (title generation, 2026-12-08)."""

import pytest

from agent import auxiliary_client as aux

BASE_URL = "http://127.0.0.1:8317/v1"
RUNTIME = {
    "provider": "custom", "requested_provider": "custom:claude-proxy", "model": "claude-opus-5-5",
    "base_url": BASE_URL, "api_key": "proxy-key", "api_mode": "anthropic_messages",
}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model:\n  default: claude-opus-5-5\n  provider: auto\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    # A credentialed Gemini account is what the bare-name scan lands on.
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-test-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    aux._reset_aux_unhealthy_cache()
    yield
    aux._reset_aux_unhealthy_cache()


def _fallback(**kwargs):
    return aux._try_main_agent_model_fallback("custom:cpa-chat", "title_generation", reason="timeout", **kwargs)


def test_main_agent_fallback_reaches_the_main_runtime_endpoint_not_gemini():
    client, model, label = _fallback(main_runtime=RUNTIME)

    assert client is not None
    assert "GeminiNativeClient" not in type(client).__name__
    assert str(client.base_url).startswith("http://127.0.0.1:8317")
    assert (model, label) == ("claude-opus-5-5", "main-agent(custom)")


def test_main_agent_fallback_reads_the_turn_bound_runtime_when_none_is_passed():
    with aux.scoped_runtime_main(RUNTIME):
        client, _model, _label = _fallback()

    assert client is not None and str(client.base_url).startswith("http://127.0.0.1:8317")


def test_ladder_hands_its_route_runtime_to_the_main_agent_hop(monkeypatch):
    seen = {}

    def fake(*_args, **kwargs):
        seen.update(kwargs)
        return None, None, ""

    monkeypatch.setattr(aux, "_try_main_agent_model_fallback", fake)
    monkeypatch.setattr(aux, "_try_configured_fallback_chain", lambda *a, **k: (None, None, ""))
    monkeypatch.setattr(aux, "_next_fallback_after_quarantine", lambda *a, **k: (None, None, ""))
    monkeypatch.setattr(aux, "_mark_provider_unhealthy", lambda *a, **k: None)
    route = aux._LadderRoute(
        client=None, task="title_generation", tag="", async_mode=False, base_info=BASE_URL,
        resolved_provider="custom:cpa-chat", resolved_model="m", resolved_base_url=BASE_URL,
        resolved_api_key=None, resolved_api_mode=None, final_model="m", main_runtime=RUNTIME,
        route_info=None, timeout=5.0,
    )
    class _ApiError(Exception):
        status_code = 429

    ladder = aux._ladder_provider_fallback(
        aux._failure(route, _ApiError("Error code: 429 - model_cooldown")), route)
    assert aux._drive_ladder(ladder, lambda step: None) is None

    assert seen["main_runtime"] == RUNTIME
