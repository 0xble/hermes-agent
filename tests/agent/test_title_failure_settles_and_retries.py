"""Every title model failing must not leave a topic with a bare derived title and no icon forever.

The failed attempt settles the topic once (derived title + keyword icon through the platform's own
rename lane) and schedules a bounded number of later retries that can still land the model title."""

from __future__ import annotations

import threading
import time
import types
from unittest.mock import Mock, patch

import pytest

from agent import title_generator as tg
from agent.title_generator import auto_title_session, wait_for_title_upgrades
from gateway.config import Platform
from gateway.run_turn_runner import TurnRunner
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle

OPENER = "debug the login crash in the auth service"


@pytest.fixture
def db(tmp_path):
    handle = storage_handle(tmp_path)
    yield handle
    wait_for_title_upgrades(timeout=5)


def _source(db, session_id):
    return db.sessions.get_title_source(session_id).value


def _session(db, session_id):
    seed_session(db, session_id, "telegram")
    tg.apply_instant_title(db, session_id, OPENER, persistence=db)


def _drain(timeout=5.0):
    """Retries spawn their successors, so join until no later-retry thread is left alive."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = [t for t in threading.enumerate() if t.name == "auto-title-later"]
        if not pending:
            return
        for thread in pending:
            thread.join(0.2)
    raise AssertionError("title retry threads still running")


def test_failed_title_settles_the_topic_once_and_stays_derived(db, monkeypatch):
    monkeypatch.setattr(tg, "_LATER_RETRY_DELAYS", ())
    _session(db, "failed-once")
    callback = Mock()
    with patch.object(tg, "generate_title", return_value=None):
        auto_title_session(db, "failed-once", OPENER, title_callback=callback, persistence=db)
        auto_title_session(db, "failed-once", OPENER, title_callback=callback, persistence=db)

    assert _source(db, "failed-once") == "derived"
    settled = [c for c in callback.call_args_list if c.kwargs.get("fallback")]
    assert len(settled) == 1
    assert settled[0].args == (db.sessions.get_title("failed-once"), "derived")


def test_failed_title_gets_exactly_the_bounded_later_retries(db, monkeypatch):
    monkeypatch.setattr(tg, "_LATER_RETRY_DELAYS", (0.0, 0.0))
    _session(db, "bounded")
    generate = Mock(return_value=None)
    with patch.object(tg, "generate_title", generate):
        auto_title_session(db, "bounded", OPENER, persistence=db)
        _drain()

    assert generate.call_count == 3  # the opening attempt + 2 later retries, then it stops
    assert _source(db, "bounded") == "derived"


def test_later_retry_lands_the_model_title_after_the_turn_window_closed(db, monkeypatch):
    monkeypatch.setattr(tg, "_LATER_RETRY_DELAYS", (0.0,))
    _session(db, "recovers")
    callback = Mock()
    history = [{"role": "user", "content": f"turn {n} about the auth crash"} for n in range(5)]
    with patch.object(tg, "generate_title", side_effect=[None, "Login Crash Debugging"]):
        auto_title_session(db, "recovers", OPENER, title_callback=callback, conversation_history=history[:1], persistence=db)
        _drain()

    assert db.sessions.get_title("recovers") == "Login Crash Debugging"
    assert _source(db, "recovers") == "llm"
    assert callback.call_args_list[-1].args == ("Login Crash Debugging", "llm")


def test_later_retry_stops_when_the_user_names_the_topic(db, monkeypatch):
    monkeypatch.setattr(tg, "_LATER_RETRY_DELAYS", (0.0,))
    _session(db, "manual")

    def user_renames_during_the_wait(_seconds):
        db.sessions.set_title("manual", "My Manual Title")

    monkeypatch.setattr(tg.time, "sleep", user_renames_during_the_wait)
    generate = Mock(return_value=None)
    with patch.object(tg, "generate_title", generate):
        auto_title_session(db, "manual", OPENER, persistence=db)
        _drain()

    assert db.sessions.get_title("manual") == "My Manual Title"
    assert generate.call_count == 1


def test_abstention_and_skipped_requests_are_not_failures(db, monkeypatch):
    monkeypatch.setattr(tg, "_LATER_RETRY_DELAYS", (0.0,))
    _session(db, "abstain")
    callback = Mock()
    with patch.object(tg, "generate_title", return_value=""):
        auto_title_session(db, "abstain", OPENER, title_callback=callback, conversation_history=[{"role": "user", "content": OPENER}], persistence=db)
    _drain()
    assert not [c for c in callback.call_args_list if c.kwargs.get("fallback")]

    _session(db, "switched")
    with patch.object(tg, "generate_title", return_value=None) as generate:
        auto_title_session(db, "switched", OPENER, title_callback=callback, runtime_validator=lambda: False, persistence=db)
    _drain()
    assert generate.call_count == 1 and not [c for c in callback.call_args_list if c.kwargs.get("fallback")]


def test_two_argument_callbacks_never_see_the_settle_notification(db, monkeypatch):
    monkeypatch.setattr(tg, "_LATER_RETRY_DELAYS", ())
    _session(db, "legacy")
    seen = []
    with patch.object(tg, "generate_title", return_value=None):
        auto_title_session(db, "legacy", OPENER, title_callback=lambda title, source: seen.append((title, source)), persistence=db)
    assert seen == []


def test_telegram_lane_renames_the_topic_when_every_model_failed():
    """The gateway callback forwards a fallback settle (derived title, no model icon) to the rename
    lane, where the keyword chooser picks the icon, and still ignores a plain derived title."""
    renames = []
    runner = types.SimpleNamespace(
        _is_telegram_topic_lane=lambda src: True,
        _is_discord_auto_thread_lane=lambda src: False,
        _is_relay_discord_channel_lane=lambda src: False,
        _recover_discord_auto_thread_source=lambda src, key: src,
        _telegram_topic_icon_context=lambda src: None,
        _schedule_telegram_topic_title_rename=lambda src, sid, title, **kw: renames.append((title, kw)),
    )
    holder = types.SimpleNamespace(_runner=runner, _attach_session_title_callback=TurnRunner._attach_session_title_callback)
    agent = types.SimpleNamespace(session_id="sess-1")
    holder._attach_session_title_callback(
        holder, agent, types.SimpleNamespace(source=types.SimpleNamespace(platform=Platform.TELEGRAM, chat_id="c"),
                                              session_key="k", message=OPENER))

    agent._on_session_title("debug the login crash", "derived")
    assert renames == []
    agent._on_session_title("debug the login crash", "derived", display_title="debug the login crash", fallback=True)
    assert renames == [("debug the login crash", {"user_message": OPENER, "model_icon": None})]
