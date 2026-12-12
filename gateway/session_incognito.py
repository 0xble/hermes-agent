"""RAM-only gateway history and content-free, fail-safe privacy routing metadata."""
from __future__ import annotations

from copy import deepcopy
import json
import logging
from pathlib import Path

from agent.incognito import is_incognito, register_session
from utils import atomic_json_write


class SessionIncognitoMixin:
    def _incognito_path(self) -> Path:
        return self.sessions_dir / "incognito.json"

    def _read_incognito_records(self) -> dict:
        path = self._incognito_path()
        records = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        if not isinstance(records, dict):
            raise ValueError("Invalid incognito routing metadata, refusing ingress")
        return records

    def _load_incognito_locked(self, records=None) -> None:
        if records is None:
            records = self._read_incognito_records()
        path = self._incognito_path()
        self._incognito_records = records
        stale = set()
        for key, record in records.items():
            entry = self._entries.get(key)
            recorded = record.get("session_id") if isinstance(record, dict) else None
            if entry is None or entry.session_id != recorded:
                # A stale boundary must not silently make this topic public. Refuse only
                # this topic, keep its recorded identity private, and load every other one.
                stale.add(key)
                if isinstance(recorded, str) and recorded:
                    register_session(recorded, True)
                logging.getLogger(__name__).warning(
                    "Incognito boundary does not match the routing index; refusing that topic until "
                    "its record is removed from %s", path.name)
                continue
            entry._incognito_persisted = entry.to_dict()
            entry.incognito = True
            if "active_override" in record:
                entry.model_override = deepcopy(record["active_override"])
                entry.model_override_scope = "session"
                entry.model_role = None
            # Without a configured private route, retain the saved pick's scope
            # and absolute deadline. A restart must not turn a timed pick permanent.
            register_session(entry.session_id, True)
            register_session(key, True)
            from agent.incognito_private_dir import bind_private_session, private_dir_for_session
            private_dir = private_dir_for_session(entry.session_id)
            bind_private_session(key, private_dir)
            # Only restoration from the sidecar proves that a restart dropped private RAM history.
            self._lazy("_incognito_restarted_sessions", set).add(key)
        self._incognito_stale = frozenset(stale)

    def _refuse_stale_incognito(self, session_key: str) -> None:
        if session_key in getattr(self, "_incognito_stale", ()):
            raise ValueError("Incognito boundary does not match the routing index")

    def incognito_enabled(self, session_key: str) -> bool:
        self._ensure_loaded()  # first load reads state.db: do it before the in-memory lock is held
        with self._lock:
            self._ensure_loaded_locked()
            self._refuse_stale_incognito(session_key)
            return session_key in getattr(self, "_incognito_records", {})

    def published_incognito_enabled(self, session_key: str) -> bool | None:
        """Lock-free read for the event loop; None until the routing index has loaded.

        The index is replaced, never mutated, under the store lock, so one attribute read
        observes a complete published state, exactly as a locked read would.
        """
        if not getattr(self, "_loaded", False) or session_key in getattr(self, "_incognito_stale", ()):
            return None
        records = getattr(self, "_incognito_records", None)
        return None if records is None else session_key in records

    def incognito_metadata(self, session_key: str) -> dict:
        with self._lock:
            self._ensure_loaded_locked()
            return deepcopy(getattr(self, "_incognito_records", {}).get(session_key, {}))

    def set_incognito(self, session_key: str, enabled: bool, *, active_override=None):
        """Persist the privacy decision before admitting content. No history is serialized."""
        entry = self.lookup_by_session_key(session_key)
        if entry is None:
            raise ValueError("No session for incognito boundary")
        if bool(entry.incognito) == bool(enabled):
            return entry
        # Resolve the owning handle before taking the store lock. No DB opener or
        # store lookup may run under the writer lock/exclusive privacy gate.
        store = self._persistence_for_key(session_key) if enabled else None
        from gateway.session_incognito_boundary import enter_privacy, require_open_store
        if enabled:
            require_open_store(store)
            self._flush_public_token_counts(store)
            # A public execute_code kernel may already contain public state and use public
            # scratch. Retire both routing identities before this interval can admit a cell.
            from tools.code_kernel import shutdown_kernels_for_owners
            shutdown_kernels_for_owners(session_key, entry.session_id)
        with self._lock:
            if self._entries.get(session_key) is not entry:
                raise ValueError("Session changed before incognito boundary")
            if bool(entry.incognito) == bool(enabled):
                return entry
            if not enabled:
                return self._publish_incognito_locked(entry, enabled, None, active_override)
            return enter_privacy(store, entry.session_id, lambda history: self._publish_incognito_locked(
                entry, enabled, history, active_override))

    def _publish_incognito_locked(self, entry, enabled, history, active_override):
        from gateway.session import SessionEntry, sanitize_model_override
        session_key = entry.session_key
        records = deepcopy(getattr(self, "_incognito_records", {}))
        if enabled:
            record = {
                "session_id": entry.session_id,
                "model_override": sanitize_model_override(entry.model_override),
                "model_override_scope": entry.model_override_scope,
                "model_role": entry.model_role,
            }
            if active_override is not None:
                record["active_override"] = sanitize_model_override(active_override)
            records[session_key] = record
        else:
            records.pop(session_key, None)
        atomic_json_write(self._incognito_path(), records)
        self._incognito_records = records
        # The rewritten record matches this topic's route again.
        self._incognito_stale = getattr(self, "_incognito_stale", frozenset()) - {session_key}
        if enabled:
            entry._incognito_persisted = entry.to_dict()
            self._lazy("_incognito_histories", dict)[entry.session_id] = deepcopy(history)
            entry.incognito = True
            if active_override is not None:
                entry.model_override = sanitize_model_override(active_override)
                entry.model_override_scope = "session"
                entry.model_role = None
            register_session(entry.session_id, True)
            register_session(session_key, True)
            from agent.incognito_private_dir import bind_private_session, private_dir_for_session
            private_dir = private_dir_for_session(entry.session_id)
            bind_private_session(session_key, private_dir)
        else:
            current_session_id = entry.session_id
            saved = SessionEntry.from_dict(entry._incognito_persisted)
            saved._route_version = entry._route_version
            entry.__dict__ = saved.__dict__
            self._lazy("_incognito_histories", dict).pop(entry.session_id, None)
            self._lazy("_incognito_restarted_sessions", set).discard(session_key)
            register_session(entry.session_id, False)
            register_session(current_session_id, False)
            register_session(session_key, False)
            from gateway.incognito import discard_private_topic
            discard_private_topic(session_key)
            from agent.incognito_private_dir import discard_private_dir
            discard_private_dir(entry.session_id)
            discard_private_dir(session_key)
        return entry

    def _flush_public_token_counts(self, store) -> None:
        """Apply usage deltas queued while public before the session becomes private."""
        try:
            from agent.incognito import shared_worker_context
            shared_worker_context().run(store.usage.flush_usage)
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Incognito: public usage flush incomplete")

    def set_incognito_model(self, session_key: str, override):
        """Record only the configured route, never a user-entered private /model selection."""
        from gateway.session import sanitize_model_override
        cleaned = sanitize_model_override(override)
        with self._lock:
            self._ensure_loaded_locked()
            records = deepcopy(self._incognito_records)
            records[session_key]["active_override"] = cleaned
            atomic_json_write(self._incognito_path(), records)
            self._incognito_records = records
            entry = self._entries[session_key]
            entry.model_override = cleaned
            entry.model_override_scope = "session"
            entry.model_role = None

    def _private_history(self, session_id: str):
        """None means public. An empty list is a valid private conversation."""
        if not is_incognito(session_id):
            return None
        histories = self._lazy("_incognito_histories", dict)
        if session_id not in histories:
            histories[session_id] = self._load_saved_transcript(session_id)
        return histories[session_id]

    def mark_incognito_restart_notice_sent(self, session_key: str) -> bool:
        """Atomically consume a pending post-restart notice."""
        pending = self._lazy("_incognito_restarted_sessions", set)
        if session_key not in pending:
            return False
        pending.remove(session_key)
        return True
