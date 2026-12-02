from agent import model_metadata


def test_grok_47_oauth_replaces_stale_context_length(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    base = "https://api.x.ai/v1"
    model_metadata.save_context_length("grok-4.7", base, 256_000)
    assert model_metadata.get_model_context_length(
        "grok-4.7", base_url=base, api_key="", provider="xai-oauth"
    ) == 500_000