"""Contract for the topic verbs the Telegram automation owner registry needs beyond the binding lookups."""

from __future__ import annotations

import pytest

from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId


def _bound(store, sid: str, thread: str, title: str) -> str:
    """Bind a titled session under the profile the store stamps on its rows; returns that profile."""
    store.sessions.create(NewSession(session_id=SessionId(sid), source="telegram"))
    store.sessions.set_title(SessionId(sid), title)
    profile = store.sessions.get(SessionId(sid)).profile_name or "default"
    store.routing.bind_topic(chat_id="c", thread_id=thread, user_id="u", session_key=f"k:{thread}", session_id=sid,
                             profile_name=profile)
    return profile


def test_topic_title_bindings_include_stale_rows_the_live_candidates_drop(backend, scope_a):
    """CONTRACT: every exact-title binding of the (profile, chat), hidden sessions included; the live candidates
    keep only live, visible, unarchived ones; other titles and other profiles never match."""
    store = backend.open(scope_a)
    profile = _bound(store, "watcher", "1", "Watcher")
    _bound(store, "other", "3", "Something else")
    live = store.routing.live_topic_title_candidates(chat_id="c", topic_name="Watcher", profile_name=profile)
    assert [c.binding.session_id for c in live] == ["watcher"]
    store.sessions.set_hidden(SessionId("watcher"), True)
    every = store.routing.topic_title_bindings(chat_id="c", topic_name="Watcher", profile_name=profile)
    assert [(b.session_id, b.thread_id) for b in every] == [("watcher", "1")]
    assert store.routing.live_topic_title_candidates(chat_id="c", topic_name="Watcher", profile_name=profile) == ()
    assert store.routing.topic_title_bindings(chat_id="c", topic_name="Watcher", profile_name="elsewhere") == ()


def test_set_topic_binding_managed_mode_marks_provenance_only(backend, scope_a):
    """CONTRACT: the binding's managed_mode changes and its session stays; an unbound thread changes nothing; an
    unknown mode is refused."""
    store = backend.open(scope_a)
    profile = _bound(store, "s", "1", "Watcher")
    mark = store.routing.set_topic_binding_managed_mode
    assert mark(chat_id="c", thread_id="1", managed_mode="automation", profile_name=profile) == 1
    binding = store.routing.get_topic_binding(chat_id="c", thread_id="1", profile_name=profile)
    assert (binding.managed_mode, binding.session_id) == ("automation", "s")
    assert mark(chat_id="c", thread_id="9", managed_mode="manual", profile_name=profile) == 0
    with pytest.raises(ValueError):
        mark(chat_id="c", thread_id="1", managed_mode="bogus", profile_name=profile)
