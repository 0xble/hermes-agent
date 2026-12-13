"""Durable attended holds share the session routing entry, not a model override."""
from __future__ import annotations

from dataclasses import replace


def session_attended_pinned(store, session_key: str) -> bool:
    getter = getattr(store, "get_attended_pinned", None)
    return getter(session_key) is True if callable(getter) else False


def session_attended_pin_until(store, session_key: str) -> float | None:
    getter = getattr(store, "get_attended_pin_until", None)
    value = getter(session_key) if callable(getter) else None
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class SessionAttendedMixin:
    def get_attended_pin_until(self, session_key: str) -> float | None:
        self._ensure_loaded()
        with self._lock:
            entry = self._entries.get(session_key)
            return entry.attended_pin_until if entry and entry.attended_pinned else None

    def get_attended_pinned(self, session_key: str) -> bool:
        self._ensure_loaded()
        with self._lock:
            entry = self._entries.get(session_key)
            return entry.attended_pinned if entry else False

    def set_attended_pinned(self, session_key: str, pinned: bool, *, expected_session_id: str, pin_until: float | None = None) -> bool:
        """Publish only after persistence, fenced against a concurrent conversation reset."""
        from gateway.session_lifecycle import _now

        def prepare(entry):
            if entry.session_id != expected_session_id:
                return "abort", None, None
            stamp = _now()
            candidate = replace(entry, attended_pinned=pinned, attended_pin_until=pin_until if pinned else None, updated_at=stamp)
            if not pinned:
                candidate.last_user_activity_at = stamp
            return "write", candidate.to_dict(), candidate

        def publish(entry, candidate):
            entry.attended_pinned = pinned
            entry.attended_pin_until = candidate.attended_pin_until
            entry.last_user_activity_at = candidate.last_user_activity_at
            entry.updated_at = candidate.updated_at
            return True

        return self._persist_entry_candidate(session_key, prepare, publish)

    def get_attended_route_active(self, session_key: str) -> bool | None:
        self._ensure_loaded()
        with self._lock:
            entry = self._entries.get(session_key)
            return getattr(entry, "attended_route_active", None) if entry else None

    def mark_attended_route_active(self, session_key: str, active: bool) -> bool:
        """Persist which route the session's latest API call committed to (attended or not)."""
        def prepare(entry):
            if entry.attended_route_active is bool(active):
                return "abort", None, None
            return "write", dict(entry.to_dict(), attended_route_active=bool(active)), None

        def publish(entry, _state):
            entry.attended_route_active = bool(active)
            return True

        return self._persist_entry_candidate(session_key, prepare, publish)
