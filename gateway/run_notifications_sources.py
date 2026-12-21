"""Persisted source recovery for synthetic process events, including legacy handoffs."""

import dataclasses
import logging
import threading
import time
from typing import Optional

from gateway.config import Platform, _BUILTIN_PLATFORM_VALUES
from gateway.session import SessionSource

logger = logging.getLogger("gateway.run")


def _raw_process_event_session_id(evt: dict) -> str:
    """Recognize API routes, not malformed structured or partial messaging routes."""
    session_key = str(evt.get("session_key") or "").strip()
    platform = str(evt.get("platform") or "").strip().lower()
    if session_key.startswith("agent:") or platform not in {"", "api_server"}:
        return ""
    if not platform and any(evt.get(field) for field in ("chat_id", "chat_type", "thread_id")):
        return ""
    return str(evt.get("origin_session_id") or session_key or "").strip()


class GatewayProcessEventSourcesMixin:
    def _build_process_event_source(self, evt: dict):
        """Bound failed recovery work without discarding a process or its completion."""
        if not evt.get("session_id"):
            return self._resolve_process_event_source(evt)
        store = getattr(self, "session_store", None)
        # A new route, store replacement or route write immediately bypasses the cooldown.
        key = (id(store), getattr(getattr(store, "_state", None), "routing_generation", 0), *(str(evt.get(field) or "") for field in (
            "session_id", "session_key", "profile", "platform", "chat_type", "chat_id", "thread_id",
            "scope_id", "user_id", "user_name",
        )))
        lock = self.__dict__.setdefault("_process_source_retry_lock", threading.Lock())
        with lock:
            pending = self.__dict__.setdefault("_process_source_retries", {})
            if pending.get(key, 0) > time.monotonic():
                return None
        source = self._resolve_process_event_source(evt)
        with lock:
            if source is None:
                pending[key] = time.monotonic() + 30.0
                while len(pending) > 512:
                    pending.pop(next(iter(pending)))
            else:
                pending.pop(key, None)
        return source

    def _resolve_process_event_source(self, evt: dict):
        """Resolve the canonical source for a synthetic background-process event.

        Prefer the persisted session-store origin; the active foreground event causes cross-topic bleed.
        """
        from gateway.session import parse_session_key
        session_key = str(evt.get("session_key") or "").strip()
        event_profile = str(evt.get("profile") or "").strip() or None

        def _stamp_profile(source):
            from gateway.session_identity import identity_of
            if identity_of(source) is not None:
                return source  # The restored receiving-bot/runtime identity is authoritative.
            if source is None or not event_profile or getattr(source, "profile", None) == event_profile:
                return source
            try:
                return dataclasses.replace(source, profile=event_profile)
            except (TypeError, ValueError):
                return source

        def _apply_event_thread(source):
            if source is None or "thread_id" not in evt:
                return source
            if not evt.get("thread_id") and evt.get("type") not in {"async_delegation", "delegation_auto_resume"}:
                return source
            event_platform = str(evt.get("platform") or "").strip().lower()
            event_chat_id = str(evt.get("chat_id") or "").strip()
            source_platform = str(getattr(source.platform, "value", source.platform)).lower()
            if event_platform and source_platform != event_platform:
                return source
            if event_chat_id and str(getattr(source, "chat_id", "")) != event_chat_id:
                return source
            thread_id = str(evt.get("thread_id") or "").strip() or None
            if getattr(source, "thread_id", None) == thread_id:
                return source
            try:
                return dataclasses.replace(source, thread_id=thread_id)
            except (TypeError, ValueError):
                return source

        derived = {}
        if session_key:
            try:
                self.session_store._ensure_loaded()
                entry = self.session_store.lookup_by_session_key(session_key)
                if entry is None and not _raw_process_event_session_id(evt):
                    entry = self.session_store.lookup_by_session_id(session_key)
                if entry and getattr(entry, "origin", None) and entry.origin.platform != Platform.API_SERVER:
                    return _apply_event_thread(self._restored_source(entry))
            except Exception as exc:
                logger.debug("Synthetic process-event session-store lookup failed for %s: %s", session_key, exc)
            from gateway.session_detached import detached_live_source
            cached_source = detached_live_source(self, session_key) or self._get_cached_session_source(session_key)
            if cached_source is not None:
                return _apply_event_thread(_stamp_profile(cached_source))
            derived = parse_session_key(session_key) or {}
        profile = event_profile or derived.get("profile")
        platform_name = str(evt.get("platform") or derived.get("platform") or "").strip().lower()
        chat_type = str(evt.get("chat_type") or derived.get("chat_type") or "").strip().lower()
        chat_id = str(evt.get("chat_id") or derived.get("chat_id") or "").strip()
        if platform_name and chat_id and not chat_type:
            chat_type = self._stored_process_chat_type(platform_name, chat_id, profile)
        if not platform_name or not chat_type or not chat_id:
            # Raw API keys have no messaging source, even when the store has an API origin.
            if _raw_process_event_session_id(evt):
                return None
            log = self._unresolvable_process_source_log(evt)
            log(
                "Synthetic event source unresolvable: "
                "session_key=%r platform=%r chat_type=%r chat_id=%r evt_type=%s",
                session_key, platform_name, chat_type, chat_id, evt.get("type", "?"),
            )
            return None
        try:
            platform = Platform(platform_name)
            # Reject dynamic pseudo-members: plugin platforms must be registered.
            if platform.value not in _BUILTIN_PLATFORM_VALUES:
                try:
                    from gateway.platform_registry import platform_registry
                    if not platform_registry.is_registered(platform.value):
                        raise ValueError(platform_name)
                except Exception:
                    raise ValueError(platform_name)
        except Exception:
            logger.warning("Synthetic process event has invalid platform metadata: %r", platform_name)
            return None

        def _opt(field: str) -> Optional[str]:
            return str(evt.get(field) or derived.get(field) or "").strip() or None

        scope_id = _opt("scope_id")
        if scope_id is None and chat_type not in ("dm", "thread"):
            # Reconstructed scoped-chat source without scope_id: a relay connector's tenant guard may
            # decline the reply. Warn, don't fail (native adapters need no scope_id).
            logger.warning(
                "Synthetic event source for %s chat=%s (%s) reconstructed "
                "without scope_id; scoped relay egress may be declined by "
                "the connector's tenant guard (user_id fallback only).", platform_name, chat_id, chat_type,
            )
        return SessionSource(
            platform=platform, chat_id=chat_id, chat_type=chat_type, thread_id=_opt("thread_id"),
            user_id=_opt("user_id"), user_name=_opt("user_name"), scope_id=scope_id, profile=profile,
        )

    def _stored_process_chat_type(self, platform: str, chat_id: str, profile) -> str:
        """Recover only a chat's known type, never a sibling topic's thread or identity."""
        try:
            types = {
                entry.origin.chat_type for entry in self.session_store.list_sessions()
                if entry.origin is not None and entry.origin.platform.value == platform
                and str(entry.origin.chat_id) == chat_id
                and (entry.origin.profile or "default") == (profile or "default")
                and entry.origin.chat_type
            }
        except Exception:
            logger.debug("Synthetic process-event chat-type lookup failed", exc_info=True)
            return ""
        return types.pop() if len(types) == 1 else ""

    def _unresolvable_process_source_log(self, evt: dict):
        """Watcher ticks and newly built completion events share one warning per process."""
        if evt.get("type") in {"async_delegation", "delegation_auto_resume"}:
            return logger.debug
        identity = evt.get("session_id") or (evt.get("profile"), evt.get("session_key"))
        lock = self.__dict__.setdefault("_unresolvable_process_source_lock", threading.Lock())
        with lock:
            seen = self.__dict__.setdefault("_unresolvable_process_sources", {})
            repeated = identity in seen
            seen[identity] = None
            while len(seen) > 512:
                seen.pop(next(iter(seen)))
        return logger.debug if repeated else logger.warning
