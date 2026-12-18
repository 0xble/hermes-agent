"""``telegram_topic`` creates and edits Telegram DM topics as Hermes sessions.

Driven through the real gateway objects: a real ``SessionStore`` (routing write-through, restart
rehydration), a real profile store (titles, topic bindings, icon state) and the runner's own
``/model`` and ``/reasoning`` commit paths. Only Telegram and model resolution are faked.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.session import SessionSource, SessionStore
from gateway.telegram_topic_sessions import TopicRequestError, TopicSpec, create_topic_session, edit_topic_session
from persistence_assembly import open_persistence, profile_scope
from plugins.platforms.telegram.adapter import TelegramAdapter
from tests.fixtures.storage_seed import seed_session

CHAT = "2027045491"
ICONS = [{"emoji": "🧵", "custom_emoji_id": "icon-thread"}, {"emoji": "💡", "custom_emoji_id": "icon-idea"}]


class FakeTelegram:
    """The Bot API surface the topic path uses, recording every call."""

    def __init__(self, thread_id=4242):
        self.thread_id = thread_id
        self.username = "hermes_test_bot"
        self.created, self.renamed, self.sent, self.admitted = [], [], [], []

    def _current_bot_username(self):
        return self.username

    async def get_forum_topic_icon_options(self):
        return list(ICONS)

    async def _create_dm_topic(self, chat_id, name, icon_color=None, icon_custom_emoji_id=None):
        self.created.append({"chat_id": chat_id, "name": name, "icon": icon_custom_emoji_id})
        return self.thread_id

    async def rename_dm_topic(self, **kwargs):
        self.renamed.append(kwargs)
        return True

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append({"chat_id": chat_id, "content": content, "metadata": metadata})
        return SimpleNamespace(success=True, message_id="m1")

    async def handle_message(self, event):
        self.admitted.append(event)
        event._gateway_accepted = True


def _source(thread_id=None):
    return SessionSource(platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id=CHAT,
                         user_name="Brian", chat_name="Brian", thread_id=thread_id)


def _model_result(model="gpt-test", provider="openai-codex"):
    return SimpleNamespace(success=True, new_model=model, target_provider=provider, api_key="sk-x",
                           base_url="https://example.invalid/v1", api_mode="chat_completions",
                           request_overrides={}, runtime_capabilities={}, provider_label=provider,
                           warning_message="", model_info=None, alias_endpoint_applied=False)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.run._load_gateway_config", lambda *_: {
        "model": {"default": "gpt-test", "provider": "openai-codex"},
    })
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs", lambda: {
        "provider": "openai-codex", "api_key": "sk-x",
    })
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", lambda provider, **_: {
        "provider": provider, "api_key": "sk-x",
    })
    monkeypatch.setattr("gateway.run._credential_pool_for_provider", lambda provider, target_model=None, base_url=None: None)
    # The profile home is the active scope: the runner and its session store resolve this state.db.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db = open_persistence(profile_scope(home=tmp_path))
    db.routing.enable_topic_mode(chat_id=CHAT, user_id=CHAT)
    home = SimpleNamespace(path=tmp_path, db=db, stores=[])
    yield home
    for store in home.stores:
        store.close_all_db_handles()
    db.close()


def _runner(home, adapter, *, auto_icons=False):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(
        enabled=True, token="***", extra={"auto_topic_icons": auto_icons})})
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = SessionStore(sessions_dir=home.path / "sessions", config=runner.config)
    # One state.db behind both the routing index and the title/binding store, as in production: the
    # store and the runner resolve the active profile's handle on it.
    home.stores.append(runner.session_store)
    runner._agent_cache, runner._agent_cache_lock = {}, None
    runner._session_model_overrides = {}
    runner._pending_model_notes = {}
    runner._load_reasoning_config = lambda model="", **_kwargs: {"enabled": True, "effort": "medium"}
    runner._delivery_adapter_for = lambda source: adapter
    runner._record_switch_metrics = MagicMock()
    runner._perform_model_switch = AsyncMock(return_value=(_model_result(), None))
    runner._model_selection_warning = AsyncMock(return_value=None)  # no pricing lookups in tests
    return runner


async def _seed_caller(runner, home, thread_id="297206", title="Calling Topic", icon="🧵"):
    source = _source(thread_id=thread_id)
    entry = await runner.async_session_store.get_or_create_session(source)
    await home.db.aio.sessions.set_title_in_lineage(entry.session_id, title)
    if icon:
        home.db.routing.record_topic_icon(chat_id=CHAT, thread_id=thread_id, custom_emoji_id=None, emoji=icon, owner="manual")
    return entry


@pytest.mark.asyncio
@pytest.mark.parametrize("immediate", [False, True])
async def test_retire_tool_preserves_immediate_mode(monkeypatch, immediate):
    import gateway.telegram_retire as retirement
    import gateway.outbound.send as send_tool
    import tools.telegram_topic_tool as topic_tool

    runner, source = object(), _source(thread_id="297206")
    request = AsyncMock(return_value={"status": "queued"})
    monkeypatch.setattr(retirement, "request", request)
    monkeypatch.setattr(topic_tool, "_live_runner", lambda: runner)
    monkeypatch.setattr(topic_tool, "_calling_source", lambda _: source)

    async def dispatch(_runner, make_coro, _error):
        return await make_coro()

    monkeypatch.setattr(send_tool, "_dispatch_on_gateway_loop", dispatch)
    result = json.loads(await topic_tool.telegram_topic_tool(
        {"action": "retire", "target": "Owner", "now": immediate},
    ))

    assert result["status"] == "queued"
    request.assert_awaited_once_with(runner, source, target="Owner", now=immediate, cancel=False,
                                     owners=None, reason="", generation="", context="")
    assert topic_tool.TELEGRAM_TOPIC_SCHEMA["parameters"]["properties"]["now"]["type"] == "boolean"


@pytest.mark.asyncio
@pytest.mark.parametrize("supplied", ["", "old-generation", "wrong-generation"])
async def test_retire_tool_fences_preparation_even_when_the_model_omits_generation(monkeypatch, supplied):
    import gateway.telegram_retire as retirement
    import gateway.outbound.send as send_tool
    import tools.telegram_topic_tool as topic_tool

    source = _source(thread_id="297206")
    from gateway.session_state import TurnState
    turn = TurnState(event=SimpleNamespace(metadata={"retirement_generation": "old-generation"}))
    runner = SimpleNamespace(_session_state=lambda _: SimpleNamespace(turn=turn),
                             _session_key_for_source=lambda _: "caller-key")
    request = AsyncMock(return_value={"status": "queued"})
    monkeypatch.setattr(retirement, "request", request)
    monkeypatch.setattr(topic_tool, "_live_runner", lambda: runner)
    monkeypatch.setattr(topic_tool, "_calling_source", lambda _: source)
    async def dispatch(_runner, make_coro, _error):
        return await make_coro()
    monkeypatch.setattr(send_tool, "_dispatch_on_gateway_loop", dispatch)
    result = json.loads(await topic_tool.telegram_topic_tool({
        "action": "retire", "owners": {"goal": "Owner"}, "reason": "Same subject.",
        "message": "Preserve the maintenance limit.", "generation": supplied,
    }))
    if supplied == "wrong-generation":
        assert "does not match" in str(result)
        request.assert_not_awaited()
    else:
        assert result["status"] == "queued"
        request.assert_awaited_once_with(runner, source, target=None, now=False, cancel=False,
            owners={"goal": "Owner"}, reason="Same subject.", generation="old-generation",
            context="Preserve the maintenance limit.")


@pytest.mark.asyncio
async def test_named_role_create_and_edit_use_gateway_loader_not_runner(home, monkeypatch):
    import gateway.run as gateway_run

    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {
        "model": {"default": "main"},
        "model_aliases": {"attended": {"model": "attended-model", "provider": "openrouter"}},
    })
    adapter = FakeTelegram()
    adapter.get_forum_topic_icon_options = AsyncMock(return_value=list(ICONS))
    runner = _runner(home, adapter)
    await _seed_caller(runner, home)
    assert not hasattr(runner, "_load_gateway_config")

    created = await create_topic_session(runner, _source(), TopicSpec(name="Held", icon="💡", model="attended"))
    assert created["model"] == "attended-model"
    assert created["provider"] == "openrouter"

    edited = await edit_topic_session(runner, _source(), created["thread_id"], TopicSpec(model="attended"))
    assert edited["model"] == "attended-model"
    assert edited["provider"] == "openrouter"


@pytest.mark.asyncio
async def test_create_binds_a_new_session_with_every_setting_and_starts_it(home):
    adapter = FakeTelegram()
    adapter.get_forum_topic_icon_options = AsyncMock(return_value=list(ICONS))
    runner = _runner(home, adapter)
    await _seed_caller(runner, home)

    result = await create_topic_session(runner, _source(thread_id="297206"), TopicSpec(
        name="Planning Room", icon="💡", model="gpt-test", provider="openai-codex",
        reasoning="xhigh", message="/title is not a command here: read the plan"))

    # Topic created in the caller's chat with the chosen icon, never inside the caller's topic.
    assert adapter.created == [{"chat_id": int(CHAT), "name": "Planning Room", "icon": "icon-idea"}]
    dest = _source(thread_id="4242")
    key = runner._session_key_for_source(dest)
    sid = result["session_id"]
    assert result["thread_id"] == "4242" and result["relay"] == f"hermes:default/{sid}"
    assert result["icon"] == "💡"
    assert result["warnings"] == []
    adapter.get_forum_topic_icon_options.assert_awaited_once()
    # Bound session, user-authority title, icon recorded as manual so auto-renames keep it.
    binding = home.db.routing.get_topic_binding(chat_id=CHAT, thread_id="4242")
    assert binding.session_id == sid and binding.session_key == key
    assert home.db.sessions.get_title(sid) == "Planning Room"
    assert home.db.sessions.get_title_source(sid).value == "user"
    assert home.db.routing.get_topic_icon_state(chat_id=CHAT, thread_id="4242").owner == "manual"
    assert await home.db.aio.routing.recent_topic_icons(chat_id=CHAT) == ("💡",)
    # The brief is shown in the topic and admitted as the session's first turn, never as a command.
    expected_origin = "Split from [🧵 Calling Topic](https://t.me/hermes_test_bot/297206/297206)"
    assert cast(Any, TelegramAdapter).format_message(None, expected_origin) == expected_origin
    assert adapter.sent[0]["content"].startswith("**Planning Room**\n\n/title is not a command here: read the plan")
    assert adapter.sent[0]["content"].endswith(f"*{expected_origin}*")
    assert adapter.sent[0]["metadata"] == {
        "thread_id": "4242", "rich_fallback_content": f"{expected_origin}\n\n/title is not a command here: read the plan"}
    turn = adapter.admitted[0]
    assert turn.internal and not turn.allow_gateway_control and not turn.is_command()
    assert turn.source.thread_id == "4242" and turn.text.startswith(expected_origin)
    # The turn is anchored on the shown brief, so the session's replies thread under it.
    assert turn.message_id == "m1" and turn.source.message_id == "m1"

    # A gateway restart keeps the chosen model and reasoning for that session.
    restarted = _runner(home, adapter)
    restarted._rehydrate_session_model_override(key)
    assert restarted._session_model_override(key)["model"] == "gpt-test"
    assert restarted._session_model_override(key)["provider"] == "openai-codex"
    assert restarted._resolve_session_reasoning_config(session_key=key) == {"enabled": True, "effort": "xhigh"}


@pytest.mark.asyncio
async def test_create_from_general_topic_uses_main_chat_origin_line(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)

    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡", message="start here"))

    assert adapter.sent[0]["content"].startswith("**Room**\n\nstart here")
    assert adapter.sent[0]["content"].endswith("*Split from the main chat*")
    assert adapter.admitted[0].text == "Split from the main chat\n\nstart here"


@pytest.mark.asyncio
async def test_create_from_topic_without_recorded_icon_omits_icon(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await _seed_caller(runner, home, icon="")

    await create_topic_session(runner, _source(thread_id="297206"), TopicSpec(name="Room", icon="💡", message="start here"))

    origin = "Split from [Calling Topic](https://t.me/hermes_test_bot/297206/297206)"
    assert adapter.sent[0]["content"].endswith(f"*{origin}*")
    assert adapter.admitted[0].text == f"{origin}\n\nstart here"


@pytest.mark.asyncio
async def test_create_validates_everything_before_touching_telegram(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)

    with pytest.raises(TopicRequestError, match="reasoning"):
        await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡", reasoning="extreme"))
    runner._perform_model_switch = AsyncMock(return_value=(None, "Unknown model nope"))
    with pytest.raises(TopicRequestError, match="Unknown model"):
        await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡", model="nope"))
    with pytest.raises(ValueError):
        await create_topic_session(runner, _source(), TopicSpec(name="x" * 200))
    assert adapter.created == []  # an invalid request never leaves an orphan topic


@pytest.mark.asyncio
async def test_unsupported_icon_creates_the_topic_once_with_a_warning(home):
    """Regression for #6710: an icon outside Telegram's set never refuses the create, so the caller
    does not retry and re-send its whole brief."""
    adapter = FakeTelegram()
    runner = _runner(home, adapter)

    result = await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="🔑", message="start here"))

    assert adapter.created == [{"chat_id": int(CHAT), "name": "Room", "icon": None}]
    assert result["thread_id"] == "4242" and result["brief_delivered"] and result["icon"] is None
    assert any("'🔑'" in warning and "no icon" in warning for warning in result["warnings"])
    assert home.db.routing.get_topic_binding(chat_id=CHAT, thread_id="4242").session_id == result["session_id"]
    assert len(adapter.admitted) == 1


@pytest.mark.asyncio
async def test_unsupported_icon_falls_back_to_a_fitting_catalog_icon(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)

    result = await create_topic_session(runner, _source(), TopicSpec(name="Brainstorm launch ideas", icon="🔑"))

    assert adapter.created == [{"chat_id": int(CHAT), "name": "Brainstorm launch ideas", "icon": "icon-idea"}]
    assert result["icon"] == "💡"
    assert any("'🔑'" in warning and "💡" in warning for warning in result["warnings"])
    # A fallback is not the caller's pick, so automatic icon selection may still replace it.
    assert home.db.routing.get_topic_icon_state(chat_id=CHAT, thread_id="4242").owner == "auto"


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_icons", [False, True])
async def test_create_without_an_icon_still_creates_the_topic(home, auto_icons):
    adapter = FakeTelegram()
    runner = _runner(home, adapter, auto_icons=auto_icons)

    result = await create_topic_session(runner, _source(), TopicSpec(name="Toolkit"))

    assert adapter.created == [{"chat_id": int(CHAT), "name": "Toolkit", "icon": None}]
    assert any("No topic icon was given" in warning for warning in result["warnings"])
    assert home.db.routing.get_topic_binding(chat_id=CHAT, thread_id="4242").session_id == result["session_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["empty", "failure"])
@pytest.mark.parametrize("requested_icon", ["", "💡"])
async def test_create_without_an_available_icon_set_warns_and_reports_no_icon(home, unavailable, requested_icon):
    adapter = FakeTelegram()
    adapter.get_forum_topic_icon_options = AsyncMock(
        return_value=[], side_effect=RuntimeError("network down") if unavailable == "failure" else None)
    runner = _runner(home, adapter, auto_icons=True)

    result = await create_topic_session(runner, _source(), TopicSpec(name="Toolkit", icon=requested_icon))

    assert adapter.created == [{"chat_id": int(CHAT), "name": "Toolkit", "icon": None}]
    assert result["icon"] is None
    assert any("icon" in warning.lower() and "unavailable" in warning.lower() for warning in result["warnings"])
    assert home.db.routing.get_topic_icon_state(chat_id=CHAT, thread_id="4242") is None
    assert home.db.routing.get_topic_binding(chat_id=CHAT, thread_id="4242").session_id == result["session_id"]
    adapter.get_forum_topic_icon_options.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("icon", "failed_write"), [("💡", "record_topic_icon"), ("", "record_topic_icon_history")])
async def test_icon_storage_failure_does_not_lose_or_repeat_the_opening(home, monkeypatch, icon, failed_write):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    original = getattr(type(home.db.routing), failed_write)
    monkeypatch.setattr(type(home.db.routing), failed_write, MagicMock(side_effect=RuntimeError("write failed")))
    result = await create_topic_session(runner, _source(), TopicSpec(
        name="Brainstorm launch ideas", icon=icon, message="start here", model="gpt-test", reasoning="xhigh"))

    assert result["brief_delivered"] and result["icon"] == "💡"
    assert any("icon storage" in warning for warning in result["warnings"])
    assert result["model_status"] == result["reasoning_status"] == "applied"
    assert len(adapter.created) == len(adapter.sent) == len(adapter.admitted) == 1
    assert adapter.sent[0]["metadata"]["thread_id"] == adapter.admitted[0].source.thread_id == "4242"
    assert adapter.admitted[0].message_id == "m1"
    assert adapter.admitted[0].text.endswith("start here")

    # Repair only the icon on the existing topic, never replay its opening.
    monkeypatch.setattr(type(home.db.routing), failed_write, original)
    await edit_topic_session(runner, _source(), "4242", TopicSpec(icon="💡"))
    assert len(adapter.created) == len(adapter.sent) == len(adapter.admitted) == 1
    assert await home.db.aio.routing.recent_topic_icons(chat_id=CHAT) == ("💡",)


@pytest.mark.asyncio
async def test_visible_brief_without_admission_is_not_reported_as_unsent(home):
    adapter = FakeTelegram()
    adapter.handle_message = AsyncMock()  # no gateway acceptance
    runner = _runner(home, adapter)
    with pytest.raises(TopicRequestError, match="shown.*admission.*Do not resend"):
        await create_topic_session(runner, _source(), TopicSpec(name="Room", message="start here"))
    assert len(adapter.sent) == 1
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_reports_the_created_topic_when_setup_fails(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    runner.session_store.get_or_create_session = MagicMock(side_effect=RuntimeError("db locked"))

    with pytest.raises(TopicRequestError, match="Topic 4242 was created.*thread_id=4242"):
        await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡"))


@pytest.mark.asyncio
async def test_create_refuses_a_model_that_needs_the_users_confirmation(home, monkeypatch):
    """Cost, data-training and large-context picks need the user's confirmation under /model; an
    agent cannot give it, so the tool refuses before any topic exists."""
    import hermes_cli.model_selection_guards as guards
    from hermes_cli.model_selection_guards import SelectionWarning

    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    del runner._model_selection_warning  # the real seam /model also uses
    runner._cached_agent_for = lambda key: None
    seen = []

    def _warn(model, **kwargs):
        seen.append((model, kwargs.get("provider")))
        return SelectionWarning(kind="cost", title="Expensive Model Warning", model=model,
                                provider=kwargs.get("provider") or "", message="$$$ per million tokens")
    monkeypatch.setattr(guards, "combined_selection_warning", _warn)

    with pytest.raises(TopicRequestError, match=r"Expensive Model Warning: gpt-test needs the user's confirmation"):
        await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡", model="gpt-test"))
    assert seen == [("gpt-test", "openai-codex")]
    assert adapter.created == []
    runner._perform_model_switch.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_reports_an_undelivered_brief_and_never_admits_it(home):
    adapter = FakeTelegram()
    adapter.send = AsyncMock(return_value=SimpleNamespace(success=False, error="Forbidden: topic closed"))
    runner = _runner(home, adapter)

    with pytest.raises(TopicRequestError, match=r"opening brief was not delivered: Forbidden: topic closed\. "
                                                r"Send it with relay to hermes:default/"):
        await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡", message="start here"))
    # The topic and its session exist and are bound; only the brief is missing, and the session never
    # starts working from a brief the user was not shown.
    assert home.db.routing.get_topic_binding(chat_id=CHAT, thread_id="4242").session_id
    assert adapter.admitted == []

    adapter.send = AsyncMock(side_effect=RuntimeError("network down"))
    with pytest.raises(TopicRequestError, match="not delivered: network down"):
        await create_topic_session(runner, _source(), TopicSpec(name="Room 2", icon="💡", message="start here"))
    assert adapter.admitted == []


@pytest.mark.asyncio
async def test_create_keeps_the_receiving_bots_routing_provenance(monkeypatch):
    """A multiplexed shared-bot turn must reach the bot that received it. The source goes through
    the gateway's real per-turn source cache, then the tool's copy, then the topic's copy, and
    every hop must keep the wire-invisible transport provenance."""
    import weakref
    from gateway.run import GatewayRunner
    from gateway.session_identity import RoutingIdentity, identity_of
    from tools import telegram_topic_tool as tool

    key = "agent:work:telegram:dm:2027045491:297206"
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_SESSION_KEY", key)
    receiving_bot = FakeTelegram()
    calling = _source(thread_id="297206")
    calling.profile = "work"
    calling._transport_adapter_ref = weakref.ref(receiving_bot)
    pinned = RoutingIdentity(transport_profile="default", runtime_profile="work",
                             authorization_home=Path("/h"), runtime_home=Path("/h/profiles/work"))
    calling._identity = pinned
    seen = []

    runner = object.__new__(GatewayRunner)
    runner._cache_session_source(key, calling)  # what a turn does at admission (run_turn.py)

    def _delivery_adapter_for(source):
        seen.append((getattr(source, "_transport_adapter_ref", lambda: None)(), identity_of(source)))
        return receiving_bot

    runner._delivery_adapter_for = _delivery_adapter_for
    copied = tool._calling_source(runner)
    assert copied is not calling and copied._transport_adapter_ref() is receiving_bot and identity_of(copied) is pinned

    from gateway.telegram_topic_sessions import _adapter
    from gateway.session_identity import replace_source
    _adapter(runner, replace_source(copied, thread_id=None), "_create_dm_topic")
    assert seen == [(receiving_bot, pinned)]


@pytest.mark.asyncio
async def test_a_create_that_failed_after_telegram_is_finished_by_the_suggested_edit(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    bind = runner._record_telegram_topic_binding
    runner._record_telegram_topic_binding = MagicMock(side_effect=RuntimeError("db locked"))

    with pytest.raises(TopicRequestError, match="action=edit thread_id=4242 name='Room' icon='💡' reasoning='high'") as err:
        await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡", reasoning="high"))
    assert home.db.routing.get_topic_binding(chat_id=CHAT, thread_id="4242") is None
    assert "action=edit" in str(err.value)

    runner._record_telegram_topic_binding = bind
    result = await edit_topic_session(runner, _source(), "4242", TopicSpec(name="Room", reasoning="high"))

    binding = home.db.routing.get_topic_binding(chat_id=CHAT, thread_id="4242")
    assert binding.session_id == result["session_id"]
    assert result["relay"] == f"hermes:default/{result['session_id']}"
    assert home.db.sessions.get_title(result["session_id"]) == "Room"
    key = runner._session_key_for_source(_source(thread_id="4242"))
    assert runner._resolve_session_reasoning_config(session_key=key) == {"enabled": True, "effort": "high"}


@pytest.mark.asyncio
async def test_a_model_edit_after_restart_resolves_against_the_topics_own_route(home, tmp_path, monkeypatch):
    """After a restart the in-memory override is empty until the next turn; a model-only edit must
    still resolve against the topic's persisted provider, not the global config's."""
    import gateway.run as gateway_run

    (tmp_path / "config.yaml").write_text("model:\n  default: global-model\n  provider: openrouter\n")
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡", model="gpt-test", provider="openai-codex"))

    restarted = _runner(home, adapter)
    restarted._is_session_running = lambda key: False
    await edit_topic_session(restarted, _source(), "4242", TopicSpec(model="gpt-test-2"))

    ctx = restarted._perform_model_switch.await_args.args[0]
    assert (ctx.current_model, ctx.current_provider) == ("gpt-test", "openai-codex")


@pytest.mark.asyncio
async def test_edit_follows_a_restored_binding_instead_of_repointing_the_topic(home):
    """`/topic <id>` restores an older session into a topic; the route moves only on the next
    message. An edit in between must act on the restored session and keep the binding, as a turn
    would, not rebind the topic to whatever the stale route points at."""
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    created = await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡"))
    older = seed_session(home.db, "older-session", "telegram")
    home.db.routing.bind_topic(chat_id=CHAT, thread_id="4242", user_id=CHAT,
                                session_key=runner._session_key_for_source(_source(thread_id="4242")),
                                session_id="older-session")

    result = await edit_topic_session(runner, _source(), "4242", TopicSpec(name="Renamed", reasoning="low"))

    assert result["session_id"] == "older-session" != created["session_id"]
    assert home.db.routing.get_topic_binding(chat_id=CHAT, thread_id="4242").session_id == "older-session"
    assert home.db.sessions.get_title("older-session") == "Renamed"
    assert home.db.sessions.get_title(created["session_id"]) == "Room"
    del older


@pytest.mark.asyncio
async def test_a_model_edit_on_a_restored_topic_resolves_and_lands_on_the_topics_route(home):
    """Model and reasoning overrides and the running-turn slot belong to the topic's route
    (session_key), and the binding heal's switch_session carries both overrides onto the restored
    session, so resolving before the heal reads the same route state the heal leaves behind.
    Resolving first keeps an invalid pick from binding or switching anything."""
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    created = await create_topic_session(runner, _source(), TopicSpec(
        name="Room", icon="💡", model="gpt-test", provider="openai-codex", reasoning="high"))
    key = runner._session_key_for_source(_source(thread_id="4242"))
    seed_session(home.db, "older-session", "telegram")
    home.db.routing.bind_topic(chat_id=CHAT, thread_id="4242", user_id=CHAT, session_key=key,
                                session_id="older-session")
    seen_running = []
    runner._is_session_running = lambda k: seen_running.append(k) or False

    # An invalid pick is refused before the heal, so it neither switches the route nor touches overrides.
    runner._perform_model_switch.return_value = (None, "unknown model")
    with pytest.raises(TopicRequestError, match="unknown model"):
        await edit_topic_session(runner, _source(), "4242", TopicSpec(model="nope"))
    assert runner.session_store.peek_session_id(key) == created["session_id"]
    assert runner.session_store.get_model_override(key)["model"] == "gpt-test"

    runner._perform_model_switch.return_value = (_model_result("gpt-test-2"), None)
    result = await edit_topic_session(runner, _source(), "4242", TopicSpec(model="gpt-test-2"))

    ctx = runner._perform_model_switch.await_args.args[0]
    assert (ctx.session_key, ctx.current_model, ctx.current_provider) == (key, "gpt-test", "openai-codex")
    assert set(seen_running) == {key}
    assert result["session_id"] == "older-session" != created["session_id"]
    assert runner.session_store.peek_session_id(key) == "older-session"
    assert runner.session_store.get_model_override(key)["model"] == "gpt-test-2"
    assert runner.session_store.get_reasoning_override(key)["effort"] == "high"


@pytest.mark.asyncio
async def test_a_settings_only_edit_of_an_unknown_topic_is_refused(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)

    with pytest.raises(TopicRequestError, match="No topic 9999 in this chat is known"):
        await edit_topic_session(runner, _source(), "9999", TopicSpec(reasoning="low"))
    assert home.db.routing.get_topic_binding(chat_id=CHAT, thread_id="9999") is None
    assert runner.session_store.peek_session_id(runner._session_key_for_source(_source(thread_id="9999"))) is None


@pytest.mark.asyncio
async def test_a_model_commit_queues_when_the_session_becomes_busy(home):
    """Resolving can block for seconds; a turn that starts meanwhile must not get its client
    swapped. The topic commit re-checks under the /model lock and queues the override."""
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡"))
    runner._is_session_running = lambda key: True

    result = await edit_topic_session(runner, _source(), "4242", TopicSpec(model="gpt-test"))
    assert result["model_status"] == "queued"
    key = runner._session_key_for_source(_source(thread_id="4242"))
    assert runner._session_model_override(key)["model"] == "gpt-test"


@pytest.mark.asyncio
async def test_a_paused_hermes_starts_no_brief(home, monkeypatch):
    from agent import estop

    monkeypatch.setattr(estop, "paused_reply", lambda: "Hermes is paused.")
    adapter = FakeTelegram()
    runner = _runner(home, adapter)

    with pytest.raises(TopicRequestError, match="opening brief was not delivered: Hermes is paused"):
        await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡", message="start"))
    assert adapter.sent == [] and adapter.admitted == []


@pytest.mark.asyncio
async def test_a_new_topic_gets_no_model_switch_note_and_an_edit_does(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡", model="gpt-test"))
    key = runner._session_key_for_source(_source(thread_id="4242"))
    assert key not in runner._pending_model_notes

    runner._is_session_running = lambda key: False
    await edit_topic_session(runner, _source(), "4242", TopicSpec(model="gpt-test"))
    assert "model was just switched" in runner._pending_model_notes[key]


def test_relay_address_names_the_gateways_own_profile_when_the_source_has_none():
    from gateway.telegram_topic_sessions import relay_address

    named = SimpleNamespace(_primary_profile_name="work", _active_profile_name=lambda: "default")
    assert relay_address(named, _source(), "sid") == "hermes:work/sid"
    routed = _source()
    routed.profile = "ops"
    assert relay_address(named, routed, "sid") == "hermes:ops/sid"
    standalone = SimpleNamespace(_active_profile_name=lambda: "lab")
    assert relay_address(standalone, _source(), "sid") == "hermes:lab/sid"


@pytest.mark.asyncio
async def test_edit_renames_topic_and_session_and_changes_settings(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    created = await create_topic_session(runner, _source(), TopicSpec(name="Old Name", icon="💡"))

    result = await edit_topic_session(runner, _source(thread_id="297206"), "4242", TopicSpec(
        name="New Name", icon="🧵", model="gpt-test", reasoning="low"))

    assert adapter.renamed[-1] == {"chat_id": CHAT, "thread_id": "4242", "name": "New Name",
                                   "icon_custom_emoji_id": "icon-thread"}
    assert result["title"] == "New Name" and home.db.sessions.get_title(created["session_id"]) == "New Name"
    assert result["icon"] == "🧵"
    key = runner._session_key_for_source(_source(thread_id="4242"))
    assert runner._session_model_override(key)["model"] == "gpt-test"
    assert runner._resolve_session_reasoning_config(session_key=key) == {"enabled": True, "effort": "low"}


@pytest.mark.asyncio
async def test_edit_icon_only_keeps_the_visible_name(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Keep Me", icon="💡"))

    await edit_topic_session(runner, _source(), "4242", TopicSpec(icon="🧵"))

    assert adapter.renamed[-1]["name"] is None


@pytest.mark.asyncio
async def test_a_model_edit_queues_during_a_turn_and_does_not_swap_the_live_agent(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡"))
    key = runner._session_key_for_source(_source(thread_id="4242"))
    runner._is_session_running = lambda session_key: session_key == key
    runner._switch_cached_agent_model = MagicMock(side_effect=AssertionError("running agent was swapped"))

    result = await edit_topic_session(runner, _source(), "4242", TopicSpec(model="gpt-test"))

    assert result["model_status"] == "queued"
    assert result["model_effective_when"] == "next_turn"
    assert result["effective_model"] == "gpt-test"
    assert runner._session_model_override(key)["model"] == "gpt-test"
    assert runner.session_store.get_model_override(key)["model"] == "gpt-test"


@pytest.mark.asyncio
async def test_a_model_edit_applies_when_idle_and_reports_effective_route(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡"))
    runner._is_session_running = lambda key: False

    result = await edit_topic_session(runner, _source(), "4242", TopicSpec(model="gpt-test"))

    assert result["model_status"] == "applied"
    assert result["reasoning_status"] == "unchanged"
    assert result["effective_model"] == "gpt-test"
    assert result["effective_provider"] == "openai-codex"
    assert result["model_effective_when"] == "next_turn"


@pytest.mark.asyncio
@pytest.mark.parametrize("clear_value", ["reset", "default"])
async def test_a_model_edit_clear_resets_pick_and_held_role(home, clear_value):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡"))
    key = runner._session_key_for_source(_source(thread_id="4242"))
    override = {"model": "pinned-model", "provider": "openai-codex"}
    runner.session_store.set_model_override(key, override)
    runner._session_model_overrides[key] = dict(override)
    runner.session_store.set_model_role(key, "fable")
    runner._pending_model_notes[key] = "[Note: model was just switched from a to pinned-model.]"

    result = await edit_topic_session(runner, _source(), "4242", TopicSpec(model=clear_value))

    assert result["model_status"] == "applied"
    assert result["effective_model"] == "gpt-test"
    assert runner._session_model_override(key) is None
    assert runner.session_store.get_model_override(key) is None
    assert runner.session_store.get_model_role(key) is None
    assert key not in runner._pending_model_notes  # the note named the pick just cleared


@pytest.mark.asyncio
async def test_a_role_edit_drops_a_pending_note_for_the_pick_it_replaces(home, monkeypatch):
    import gateway.telegram_topic_sessions as topic_sessions

    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡"))
    key = runner._session_key_for_source(_source(thread_id="4242"))
    runner._is_session_running = lambda session_key: False
    await edit_topic_session(runner, _source(), "4242", TopicSpec(model="gpt-test"))
    assert "model was just switched" in runner._pending_model_notes[key]
    monkeypatch.setattr(topic_sessions, "_resolve_topic_model_ref", lambda *_a, **_k: SimpleNamespace(
        name="fable", model="claude-fable", provider="anthropic"))

    await edit_topic_session(runner, _source(), "4242", TopicSpec(model="fable"))

    assert runner.session_store.get_model_role(key) == "fable"
    assert key not in runner._pending_model_notes


@pytest.mark.asyncio
async def test_a_model_edit_clear_queues_for_a_busy_session(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡"))
    key = runner._session_key_for_source(_source(thread_id="4242"))
    runner.session_store.set_model_override(key, {"model": "pinned-model", "provider": "openai-codex"})
    runner._session_model_overrides[key] = {"model": "pinned-model", "provider": "openai-codex"}
    runner.session_store.set_model_role(key, "fable")
    runner._is_session_running = lambda session_key: session_key == key

    result = await edit_topic_session(runner, _source(), "4242", TopicSpec(model="reset"))

    assert result["model_status"] == "queued"
    assert result["model_effective_when"] == "next_turn"
    assert result["effective_model"] == "gpt-test"
    assert runner.session_store.get_model_override(key) is None
    assert runner.session_store.get_model_role(key) is None


@pytest.mark.asyncio
async def test_a_model_edit_rejects_an_unlisted_unaliased_model_without_mutating_state(home, monkeypatch):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡"))
    key = runner._session_key_for_source(_source(thread_id="4242"))
    prior = {"model": "pinned-model", "provider": "openai-codex"}
    runner.session_store.set_model_override(key, prior)
    runner._session_model_overrides[key] = dict(prior)
    runner._perform_model_switch = AsyncMock(return_value=(SimpleNamespace(
        success=True, new_model="not-listed", target_provider="openai-codex",
        warning_message="Note: `not-listed` was not found in this custom endpoint's model listing",
        resolved_via_alias="", listing_miss=True,
    ), None))

    runner.session_store.set_model_role(key, "fable")
    from persistence.sqlite.conversation.sessions import SQLiteSessionRepository
    update_model = MagicMock(side_effect=AssertionError("session row rewritten"))
    monkeypatch.setattr(SQLiteSessionRepository, "update_model", update_model)

    with pytest.raises(TopicRequestError, match="not in openai-codex's model listing"):
        await edit_topic_session(runner, _source(), "4242", TopicSpec(model="not-listed"))
    assert runner.session_store.get_model_override(key) == prior
    assert runner._session_model_override(key) == prior
    assert runner.session_store.get_model_role(key) == "fable"
    update_model.assert_not_called()
    assert key not in runner._pending_model_notes


@pytest.mark.asyncio
async def test_a_model_edit_on_a_running_self_target_queues(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡"))
    key = runner._session_key_for_source(_source(thread_id="4242"))
    runner._is_session_running = lambda session_key: session_key == key

    result = await edit_topic_session(runner, _source(thread_id="4242"), "", TopicSpec(model="gpt-test"))

    assert result["model_status"] == "queued"
    assert result["model_effective_when"] == "next_turn"


@pytest.mark.asyncio
async def test_reasoning_edit_is_live_on_a_running_agent_and_default_clears(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡", reasoning="high"))
    key = runner._session_key_for_source(_source(thread_id="4242"))
    runner._is_session_running = lambda session_key: session_key == key

    result = await edit_topic_session(runner, _source(), "4242", TopicSpec(reasoning="low"))
    assert result["reasoning_status"] == "applied"
    assert result["reasoning_effective_when"] == "next_request"
    assert runner.session_store.get_reasoning_override(key)["effort"] == "low"

    runner._is_session_running = lambda _session_key: False
    result = await edit_topic_session(runner, _source(), "4242", TopicSpec(reasoning="default"))
    assert result["reasoning_status"] == "applied"
    assert result["effective_effort"] == "medium"
    assert runner.session_store.get_reasoning_override(key) is None


@pytest.mark.asyncio
async def test_edit_reasoning_without_a_change_reports_unchanged(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡", reasoning="low"))

    result = await edit_topic_session(runner, _source(), "4242", TopicSpec(reasoning="low"))

    assert result["reasoning_status"] == "unchanged"
    assert result["reasoning_effective_when"] == "unchanged"


@pytest.mark.asyncio
async def test_edit_refuses_a_model_change_only_when_typed_commit_is_used(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    runner._is_session_running = lambda key: True
    ctx, model, error = await runner.resolve_session_model_selection(
        _source(thread_id="4242"), "gpt-test", session_key="telegram:test")
    assert error is None
    error = await runner.commit_session_model_selection(ctx, model, _source(thread_id="4242"))
    assert "started a turn" in error
    with pytest.raises(TopicRequestError, match="General"):
        await edit_topic_session(runner, _source(), "1", TopicSpec(name="x"))
    assert adapter.renamed == []


def test_reasoning_readback_uses_the_routed_profile_config(monkeypatch, tmp_path):
    """A topic result must report the secondary profile's default, not the launch profile's."""
    import gateway.run as gateway_run
    from gateway.run import GatewayRunner

    secondary = tmp_path / "profiles" / "secondary"
    secondary.mkdir(parents=True)
    loaded_paths = []

    def load_config(path=None):
        loaded_paths.append(path)
        return {"agent": {"reasoning_effort": "high"}}

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner._resolve_session_key_or_none = lambda source, session_key: session_key or "topic-key"
    runner._session_reasoning_override = lambda session_key: None
    runner._resolve_profile_home_for_source = lambda source: secondary
    monkeypatch.setattr(gateway_run, "_load_gateway_config", load_config)

    result = runner._resolve_session_reasoning_config(source=_source(thread_id="4242"), model="gpt-test")

    assert result == {"enabled": True, "effort": "high"}
    assert loaded_paths == [secondary / "config.yaml"]


def test_attended_reasoning_readback_uses_one_fresh_routed_config_read(monkeypatch, tmp_path):
    """A fresh runner must resolve attended reasoning without prior turn resolution or a second read."""
    import gateway.run as gateway_run
    from gateway.run import GatewayRunner

    secondary = tmp_path / "profiles" / "secondary"
    secondary.mkdir(parents=True)
    loaded_paths = []

    def load_config(path=None):
        loaded_paths.append(path)
        return {
            "model": {
                "default": "gpt-test",
                "attended": {"model": "claude-opus-5-5", "reasoning_effort": "high"},
            },
            "agent": {
                "reasoning_effort": "low",
                "reasoning_overrides": {"claude-opus-5-5": "high"},
            },
        }

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner._resolve_session_key_or_none = lambda source, session_key: session_key or "topic-key"
    runner._session_reasoning_override = lambda session_key: None
    runner._session_model_override = lambda session_key: None
    runner._resolve_profile_home_for_source = lambda source: secondary
    def resolve_attended(**kwargs):
        assert kwargs["default_reasoning"] == {"enabled": True, "effort": "low"}
        assert kwargs["attended_reasoning"] == {"enabled": True, "effort": "high"}
        return SimpleNamespace(reasoning_effort="high")

    runner._attended_resolution_for_session = resolve_attended
    monkeypatch.setattr(gateway_run, "_load_gateway_config", load_config)

    result = runner._resolve_session_reasoning_config(source=_source(thread_id="4242"), model="gpt-test")

    assert result == {"enabled": True, "effort": "high"}
    assert loaded_paths == [secondary / "config.yaml"]


def test_tool_survives_schemas_built_before_telegram_connects(monkeypatch):
    """The boot warm-up and the first turns build tool schemas before the Telegram adapter connects,
    and ``get_tool_definitions`` memoizes by toolset selection. The tool must be in those schemas,
    or it stays missing for every Telegram session until the gateway restarts."""
    import gateway.run as gateway_run
    import model_tools
    from tools import telegram_topic_tool  # registers the tool
    from tools.registry import invalidate_check_fn_cache

    def visible():
        invalidate_check_fn_cache()
        model_tools._clear_tool_defs_cache()
        return [t["function"]["name"] for t in model_tools.get_tool_definitions(
            ["telegram_topic"], quiet_mode=True, skip_tool_search_assembly=True)]

    booting = SimpleNamespace(adapters={}, _profile_adapters={})  # no adapter connected yet
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: booting)
    assert visible() == ["telegram_topic"]
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: None)  # CLI, external cron worker
    assert visible() == []


@pytest.mark.asyncio
async def test_a_call_fails_closed_when_the_profile_has_no_telegram_adapter(home):
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    runner._delivery_adapter_for = lambda source: None  # disconnected, or a secondary that failed

    with pytest.raises(TopicRequestError, match="unavailable right now"):
        await create_topic_session(runner, _source(), TopicSpec(name="Room", icon="💡"))
    assert adapter.created == []


@pytest.mark.asyncio
async def test_tool_creates_once_with_an_unsupported_icon(home, monkeypatch):
    from tools import telegram_topic_tool as tool

    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    monkeypatch.setattr(tool, "_live_runner", lambda: runner)
    monkeypatch.setattr(tool, "_calling_source", lambda _runner: _source())

    result = json.loads(await tool.telegram_topic_tool({"action": "create", "name": "Build toolkit", "icon": "🔑"}))
    assert "error" not in result and result["thread_id"] == "4242"
    assert any("'🔑'" in warning for warning in result["warnings"])
    assert len(adapter.created) == 1


def test_tool_reaches_only_telegram_sessions():
    from tools.toolsets import resolve_toolset
    from tools.telegram_topic_tool import TELEGRAM_TOPIC_SCHEMA

    assert "telegram_topic" in resolve_toolset("hermes-telegram")
    assert "telegram_topic" not in resolve_toolset("hermes-cli")
    assert "telegram_topic" not in resolve_toolset("hermes-discord")
    assert TELEGRAM_TOPIC_SCHEMA["parameters"]["additionalProperties"] is False
    assert TELEGRAM_TOPIC_SCHEMA["parameters"]["required"] == ["action"]


def test_saved_telegram_tool_list_gains_the_tool_without_a_config_edit():
    """An explicitly saved Telegram toolset list must still reach the tool."""
    from hermes_cli.tools_config import _get_platform_tools

    saved = {"platform_toolsets": {"telegram": ["terminal", "file", "web", "memory", "skills"]}}
    assert "telegram_topic" in _get_platform_tools(saved, "telegram")
    assert "telegram_topic" not in _get_platform_tools({"platform_toolsets": {"cli": ["terminal"]}}, "cli")


@pytest.mark.asyncio
async def test_tool_returns_json_and_rejects_non_dm_callers(monkeypatch):
    from tools import telegram_topic_tool as tool

    monkeypatch.setattr(tool, "_live_runner", lambda: SimpleNamespace(_get_cached_session_source=lambda key: None))
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "discord")
    error = json.loads(await tool.telegram_topic_tool({"action": "create", "name": "Build toolkit"}))["error"]
    assert "only from a Telegram DM" in error
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", CHAT)
    monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "dm")
    assert "name is required" in json.loads(await tool.telegram_topic_tool({"action": "create"}))["error"]
    edit = json.loads(await tool.telegram_topic_tool({"action": "edit", "message": "hi"}))
    assert "only for action=create" in edit["error"]


@pytest.mark.asyncio
async def test_role_with_explicit_provider_is_rejected(home, monkeypatch):
    import gateway.run as gateway_run

    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda *a: {
        "model": {"default": "main"},
        "model_aliases": {"attended": {"model": "attended-model", "provider": "openrouter"}},
    })
    adapter = FakeTelegram()
    runner = _runner(home, adapter)
    await _seed_caller(runner, home)
    with pytest.raises(TopicRequestError, match="role"):
        await create_topic_session(runner, _source(), TopicSpec(
            name="Held", icon="💡", model="attended", provider="openai-codex"))
    assert adapter.created == []


@pytest.mark.asyncio
async def test_role_resolves_from_routed_profile_config_under_multiplex(home, monkeypatch):
    import gateway.run as gateway_run

    seen = []

    def fake_load(path=None):
        seen.append(path)
        return {"model": {"default": "main"},
                "model_aliases": {"attended": {"model": "profile-model", "provider": "nous"}}}

    monkeypatch.setattr(gateway_run, "_load_gateway_config", fake_load)
    adapter = FakeTelegram()
    adapter.get_forum_topic_icon_options = AsyncMock(return_value=list(ICONS))
    runner = _runner(home, adapter)
    runner.config.multiplex_profiles = True
    runner._resolve_profile_home_for_source = lambda source: home.path / "profiles" / "work"
    await _seed_caller(runner, home)

    created = await create_topic_session(runner, _source(), TopicSpec(name="Held", icon="💡", model="attended"))
    assert created["model"] == "profile-model"
    assert seen and all(p == home.path / "profiles" / "work" / "config.yaml" for p in seen)
    # The role branch's reasoning readback uses the same routed profile as the route.
    assert created["effective_effort"] == "medium"
