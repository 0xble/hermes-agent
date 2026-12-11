"""Runtime-status transitions: events carry profile/version, unchanged writes stay cheap."""

from __future__ import annotations

from agent.monitoring import gateway_health


def _capture(monkeypatch):
    emitted, lookups = [], []
    monkeypatch.setattr(gateway_health.emitter, "emit", emitted.append)
    monkeypatch.setattr(gateway_health, "_safe_profile", lambda: lookups.append("profile") or "work")
    monkeypatch.setattr(gateway_health, "_safe_version", lambda: "9.9.9")
    return emitted, lookups


def test_unchanged_status_write_skips_profile_lookup(monkeypatch):
    emitted, lookups = _capture(monkeypatch)
    state = {"gateway_state": "running", "platforms": {"telegram": {"state": "connected"}}}

    gateway_health.emit_runtime_status_transition(state, {**state, "active_agents": 2})

    assert emitted == []
    assert lookups == []


def test_state_change_emits_with_profile_and_version(monkeypatch):
    emitted, lookups = _capture(monkeypatch)
    previous = {"gateway_state": "running", "platforms": {"telegram": {"state": "connected"}}}
    current = {"gateway_state": "draining", "platforms": {"telegram": {"state": "fatal"}}}

    gateway_health.emit_runtime_status_transition(previous, current)

    names = [ev.name for ev in emitted]
    assert "gateway.lifecycle" in names and "platform.fatal" in names
    assert {(ev.profile, ev.version) for ev in emitted} == {("work", "9.9.9")}
    assert lookups == ["profile"]


def test_secondary_profile_platform_event_names_its_owner(monkeypatch):
    emitted, lookups = _capture(monkeypatch)
    previous = {"gateway_state": "running", "platforms": {}}
    current = {"gateway_state": "running", "platforms": {"ops:whatsapp": {"state": "disabled"}}}

    gateway_health.emit_runtime_status_transition(previous, current)

    assert [(ev.name, ev.profile) for ev in emitted] == [("platform.state_change", "ops")]
    assert lookups == []
