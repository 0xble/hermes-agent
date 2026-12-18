"""The Telegram topic rename lane runs on the gateway loop. Every store call in that lane must go
through the store handle's ``aio`` view (or the plain verb inside ``asyncio.to_thread``); wrapping an
awaitable in ``to_thread`` yields an un-awaited coroutine and the icon path dies silently.

These tests drive the real ``GatewayRunner`` rename lane against a real store handle, with only the
Telegram transport faked."""

from __future__ import annotations

import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from tests.fixtures.storage_seed import ensure_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle  # noqa: F401  (closes the handles)

CHAT, THREAD, USER = "208214988", "77", "208214988"


def _source(thread_id: str = THREAD) -> SessionSource:
    return SessionSource(platform=Platform.TELEGRAM, user_id=USER, chat_id=CHAT, user_name="t",
                         chat_type="dm", thread_id=thread_id)


def _runner(tmp_path, *, extra: dict, session_id: str = "sess-1", bind: bool = True):
    db = storage_handle(tmp_path)
    ensure_session(db, session_id, source="telegram")
    db.routing.enable_topic_mode(chat_id=CHAT, user_id=USER)
    if bind:
        db.routing.bind_topic(chat_id=CHAT, thread_id=THREAD, user_id=USER, session_key="k",
                              session_id=session_id)
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***", extra=extra)})
    adapter = MagicMock()
    adapter.config = runner.config.platforms[Platform.TELEGRAM]
    adapter._bot = None
    adapter.rename_dm_topic = AsyncMock(return_value=True)
    adapter.get_forum_topic_icon_options = AsyncMock(return_value=[
        {"emoji": "🔥", "custom_emoji_id": "id-bug"},
        {"emoji": "📈", "custom_emoji_id": "id-chart"},
    ])
    adapter._forum_topic_icon_options = None
    type(adapter).get_manual_topic_icon = None  # not a TelegramAdapter; no manual-icon source
    runner.adapters = {Platform.TELEGRAM: adapter}
    # The gateway's store handle, borrowed from its session store; the lane reaches it through ``runner.persistence``.
    runner.session_store = SimpleNamespace(persistence=db)
    return runner, adapter, db


@pytest.mark.anyio
async def test_icon_lane_reads_and_writes_through_the_real_async_facade(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)  # "coroutine ... was never awaited"
        await runner._rename_telegram_topic_for_session_title(
            _source(), "sess-1", "Fix auth bug", model_icon="🔥")

    adapter.rename_dm_topic.assert_awaited_once()
    kwargs = adapter.rename_dm_topic.await_args.kwargs
    assert kwargs["name"] == "Fix auth bug"
    assert kwargs["icon_custom_emoji_id"] == "id-bug", "name and icon must ride one Bot API call"
    # The confirmed edit is now readable through the sync DB.
    assert db.routing.get_topic_icon_state(chat_id=CHAT, thread_id=THREAD).owner == "auto"


@pytest.mark.anyio
async def test_failed_rename_records_no_icon_state(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    adapter.rename_dm_topic = AsyncMock(side_effect=RuntimeError("telegram down"))
    await runner._rename_telegram_topic_for_session_title(_source(), "sess-1", "Fix auth bug", model_icon="🔥")
    assert db.routing.get_topic_icon_state(chat_id=CHAT, thread_id=THREAD) is None


@pytest.mark.anyio
async def test_model_icon_is_used_when_allowed(tmp_path):
    runner, adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True})
    await runner._rename_telegram_topic_for_session_title(
        _source(), "sess-1", "Fix auth bug", model_icon="📈")
    assert adapter.rename_dm_topic.await_args.kwargs["icon_custom_emoji_id"] == "id-chart"


@pytest.mark.anyio
async def test_rename_skips_when_binding_belongs_to_another_session(tmp_path):
    runner, adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True}, session_id="owner")
    await runner._rename_telegram_topic_for_session_title(_source(), "stale-session", "Whatever")
    adapter.rename_dm_topic.assert_not_awaited()


def test_icon_context_is_none_until_the_adapter_has_cached_the_catalog(tmp_path):
    runner, adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True,
                                                  "topic_icon_instructions": "playful"})
    assert runner._telegram_topic_icon_context(_source()) is None
    adapter._forum_topic_icon_options = [{"emoji": "🔥", "custom_emoji_id": "id-bug"}]
    ctx = runner._telegram_topic_icon_context(_source())
    assert ctx["options"] == [{"emoji": "🔥", "custom_emoji_id": "id-bug"}]
    assert ctx["instructions"] == "playful"


@pytest.mark.anyio
@pytest.mark.parametrize("proposal", [None, "🔑", ""])
async def test_missing_or_invalid_proposal_keeps_the_existing_icon(tmp_path, proposal):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    db.routing.record_topic_icon(chat_id=CHAT, thread_id=THREAD, custom_emoji_id="id-chart", emoji="📈", owner="auto")
    await runner._rename_telegram_topic_for_session_title(_source(), "sess-1", "Fix login bug", model_icon=proposal)
    kwargs = adapter.rename_dm_topic.await_args.kwargs
    assert kwargs["name"] == "Fix login bug"
    assert "icon_custom_emoji_id" not in kwargs
    assert db.routing.get_topic_icon_state(chat_id=CHAT, thread_id=THREAD).emoji == "📈"


@pytest.mark.anyio
async def test_unknown_icon_ownership_allows_only_the_name_change(tmp_path, monkeypatch):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    monkeypatch.setattr(type(db.routing), "get_topic_icon_state", MagicMock(side_effect=OSError("unavailable")))
    await runner._rename_telegram_topic_for_session_title(_source(), "sess-1", "Fix login bug", model_icon="🔥")
    kwargs = adapter.rename_dm_topic.await_args.kwargs
    assert kwargs["name"] == "Fix login bug" and "icon_custom_emoji_id" not in kwargs


@pytest.mark.anyio
async def test_recently_used_icon_is_still_chosen_when_it_is_the_match(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    db.routing.record_topic_icon(chat_id=CHAT, thread_id="previous", emoji="🔥", custom_emoji_id="id-bug", owner="auto")
    await runner._rename_telegram_topic_for_session_title(
        _source(), "sess-1", "Fix auth bug", model_icon="🔥")
    assert adapter.rename_dm_topic.await_args.kwargs["icon_custom_emoji_id"] == "id-bug"


@pytest.mark.anyio
async def test_explicit_title_changes_icon_in_the_same_rename(tmp_path, monkeypatch):
    """/title picks an icon for the user's title and sends it with the name in one Bot API call."""
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    seen = {}

    def fake_pick(title, options, **kwargs):
        seen["title"] = title
        return "📈"

    monkeypatch.setattr("agent.title_generator.pick_topic_icon", fake_pick)
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Quarterly Revenue") is True

    adapter.rename_dm_topic.assert_awaited_once()
    kwargs = adapter.rename_dm_topic.await_args.kwargs
    assert (kwargs["name"], kwargs["icon_custom_emoji_id"]) == ("Quarterly Revenue", "id-chart")
    assert seen["title"] == "Quarterly Revenue"
    assert db.routing.get_topic_icon_state(chat_id=CHAT, thread_id=THREAD).emoji == "📈"


@pytest.mark.anyio
async def test_explicit_title_alone_keeps_a_manually_chosen_icon(tmp_path, monkeypatch):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    db.routing.record_topic_icon(chat_id=CHAT, thread_id=THREAD, custom_emoji_id="id-bug", emoji="🔥", owner="manual")
    type(adapter).get_manual_topic_icon = lambda self, chat, thread: "id-bug"
    monkeypatch.setattr("agent.title_generator.pick_topic_icon", lambda *a, **k: "📈")
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Quarterly Revenue") is True
    assert "icon_custom_emoji_id" not in adapter.rename_dm_topic.await_args.kwargs
    state = db.routing.get_topic_icon_state(chat_id=CHAT, thread_id=THREAD)
    assert (state.emoji, state.owner) == ("🔥", "manual")


@pytest.mark.anyio
async def test_automatic_rename_still_keeps_a_manually_chosen_icon(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    db.routing.record_topic_icon(chat_id=CHAT, thread_id=THREAD, custom_emoji_id="id-bug", emoji="🔥", owner="manual")
    icon_id, _, owner = await runner._select_telegram_topic_icon(
        _source(), adapter, "Quarterly Revenue", model_icon="📈",
        options=await adapter.get_forum_topic_icon_options())
    assert icon_id is None and owner == "auto"


@pytest.mark.anyio
async def test_explicit_title_still_renames_when_icon_lookup_fails(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    adapter.get_forum_topic_icon_options = AsyncMock(side_effect=RuntimeError("telegram down"))
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Quarterly Revenue") is True
    kwargs = adapter.rename_dm_topic.await_args.kwargs
    assert kwargs["name"] == "Quarterly Revenue" and "icon_custom_emoji_id" not in kwargs
    assert db.routing.get_topic_icon_state(chat_id=CHAT, thread_id=THREAD) is None


@pytest.mark.anyio
async def test_explicit_title_skips_rename_when_topic_is_rebound_during_icon_pick(tmp_path, monkeypatch):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    ensure_session(db, "replacement", source="telegram")

    def pick_and_rebind(*args, **kwargs):
        db.routing.bind_topic(chat_id=CHAT, thread_id=THREAD, user_id=USER, session_key="k",
                              session_id="replacement")
        return "📈"

    monkeypatch.setattr("agent.title_generator.pick_topic_icon", pick_and_rebind)
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Old Title") is False
    adapter.rename_dm_topic.assert_not_awaited()
    assert db.routing.get_topic_icon_state(chat_id=CHAT, thread_id=THREAD) is None


@pytest.mark.anyio
async def test_explicit_title_renames_without_icon_when_pick_overruns_deadline(tmp_path, monkeypatch):
    import threading

    from gateway import run_topics
    runner, adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True})
    release = threading.Event()
    monkeypatch.setattr(run_topics, "_EXPLICIT_TITLE_ICON_TIMEOUT_S", 0.2)
    monkeypatch.setattr("agent.title_generator.pick_topic_icon",
                        lambda *a, **k: (release.wait(5), "📈")[1])  # ignores any per-request timeout
    try:
        assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Fix Login Bug") is True
    finally:
        release.set()
    kwargs = adapter.rename_dm_topic.await_args.kwargs
    assert kwargs["name"] == "Fix Login Bug" and "icon_custom_emoji_id" not in kwargs


def _unbound_runner(tmp_path):
    """A topic whose first turn has not started yet: the session exists, no topic binding does."""
    return _runner(tmp_path, extra={}, bind=False)


@pytest.mark.anyio
async def test_explicit_title_binds_and_renames_a_topic_its_first_turn_has_not_bound(tmp_path):
    """/title can arrive before the first turn records the binding (a busy gateway queues the turn)."""
    runner, adapter, db = _unbound_runner(tmp_path)
    assert await runner._rename_telegram_topic_explicit(
        _source(), "sess-1", "Loop Engineering", session_key="k") is True
    assert adapter.rename_dm_topic.await_args.kwargs["name"] == "Loop Engineering"
    binding = db.routing.get_topic_binding(chat_id=CHAT, thread_id=THREAD)
    assert (binding.session_id, binding.session_key) == ("sess-1", "k")


@pytest.mark.anyio
async def test_explicit_title_without_session_key_still_refuses_an_unbound_topic(tmp_path):
    runner, adapter, db = _unbound_runner(tmp_path)
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Loop Engineering") is False
    adapter.rename_dm_topic.assert_not_awaited()
    assert db.routing.get_topic_binding(chat_id=CHAT, thread_id=THREAD) is None


@pytest.mark.anyio
async def test_explicit_title_does_not_take_a_topic_bound_to_another_session(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={}, session_id="owner")
    assert await runner._rename_telegram_topic_explicit(
        _source(), "intruder", "Hijack", session_key="other") is False
    adapter.rename_dm_topic.assert_not_awaited()
    assert db.routing.get_topic_binding(chat_id=CHAT, thread_id=THREAD).session_id == "owner"


@pytest.mark.anyio
async def test_explicit_title_does_not_move_a_session_linked_to_another_topic(tmp_path):
    """The session already owns topic 77; /title from unbound topic 78 must not steal it."""
    runner, adapter, db = _runner(tmp_path, extra={})
    assert await runner._rename_telegram_topic_explicit(
        _source("78"), "sess-1", "Elsewhere", session_key="k") is False
    adapter.rename_dm_topic.assert_not_awaited()
    assert db.routing.get_topic_binding(chat_id=CHAT, thread_id="78") is None
    assert db.routing.get_topic_binding(chat_id=CHAT, thread_id=THREAD).session_id == "sess-1"


@pytest.mark.anyio
async def test_explicit_title_claim_loses_to_a_binder_that_wins_the_race(tmp_path):
    """Another path binds the topic between /title's unbound check and its claim.

    The claim must not overwrite that owner, and the rename must be skipped."""
    runner, adapter, db = _unbound_runner(tmp_path)
    ensure_session(db, "new-owner", source="telegram")
    real_bind = db.routing.bind_topic

    def bind_after_competitor(**kwargs):
        real_bind(chat_id=CHAT, thread_id=THREAD, user_id=USER, session_key="k2", session_id="new-owner")
        return real_bind(**kwargs)

    db.routing.bind_topic = bind_after_competitor  # the repository the lane's awaitable view calls too
    assert await runner._rename_telegram_topic_explicit(
        _source(), "sess-1", "Loop Engineering", session_key="k") is False
    adapter.rename_dm_topic.assert_not_awaited()
    assert db.routing.get_topic_binding(chat_id=CHAT, thread_id=THREAD).session_id == "new-owner"
