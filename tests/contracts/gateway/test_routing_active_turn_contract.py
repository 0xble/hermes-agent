"""Contract for the single-entry routing reads and the active-turn marker clear zero-cut busy routing uses."""

from __future__ import annotations

import json


def test_load_routing_entry_reads_one_stored_entry(backend, scope_a):
    """CONTRACT: the entry's text as stored in that routing scope; another scope or key reads None."""
    routing = backend.open(scope_a).routing
    routing.upsert_routing_entry("k", json.dumps({"session_id": "s"}), routing_scope="/a")
    assert json.loads(routing.load_routing_entry("k", routing_scope="/a")) == {"session_id": "s"}
    assert routing.load_routing_entry("k", routing_scope="/b") is None
    assert routing.load_routing_entry("missing", routing_scope="/a") is None


def test_clear_routing_active_turn_is_a_compare_and_swap(backend, scope_a):
    """CONTRACT: only the named token's marker clears (token, start stamp, owner pid and slot); a newer token or a
    missing entry is left alone and reads False; the rest of the entry is kept."""
    routing = backend.open(scope_a).routing
    entry = {"session_id": "s", "active_turn_token": "t1", "active_turn_started_at": 1.0,
             "active_turn_owner_pid": 7, "active_turn_owner_slot": "a"}
    routing.upsert_routing_entry("k", json.dumps(entry), routing_scope="/a")
    assert routing.clear_routing_active_turn("k", "t0", routing_scope="/a") is False
    assert json.loads(routing.load_routing_entry("k", routing_scope="/a"))["active_turn_token"] == "t1"
    assert routing.clear_routing_active_turn("k", "t1", routing_scope="/a") is True
    assert json.loads(routing.load_routing_entry("k", routing_scope="/a")) == {
        "session_id": "s", "active_turn_token": None, "active_turn_started_at": None}
    assert routing.clear_routing_active_turn("missing", "t1", routing_scope="/a") is False


def test_unbind_session_peer_fences_all_routing_scopes(backend, scope_a):
    store = backend.open(scope_a)
    routing = store.routing
    routing.record_session_peer("s", source="telegram", session_key="k")
    routing.upsert_routing_entry("k", json.dumps({"session_id": "s"}), routing_scope="/a")
    routing.upsert_routing_entry("k", json.dumps({"session_id": "other"}), routing_scope="/b")
    assert routing.unbind_session_peer("k", "s") is False
    assert store.sessions.get("s").session_key == "k"
    assert routing.load_routing_entry("k", routing_scope="/a") is not None
    routing.upsert_routing_entry("k", json.dumps({"session_id": "s"}), routing_scope="/b")
    assert routing.unbind_session_peer("k", "s") is True
    assert store.sessions.get("s").session_key is None
    for scope in ("/a", "/b"):
        assert routing.load_routing_entry("k", routing_scope=scope) is None
    assert routing.unbind_session_peer("k", "s") is True
