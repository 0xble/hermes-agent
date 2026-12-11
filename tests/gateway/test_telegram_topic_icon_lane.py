"""The Telegram topic rename lane runs on the gateway loop, where ``runner._session_db`` is the
``AsyncSessionDB`` facade. Every DB call in that lane must go through the sync handle inside
``asyncio.to_thread`` (or be awaited on the facade); wrapping a facade attribute in
``to_thread`` yields an un-awaited coroutine and the icon path dies silently.

These tests drive the real ``GatewayRunner`` rename lane against a real ``SessionDB`` behind the
real facade, with only the Telegram transport faked."""

from __future__ import annotations

import asyncio
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from hermes_state import AsyncSessionDB, SessionDB

CHAT, THREAD, USER = "208214988", "77", "208214988"


def _source(thread_id: str = THREAD) -> SessionSource:
    return SessionSource(platform=Platform.TELEGRAM, user_id=USER, chat_id=CHAT, user_name="t",
                         chat_type="dm", thread_id=thread_id)


def _runner(tmp_path, *, extra: dict, session_id: str = "sess-1", bind: bool = True):
    db = SessionDB(tmp_path / "state.db")
    db.create_session(session_id, source="telegram")
    db.enable_telegram_topic_mode(chat_id=CHAT, user_id=USER)
    if bind:
        db.bind_telegram_topic(chat_id=CHAT, thread_id=THREAD, user_id=USER, session_key="k",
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
    runner._session_db = AsyncSessionDB(db)  # the facade, exactly as the gateway holds it
    return runner, adapter, db


@pytest.mark.anyio
async def test_icon_lane_reads_and_writes_through_the_real_async_facade(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)  # "coroutine ... was never awaited"
        await runner._rename_telegram_topic_for_session_title(
            _source(), "sess-1", "Fix auth bug", user_message="debug the login test failure")

    adapter.rename_dm_topic.assert_awaited_once()
    kwargs = adapter.rename_dm_topic.await_args.kwargs
    assert kwargs["name"] == "Fix auth bug"
    assert kwargs["icon_custom_emoji_id"] == "id-bug", "name and icon must ride one Bot API call"
    # State and history landed only after the confirmed rename, and are readable via the sync DB.
    assert db.get_telegram_topic_icon_state(CHAT, THREAD)["owner"] == "auto"
    assert db.list_recent_telegram_topic_icons(CHAT) == ["🔥"]


@pytest.mark.anyio
async def test_failed_rename_records_no_icon_state(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    adapter.rename_dm_topic = AsyncMock(side_effect=RuntimeError("telegram down"))
    await runner._rename_telegram_topic_for_session_title(_source(), "sess-1", "Fix auth bug")
    assert db.get_telegram_topic_icon_state(CHAT, THREAD) is None
    assert db.list_recent_telegram_topic_icons(CHAT) == []


@pytest.mark.anyio
async def test_model_icon_wins_over_heuristic_when_allowed(tmp_path):
    runner, adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True})
    await runner._rename_telegram_topic_for_session_title(
        _source(), "sess-1", "Fix auth bug", user_message="debug", model_icon="📈")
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
async def test_unmatched_topic_keeps_its_icon_instead_of_getting_an_arbitrary_one(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    await runner._rename_telegram_topic_for_session_title(_source(), "sess-1", "Quiet Afternoon", user_message="hello")
    kwargs = adapter.rename_dm_topic.await_args.kwargs
    assert kwargs["name"] == "Quiet Afternoon"
    assert "icon_custom_emoji_id" not in kwargs
    assert db.get_telegram_topic_icon_state(CHAT, THREAD) is None


@pytest.mark.anyio
async def test_recently_used_icon_is_still_chosen_when_it_is_the_match(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    db.record_telegram_topic_icon_history(CHAT, emoji="🔥", custom_emoji_id="id-bug")
    await runner._rename_telegram_topic_for_session_title(
        _source(), "sess-1", "Fix auth bug", user_message="debug the crash")
    assert adapter.rename_dm_topic.await_args.kwargs["icon_custom_emoji_id"] == "id-bug"


async def _settle_icon(runner):
    await asyncio.gather(*list(runner.__dict__.get("_explicit_title_icon_tasks", {}).values()))


async def _queued_behind_name_write(runner, generation: int) -> None:
    """Wait until /title number ``generation`` has reserved its generation. Its claim reads the
    binding without blocking, so the request then queues on the per-topic name lock."""
    from tests.waiting import async_wait_until
    await async_wait_until(lambda: runner._telegram_topic_name_generation(_source()) >= generation, timeout=5)


@pytest.mark.anyio
async def test_explicit_title_renames_first_then_applies_icon_only_edit(tmp_path, monkeypatch):
    """/title renames at once; the icon follows as an icon-only edit."""
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    seen = {}

    def fake_pick(title, options, **kwargs):
        seen["title"] = title
        return "📈"

    monkeypatch.setattr("agent.title_generator.pick_topic_icon", fake_pick)
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Quarterly Revenue") is True
    await _settle_icon(runner)

    first, second = adapter.rename_dm_topic.await_args_list
    assert first.kwargs["name"] == "Quarterly Revenue" and "icon_custom_emoji_id" not in first.kwargs
    assert second.kwargs["name"] is None and second.kwargs["icon_custom_emoji_id"] == "id-chart"
    assert seen["title"] == "Quarterly Revenue"
    assert db.get_telegram_topic_icon_state(CHAT, THREAD)["emoji"] == "📈"


@pytest.mark.anyio
async def test_explicit_title_replaces_a_manually_chosen_icon(tmp_path, monkeypatch):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    db.record_telegram_topic_icon_state(CHAT, THREAD, custom_emoji_id="id-bug", emoji="🔥", owner="manual")
    type(adapter).get_manual_topic_icon = lambda self, chat, thread: "id-bug"
    monkeypatch.setattr("agent.title_generator.pick_topic_icon", lambda *a, **k: "📈")
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Quarterly Revenue") is True
    await _settle_icon(runner)
    assert adapter.rename_dm_topic.await_args.kwargs["icon_custom_emoji_id"] == "id-chart"
    state = db.get_telegram_topic_icon_state(CHAT, THREAD)
    assert (state["emoji"], state["owner"]) == ("📈", "auto")


@pytest.mark.anyio
async def test_automatic_rename_still_keeps_a_manually_chosen_icon(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    db.record_telegram_topic_icon_state(CHAT, THREAD, custom_emoji_id="id-bug", emoji="🔥", owner="manual")
    icon_id, _, _, owner = await runner._select_telegram_topic_icon(
        _source(), adapter, "Quarterly Revenue", model_icon="📈",
        options=await adapter.get_forum_topic_icon_options())
    assert icon_id is None and owner == "auto"


@pytest.mark.anyio
async def test_explicit_title_still_renames_when_icon_lookup_fails(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    adapter.get_forum_topic_icon_options = AsyncMock(side_effect=RuntimeError("telegram down"))
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Quarterly Revenue") is True
    await _settle_icon(runner)
    adapter.rename_dm_topic.assert_awaited_once()
    kwargs = adapter.rename_dm_topic.await_args.kwargs
    assert kwargs["name"] == "Quarterly Revenue" and "icon_custom_emoji_id" not in kwargs
    assert db.get_telegram_topic_icon_state(CHAT, THREAD) is None


@pytest.mark.anyio
async def test_explicit_title_skips_icon_when_topic_is_rebound_during_icon_pick(tmp_path, monkeypatch):
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    db.create_session("replacement", source="telegram")

    def pick_and_rebind(*args, **kwargs):
        db.bind_telegram_topic(chat_id=CHAT, thread_id=THREAD, user_id=USER, session_key="k",
                               session_id="replacement")
        return "📈"

    monkeypatch.setattr("agent.title_generator.pick_topic_icon", pick_and_rebind)
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Old Title") is True
    await _settle_icon(runner)
    adapter.rename_dm_topic.assert_awaited_once()  # the name only; the icon edit was skipped
    assert db.get_telegram_topic_icon_state(CHAT, THREAD) is None


@pytest.mark.anyio
async def test_explicit_title_renames_without_icon_when_pick_overruns_deadline(tmp_path, monkeypatch):
    import threading

    from gateway import run_topics
    runner, adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True})
    release = threading.Event()
    monkeypatch.setattr(run_topics, "_EXPLICIT_TITLE_ICON_TIMEOUT_S", 0.2)
    monkeypatch.setattr("agent.title_generator.pick_topic_icon",
                        lambda *a, **k: (release.wait(5), "📈")[1])  # ignores any per-request timeout
    # A keyword-matching title: an overrun must not fall through to the keyword chooser either.
    try:
        assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Fix Login Bug") is True
        await _settle_icon(runner)
    finally:
        release.set()
    adapter.rename_dm_topic.assert_awaited_once()
    kwargs = adapter.rename_dm_topic.await_args.kwargs
    assert kwargs["name"] == "Fix Login Bug" and "icon_custom_emoji_id" not in kwargs


@pytest.mark.anyio
async def test_explicit_title_returns_at_once_with_a_stalled_icon_model(tmp_path, monkeypatch):
    """The rename and reply never wait on the icon model; the icon lands when it answers."""
    import threading
    import time

    runner, adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True})
    release = threading.Event()
    monkeypatch.setattr("agent.title_generator.pick_topic_icon",
                        lambda *a, **k: (release.wait(10), "📈")[1])
    started = time.monotonic()
    try:
        assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Quarterly Revenue") is True
        elapsed = time.monotonic() - started
        assert elapsed < 1.0, f"/title waited {elapsed:.2f}s on a stalled icon model"
        adapter.rename_dm_topic.assert_awaited_once()
        assert adapter.rename_dm_topic.await_args.kwargs["name"] == "Quarterly Revenue"
        release.set()
        await _settle_icon(runner)
    finally:
        release.set()
    assert adapter.rename_dm_topic.await_args.kwargs["icon_custom_emoji_id"] == "id-chart"


@pytest.mark.anyio
async def test_newer_explicit_title_cancels_the_pending_icon_pick(tmp_path, monkeypatch):
    import threading

    runner, _adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True})
    release = threading.Event()
    monkeypatch.setattr("agent.title_generator.pick_topic_icon", lambda *a, **k: (release.wait(5), "📈")[1])
    try:
        assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "First Name") is True
        first = next(iter(runner.__dict__["_explicit_title_icon_tasks"].values()))
        assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Second Name") is True
        await asyncio.sleep(0)
        assert first.cancelled() or first.done()
    finally:
        release.set()
        await _settle_icon(runner)


@pytest.mark.anyio
async def test_newer_explicit_title_does_not_wait_on_an_in_flight_icon_edit(tmp_path, monkeypatch):
    """A stalled icon-only edit holding the chat lock must not delay a later /title's rename.

    The edit was already sent, so it is left to finish and record what Telegram now shows."""
    runner, adapter, db = _runner(tmp_path, extra={"auto_topic_icons": True})
    db.record_telegram_topic_icon_state(CHAT, THREAD, custom_emoji_id="id-bug", emoji="🔥", owner="manual")
    type(adapter).get_manual_topic_icon = lambda self, chat, thread: "id-bug"
    # Only the first pick yields an icon, so the second task cannot write the state asserted below.
    monkeypatch.setattr("agent.title_generator.pick_topic_icon",
                        lambda title, *a, **k: "📈" if title == "First Name" else None)
    edit_started, release_edit = asyncio.Event(), asyncio.Event()

    async def rename(**kwargs):
        if kwargs.get("name") is None and not edit_started.is_set():
            edit_started.set()
            await release_edit.wait()
        return True

    adapter.rename_dm_topic = AsyncMock(side_effect=rename)
    try:
        assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "First Name") is True
        await asyncio.wait_for(edit_started.wait(), 5)
        first = next(iter(runner.__dict__["_explicit_title_icon_tasks"].values()))
        assert await asyncio.wait_for(
            runner._rename_telegram_topic_explicit(_source(), "sess-1", "Second Name"), 1.0) is True
        names = [c.kwargs["name"] for c in adapter.rename_dm_topic.await_args_list]
        assert names[:3] == ["First Name", None, "Second Name"]
        await asyncio.sleep(0)
        assert not first.done(), "an icon edit already sent must not be cancelled"
        release_edit.set()
        await asyncio.wait_for(first, 5)
        assert not first.cancelled()
        state = db.get_telegram_topic_icon_state(CHAT, THREAD)
        assert state is not None
        assert (state["emoji"], state["owner"]) == ("📈", "auto"), "the sent icon must be recorded as auto-owned"
    finally:
        release_edit.set()
        await _settle_icon(runner)
    icon_edits = [c for c in adapter.rename_dm_topic.await_args_list if c.kwargs["name"] is None]
    assert len(icon_edits) == 1, "only the first request's icon edit reached Telegram"


@pytest.mark.anyio
async def test_automatic_rename_in_flight_does_not_overwrite_a_later_explicit_title(tmp_path, monkeypatch):
    """An automatic rename paused in its icon pick must not write its older name over /title."""
    runner, adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True})
    monkeypatch.setattr("agent.title_generator.pick_topic_icon", lambda *a, **k: "📈")
    picking, release_pick = asyncio.Event(), asyncio.Event()
    real_select = runner._select_telegram_topic_icon

    async def paused_select(*args, **kwargs):
        if kwargs.get("model_icon") == "auto-pause":
            picking.set()
            await release_pick.wait()
            kwargs["model_icon"] = None
        return await real_select(*args, **kwargs)

    runner._select_telegram_topic_icon = paused_select
    auto = asyncio.create_task(runner._rename_telegram_topic_for_session_title(
        _source(), "sess-1", "Automatic Name", model_icon="auto-pause"))
    try:
        await asyncio.wait_for(picking.wait(), 5)
        assert await asyncio.wait_for(
            runner._rename_telegram_topic_explicit(_source(), "sess-1", "User Name"), 1.0) is True
    finally:
        release_pick.set()
        await auto
        await _settle_icon(runner)
    names = [c.kwargs["name"] for c in adapter.rename_dm_topic.await_args_list if c.kwargs["name"] is not None]
    assert names == ["User Name"]


@pytest.mark.anyio
async def test_overlapping_explicit_titles_apply_the_newest_requests_icon(tmp_path, monkeypatch):
    """A's delayed rename response must not cancel B's icon or schedule A's icon over B."""
    runner, adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True})
    picked = []
    monkeypatch.setattr("agent.title_generator.pick_topic_icon",
                        lambda title, *a, **k: (picked.append(title), "📈")[1])
    a_sent, release_a = asyncio.Event(), asyncio.Event()

    async def rename(**kwargs):
        if kwargs.get("name") == "Name A":
            a_sent.set()
            await release_a.wait()
        return True

    adapter.rename_dm_topic = AsyncMock(side_effect=rename)
    first = asyncio.create_task(runner._rename_telegram_topic_explicit(_source(), "sess-1", "Name A"))
    try:
        await asyncio.wait_for(a_sent.wait(), 5)
        second = asyncio.create_task(runner._rename_telegram_topic_explicit(_source(), "sess-1", "Name B"))
        await _queued_behind_name_write(runner, 2)
        release_a.set()
        assert await first is True
        assert await second is True
    finally:
        release_a.set()
        await _settle_icon(runner)
    assert picked == ["Name B"]
    assert adapter.rename_dm_topic.await_args.kwargs["icon_custom_emoji_id"] == "id-chart"


@pytest.mark.anyio
async def test_overlapping_explicit_titles_reach_telegram_in_send_order(tmp_path, monkeypatch):
    """If A's edit is slow in transport, B must not be applied first and then overwritten by A."""
    runner, adapter, _ = _runner(tmp_path, extra={})
    applied = []
    a_sent, release_a = asyncio.Event(), asyncio.Event()

    async def rename(**kwargs):
        if kwargs.get("name") == "Name A":
            a_sent.set()
            await release_a.wait()
        applied.append(kwargs.get("name"))
        return True

    adapter.rename_dm_topic = AsyncMock(side_effect=rename)
    first = asyncio.create_task(runner._rename_telegram_topic_explicit(_source(), "sess-1", "Name A"))
    try:
        await asyncio.wait_for(a_sent.wait(), 5)
        second = asyncio.create_task(runner._rename_telegram_topic_explicit(_source(), "sess-1", "Name B"))
        await _queued_behind_name_write(runner, 2)
        assert applied == [], "B must wait for A's edit to finish rather than race it"
        release_a.set()
        assert await first is True and await second is True
    finally:
        release_a.set()
        await _settle_icon(runner)
    assert applied == ["Name A", "Name B"]


@pytest.mark.anyio
async def test_automatic_rename_in_transport_does_not_overwrite_a_later_explicit_title(tmp_path, monkeypatch):
    """An automatic edit already past its generation check finishes before /title's name goes out."""
    runner, adapter, _ = _runner(tmp_path, extra={})
    applied = []
    auto_sent, release_auto = asyncio.Event(), asyncio.Event()

    async def rename(**kwargs):
        if kwargs.get("name") == "Automatic Name":
            auto_sent.set()
            await release_auto.wait()
        if kwargs.get("name") is not None:
            applied.append(kwargs["name"])
        return True

    adapter.rename_dm_topic = AsyncMock(side_effect=rename)
    auto = asyncio.create_task(runner._rename_telegram_topic_for_session_title(_source(), "sess-1", "Automatic Name"))
    try:
        await asyncio.wait_for(auto_sent.wait(), 5)
        explicit = asyncio.create_task(runner._rename_telegram_topic_explicit(_source(), "sess-1", "User Name"))
        await _queued_behind_name_write(runner, 1)
        release_auto.set()
        await auto
        assert await explicit is True
    finally:
        release_auto.set()
        await _settle_icon(runner)
    assert applied == ["Automatic Name", "User Name"]


@pytest.mark.anyio
async def test_queued_explicit_title_skips_its_name_when_the_topic_is_rebound_meanwhile(tmp_path):
    """B queued behind A's slow name edit must not send its old-session title after a rebind."""
    runner, adapter, db = _runner(tmp_path, extra={})
    db.create_session("replacement", source="telegram")
    applied = []
    a_sent, release_a = asyncio.Event(), asyncio.Event()

    async def rename(**kwargs):
        if kwargs.get("name") == "Name A":
            a_sent.set()
            await release_a.wait()
        if kwargs.get("name") is not None:
            applied.append(kwargs["name"])
        return True

    adapter.rename_dm_topic = AsyncMock(side_effect=rename)
    first = asyncio.create_task(runner._rename_telegram_topic_explicit(_source(), "sess-1", "Name A"))
    try:
        await asyncio.wait_for(a_sent.wait(), 5)
        second = asyncio.create_task(runner._rename_telegram_topic_explicit(_source(), "sess-1", "Name B"))
        await _queued_behind_name_write(runner, 2)
        db.bind_telegram_topic(chat_id=CHAT, thread_id=THREAD, user_id=USER, session_key="k",
                               session_id="replacement")
        release_a.set()
        assert await first is True
        assert await second is False
    finally:
        release_a.set()
        await _settle_icon(runner)
    assert applied == ["Name A"]


@pytest.mark.anyio
async def test_queued_automatic_rename_skips_its_name_when_the_topic_is_rebound_meanwhile(tmp_path):
    """An automatic rename waiting on the name lock rechecks the binding before it sends."""
    runner, adapter, db = _runner(tmp_path, extra={})
    db.create_session("replacement", source="telegram")
    applied = []
    lock = runner._telegram_topic_name_lock(_source())
    await lock.acquire()
    adapter.rename_dm_topic = AsyncMock(side_effect=lambda **kw: (applied.append(kw.get("name")), True)[1])
    auto = asyncio.create_task(runner._rename_telegram_topic_for_session_title(_source(), "sess-1", "Automatic Name"))
    try:
        from tests.waiting import async_wait_until
        await async_wait_until(lambda: bool(getattr(lock, "_waiters", None)), timeout=5)
        db.bind_telegram_topic(chat_id=CHAT, thread_id=THREAD, user_id=USER, session_key="k",
                               session_id="replacement")
    finally:
        lock.release()
        await auto
    assert applied == []


@pytest.mark.anyio
async def test_older_title_cannot_cancel_a_newer_titles_pending_icon(tmp_path, monkeypatch):
    """Scheduling is where the generation is checked, so a stale caller leaves the newer pick alone."""
    import threading

    runner, adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True})
    release = threading.Event()
    monkeypatch.setattr("agent.title_generator.pick_topic_icon", lambda *a, **k: (release.wait(5), "📈")[1])
    try:
        assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "First Name") is True
        assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Second Name") is True
        newest = next(iter(runner.__dict__["_explicit_title_icon_tasks"].values()))
        runner._schedule_explicit_title_icon(_source(), adapter, "sess-1", "First Name", 1)
        await asyncio.sleep(0)
        assert not newest.done(), "a stale /title must not cancel the newer pending icon"
        assert next(iter(runner.__dict__["_explicit_title_icon_tasks"].values())) is newest
    finally:
        release.set()
        await _settle_icon(runner)
    icon_edits = [c for c in adapter.rename_dm_topic.await_args_list if c.kwargs["name"] is None]
    assert len(icon_edits) == 1 and icon_edits[0].kwargs["icon_custom_emoji_id"] == "id-chart"


def test_pending_icon_picks_are_keyed_per_profile(tmp_path):
    runner, _adapter, _ = _runner(tmp_path, extra={})
    other = _source()
    other.profile = "work"
    assert runner._explicit_title_icon_key(_source()) != runner._explicit_title_icon_key(other)


@pytest.mark.anyio
async def test_older_title_paused_in_its_claim_does_not_overwrite_a_newer_title(tmp_path, monkeypatch):
    """Ordering is fixed when /title arrives: A, delayed before its rename, stands down for B."""
    runner, adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True})
    picked = []
    monkeypatch.setattr("agent.title_generator.pick_topic_icon",
                        lambda title, *a, **k: (picked.append(title), "📈")[1])
    claiming, release_claim = asyncio.Event(), asyncio.Event()
    real_claim = runner._claim_telegram_topic_for_title

    async def paused_claim(source, session_id, session_key):
        if not claiming.is_set():
            claiming.set()
            await release_claim.wait()
        return await real_claim(source, session_id, session_key)

    runner._claim_telegram_topic_for_title = paused_claim
    first = asyncio.create_task(runner._rename_telegram_topic_explicit(_source(), "sess-1", "Name A"))
    try:
        await asyncio.wait_for(claiming.wait(), 5)
        assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Name B") is True
        newest = next(iter(runner.__dict__["_explicit_title_icon_tasks"].values()))
        release_claim.set()
        assert await first is True
        assert not newest.cancelled(), "the older /title must not cancel the newer icon pick"
    finally:
        release_claim.set()
        await _settle_icon(runner)
    names = [c.kwargs["name"] for c in adapter.rename_dm_topic.await_args_list if c.kwargs["name"] is not None]
    assert names == ["Name B"]
    assert picked == ["Name B"]


@pytest.mark.anyio
async def test_automatic_title_delivered_after_a_newer_explicit_title_does_not_overwrite_it(tmp_path):
    """The auto-title worker stored its title, then reached the loop only after /title landed."""
    runner, adapter, db = _runner(tmp_path, extra={})
    db.set_auto_title("sess-1", "Automatic Name", source="llm")
    db.set_session_title("sess-1", "User Name")
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "User Name") is True
    await runner._rename_telegram_topic_for_session_title(_source(), "sess-1", "Automatic Name")
    names = [c.kwargs["name"] for c in adapter.rename_dm_topic.await_args_list if c.kwargs["name"] is not None]
    assert names == ["User Name"]


@pytest.mark.anyio
async def test_topic_name_state_is_released_once_nothing_is_in_flight(tmp_path, monkeypatch):
    runner, _adapter, _ = _runner(tmp_path, extra={"auto_topic_icons": True})
    monkeypatch.setattr("agent.title_generator.pick_topic_icon", lambda *a, **k: "📈")
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Quarterly Revenue") is True
    assert runner.__dict__["_telegram_topic_name_states"], "the pending icon task keeps the state alive"
    await _settle_icon(runner)
    await runner._rename_telegram_topic_for_session_title(_source(), "sess-1", "Fix auth bug")
    assert runner.__dict__["_telegram_topic_name_states"] == {}
    assert runner.__dict__.get("_explicit_title_icon_tasks", {}) == {}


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
    binding = db.get_telegram_topic_binding(chat_id=CHAT, thread_id=THREAD)
    assert (binding["session_id"], binding["session_key"]) == ("sess-1", "k")


@pytest.mark.anyio
async def test_explicit_title_without_session_key_still_refuses_an_unbound_topic(tmp_path):
    runner, adapter, db = _unbound_runner(tmp_path)
    assert await runner._rename_telegram_topic_explicit(_source(), "sess-1", "Loop Engineering") is False
    adapter.rename_dm_topic.assert_not_awaited()
    assert db.get_telegram_topic_binding(chat_id=CHAT, thread_id=THREAD) is None


@pytest.mark.anyio
async def test_explicit_title_does_not_take_a_topic_bound_to_another_session(tmp_path):
    runner, adapter, db = _runner(tmp_path, extra={}, session_id="owner")
    assert await runner._rename_telegram_topic_explicit(
        _source(), "intruder", "Hijack", session_key="other") is False
    adapter.rename_dm_topic.assert_not_awaited()
    assert db.get_telegram_topic_binding(chat_id=CHAT, thread_id=THREAD)["session_id"] == "owner"


@pytest.mark.anyio
async def test_explicit_title_does_not_move_a_session_linked_to_another_topic(tmp_path):
    """The session already owns topic 77; /title from unbound topic 78 must not steal it."""
    runner, adapter, db = _runner(tmp_path, extra={})
    assert await runner._rename_telegram_topic_explicit(
        _source("78"), "sess-1", "Elsewhere", session_key="k") is False
    adapter.rename_dm_topic.assert_not_awaited()
    assert db.get_telegram_topic_binding(chat_id=CHAT, thread_id="78") is None
    assert db.get_telegram_topic_binding(chat_id=CHAT, thread_id=THREAD)["session_id"] == "sess-1"


@pytest.mark.anyio
async def test_explicit_title_claim_loses_to_a_binder_that_wins_the_race(tmp_path):
    """Another path binds the topic between /title's unbound check and its claim.

    The claim must not overwrite that owner, and the rename must be skipped."""
    runner, adapter, db = _unbound_runner(tmp_path)
    db.create_session("new-owner", source="telegram")
    real_bind = db.bind_telegram_topic

    def bind_after_competitor(**kwargs):
        real_bind(chat_id=CHAT, thread_id=THREAD, user_id=USER, session_key="k2", session_id="new-owner")
        return real_bind(**kwargs)

    db.bind_telegram_topic = bind_after_competitor
    assert await runner._rename_telegram_topic_explicit(
        _source(), "sess-1", "Loop Engineering", session_key="k") is False
    adapter.rename_dm_topic.assert_not_awaited()
    assert db.get_telegram_topic_binding(chat_id=CHAT, thread_id=THREAD)["session_id"] == "new-owner"
