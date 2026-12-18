"""Check channel intake policy, model selection and transcript persistence."""
import json
import threading
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.run import GatewayRunner
from gateway.config import GatewayConfig, Platform
from gateway.session import AsyncSessionStore, SessionSource, SessionStore
from gateway.platforms.event import MessageEvent, MessageType
from persistence_assembly import open_persistence, profile_scope


@pytest.fixture
def harness(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from gateway import run
    monkeypatch.setattr(run, "_hermes_home", tmp_path)
    config = {"model": {"default": "normal-model", "provider": "openrouter"}}
    monkeypatch.setattr(run, "_load_gateway_config", lambda: config)
    db = open_persistence(profile_scope(home=tmp_path))
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    store._db = db
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    runner.adapters = {}
    runner._voice_mode = {}
    runner._session_model_overrides = {}
    runner._running_agents = {}
    runner._pending_one_turn_model_restores = {}
    runner._agent_cache = {}
    runner._agent_cache_lock = threading.RLock()
    runner.session_store = store
    runner._async_session_store = AsyncSessionStore(store)
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", user_id="4", thread_id="9")
    entry = store.get_or_create_session(source)
    def event(text):
        return MessageEvent(text=text, source=source, message_type=MessageType.TEXT)
    monkeypatch.setattr("agent.models_dev.fetch_models_dev", dict)
    yield runner, store, entry, config, event, db
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["ignored", "/goal ignored", "/model ignored --global"])
@pytest.mark.parametrize("ignored,chat_id", [
    (["C_IGNORED"], "C_IGNORED"),
    (["C_IGNORED"], "C_IGNORED:1712345678.000001"),
    (["*"], "C_OTHER"),
])
async def test_ignored_slack_ingress_precedes_admission_and_command_replies(
    harness, monkeypatch, tmp_path, text, ignored, chat_id
):
    from gateway.config import PlatformConfig
    runner, _store, _entry, _config, _event, _db = harness
    runner.config = GatewayConfig(platforms={
        Platform.SLACK: PlatformConfig(enabled=True, extra={"ignored_channels": ignored}),
    })
    unloaded = SessionStore(tmp_path / "unloaded" / "sessions", runner.config)
    runner.session_store = unloaded
    admission = AsyncMock(side_effect=AssertionError("ignored event reached admission"))
    monkeypatch.setattr(runner, "_hm_admit_event", admission)
    incoming = MessageEvent(text=text, message_type=MessageType.TEXT,
                            source=SessionSource(platform=Platform.SLACK, chat_id=chat_id, user_id="4"))
    assert await runner._handle_message(incoming) is None
    admission.assert_not_awaited()
    assert not unloaded._loaded
    assert not unloaded.sessions_dir.exists()


def test_ingress_preflight_uses_canonical_intake_policy_not_runtime_bot(harness, monkeypatch):
    from gateway.config import PlatformConfig
    runner, _store, _entry, _config, _event, _db = harness
    runner.config = GatewayConfig(multiplex_profiles=True, platforms={
        Platform.SLACK: PlatformConfig(enabled=True, extra={"ignored_channels": ["C_DEFAULT"]}),
    })
    intake = SimpleNamespace(config=PlatformConfig(enabled=True, extra={"ignored_channels": ["C_INTAKE"]}))
    calls = []
    def canonicalize(source):
        calls.append("identity")
        source.profile = "runtime"
    def receiving_adapter(source):
        assert source.profile == "runtime"
        calls.append("intake")
        return intake
    monkeypatch.setattr(runner, "_canonicalize", canonicalize)
    monkeypatch.setattr(runner, "_intake_adapter_for", receiving_adapter)
    for chat_id, accepted in [("C_INTAKE", False), ("C_DEFAULT", True)]:
        incoming = MessageEvent(text="ignored", message_type=MessageType.TEXT,
                                source=SessionSource(platform=Platform.SLACK, chat_id=chat_id, user_id="4"))
        assert runner._hm_preflight_event(incoming) is accepted
    assert calls == ["identity", "intake", "identity", "intake"]


@pytest.mark.asyncio
async def test_internal_slack_event_bypasses_channel_gate(harness, monkeypatch):
    from gateway.config import PlatformConfig
    runner, _store, _original, _config, _event, _db = harness
    runner.config = GatewayConfig(platforms={
        Platform.SLACK: PlatformConfig(enabled=True, extra={"ignored_channels": ["C_PRIVATE"]}),
    })
    source = SessionSource(platform=Platform.SLACK, chat_id="C_PRIVATE", user_id="4")
    seen = []
    async def admit(incoming):
        seen.append(incoming)
    monkeypatch.setattr(runner, "_hm_admit_event", admit)
    incoming = MessageEvent(text="internal", message_type=MessageType.TEXT, source=source, internal=True)
    assert await runner._handle_message(incoming) is None
    assert seen == [incoming]


PROVIDERS = {
    "main": {"base_url": "http://127.0.0.1:9/v1", "api_mode": "chat_completions", "api_key": "main-key",
             "models": {"normal-model": {"context_length": 128000}}},
    "secondary": {"base_url": "http://127.0.0.1:9/v2", "api_mode": "chat_completions", "api_key": "secondary-key",
                "models": {"secondary-model": {"context_length": 128000}}},
}


def test_switch_model_treats_missing_explicit_provider_as_none_given(monkeypatch):
    # The provider's model listing is the only network read in model routing.
    monkeypatch.setattr("hermes_cli.models.fetch_api_models", lambda *a, **kw: ["normal-model", "secondary-model"],
                        raising=False)
    monkeypatch.setattr("agent.model_metadata.fetch_model_metadata", lambda *a, **kw: {})
    from hermes_cli.model_switch import switch_model
    kwargs = dict(raw_input="secondary-model", current_provider="custom:main", current_model="normal-model",
                  current_base_url=PROVIDERS["main"]["base_url"], current_api_key="main-key",
                  user_providers=PROVIDERS, custom_providers=[])
    unset, empty = switch_model(**kwargs, explicit_provider=None), switch_model(**kwargs, explicit_provider="")
    assert (unset.success, unset.target_provider, unset.new_model) == (
        empty.success, empty.target_provider, empty.new_model) == (True, "secondary", "secondary-model")
    assert unset.base_url == empty.base_url == PROVIDERS["secondary"]["base_url"]


@pytest.fixture
def compression_boundary(harness, monkeypatch, tmp_path, request):
    runner, _store, _entry, _original_config, make_event, db = harness
    home = tmp_path
    # Keep the normal agent/compressor/provider lifecycle. Only external model and
    # Hindsight clients are deterministic, and every real store lives in this home.
    config = {
        "model": {"default": "gpt-4.1", "context_length": 128000},
        "compression": {
            "enabled": False, "in_place": True, "checkpoint_required": getattr(request, "param", True),
            "protect_first_n": 0, "protect_last_n": 2,
        },
        "memory": {"provider": "hindsight"},
        "platform_toolsets": {"telegram": []},
        "checkpoints": {"enabled": False},
    }
    import hermes_yaml
    (home / "config.yaml").write_text(hermes_yaml.safe_dump(config))
    (home / "hindsight").mkdir(exist_ok=True)
    (home / "hindsight" / "config.json").write_text(json.dumps({
        "mode": "cloud", "api_url": "https://hindsight.invalid", "bank_id": "compress-test",
        "auto_retain": True, "retain_every_n_turns": 1, "retain_async": False,
    }))
    from gateway import run
    monkeypatch.setattr(run, "_load_gateway_config", lambda: config)
    monkeypatch.setattr(run, "_resolve_gateway_model", lambda *a, **kw: "gpt-4.1")
    monkeypatch.setattr(run, "_resolve_runtime_agent_kwargs", lambda *a, **kw: {
        "provider": "openai", "api_key": "test-key", "api_mode": "chat_completions",
        "base_url": "https://model.invalid/v1",
    })
    monkeypatch.setattr("agent.process_bootstrap.OpenAI", MagicMock())
    monkeypatch.setattr("agent.model_metadata.fetch_model_metadata", lambda *a, **kw: {})
    client = SimpleNamespace(
        aretain=AsyncMock(return_value=SimpleNamespace()),
        aretain_batch=AsyncMock(return_value=SimpleNamespace()),
        arecall=AsyncMock(return_value=SimpleNamespace(results=[])),
        aclose=AsyncMock(), close=MagicMock(),
    )
    from plugins.memory.hindsight import HindsightMemoryProvider
    monkeypatch.setattr(HindsightMemoryProvider, "_new_cloud_client", lambda self: client)
    summary_calls = []
    summary_text = "Compressed history: the saved discussion."

    def summarize(**kwargs):
        summary_calls.append(deepcopy(kwargs["messages"]))
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=summary_text), finish_reason="stop",
        )])

    monkeypatch.setattr("agent.context_compressor.call_llm", summarize)
    runner._session_db = db
    return runner, db, home, client, summary_calls, summary_text, make_event("").source


def event(src, text):
    return MessageEvent(text=text, source=src, message_type=MessageType.TEXT)


async def dispatch(runner, src, text):
    """Use the registry dispatch and executor used at ingress."""
    incoming = event(src, text)
    handled, result = await runner._hm_dispatch_canonical_command(
        incoming, src, runner._session_key_for_source(src), incoming.get_command(),
    )
    assert handled is True
    return result


def append_turn(runner, src, sid, user, assistant):
    # Both agent-backed and gateway-backed providers use this transcript sink.
    runner.session_store.append_to_transcript(sid, {"role": "user", "content": user})
    runner.session_store.append_to_transcript(sid, {"role": "assistant", "content": assistant})


def saved_messages(db, sid):
    return [message.as_openai_message() for message in db.messages.read_conversation(sid)]


@pytest.mark.asyncio
@pytest.mark.parametrize("compression_boundary", [False], indirect=True)
async def test_manual_compress_persists_in_place(compression_boundary):
    runner, db, home, _hindsight, calls, summary, src = compression_boundary
    entry = runner.session_store.get_or_create_session(src)
    sid = entry.session_id
    for turn in range(10):
        append_turn(runner, src, sid, f"Normal request {turn}: " + "ordinary detail " * 80,
                    f"Normal response {turn}: " + "ordinary answer " * 80)
    before = runner.session_store.load_transcript(sid)
    result = await dispatch(runner, src, "/compress --level 3")
    after = runner.session_store.load_transcript(sid)
    assert "compressed" in result.lower(), result
    assert len(calls) == 1
    assert entry.session_id == sid
    assert len(after) < len(before)
    assert summary in json.dumps(after)
    assert summary in json.dumps(saved_messages(db, sid))
    assert any(summary.encode() in path.read_bytes() for path in home.rglob("*") if path.is_file())
