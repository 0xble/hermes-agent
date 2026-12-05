"""The automation topic-owner registry the Telegram adapter routes recurring deliveries through.

A thin view over the storage interface handle's ``routing`` repository: owner and binding records come back as
the plain dicts the adapter's routing decisions read (``status``, ``thread_id``, ``canonical_owner_key``, and
``_reserved`` on the reservation that won), and every write first makes sure the topic tables exist, as the
registry has always done on first use.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Optional


def _owner_dict(owner: Any) -> Optional[dict[str, Any]]:
    if owner is None:
        return None
    row = dataclasses.asdict(owner)
    row["_reserved"] = bool(row.pop("reserved", False))
    return row


class TopicOwnerRegistry:
    """Owner, binding and session reads and owner writes for one storage interface handle."""

    def __init__(self, persistence: Any) -> None:
        self._persistence = persistence
        self._routing = persistence.routing

    def _prepared(self) -> Any:
        self._routing.prepare_topic_storage()
        return self._routing

    # -- owners --------------------------------------------------------------------------------
    def get_telegram_topic_owner(self, *, chat_id: str, owner_key: str, profile_name: str = "default") -> Optional[dict]:
        return _owner_dict(self._routing.get_topic_owner(
            chat_id=str(chat_id), owner_key=str(owner_key), profile_name=profile_name))

    def get_telegram_topic_owner_for_thread(self, *, chat_id: str, thread_id: str,
                                            profile_name: str = "default") -> Optional[dict]:
        return _owner_dict(self._routing.get_topic_owner_for_thread(
            chat_id=str(chat_id), thread_id=str(thread_id), profile_name=profile_name))

    def resolve_telegram_topic_owner(self, *, chat_id: str, owner_key: str,
                                     profile_name: str = "default") -> Optional[dict]:
        """Follow explicit shared-owner redirects, including successive topic merges, to the active owner that
        holds a thread; None when the chain reaches an inactive or missing owner."""
        seen: set[str] = set()
        while owner_key:
            if owner_key in seen:
                raise RuntimeError("Telegram topic owner redirect cycle")
            seen.add(owner_key)
            owner = self.get_telegram_topic_owner(chat_id=chat_id, owner_key=owner_key, profile_name=profile_name)
            if not owner or owner.get("status") != "active":
                return None
            if owner.get("thread_id"):
                return owner
            owner_key = str(owner.get("canonical_owner_key") or "")
        return None

    def reserve_telegram_topic_owner(self, *, chat_id: str, owner_key: str, topic_name: str,
                                     profile_name: str = "default") -> dict:
        return _owner_dict(self._prepared().reserve_topic_owner(
            chat_id=str(chat_id), owner_key=str(owner_key), topic_name=str(topic_name), profile_name=profile_name))

    def set_telegram_topic_owner_active(self, *, chat_id: str, owner_key: str, thread_id: str, topic_name: str,
                                        profile_name: str = "default") -> dict:
        """Publish the exact remote thread; another active owner of it raises ``TopicOwnerConflict`` (a
        ``RuntimeError`` naming the holder) after this owner is set ``conflict``."""
        return _owner_dict(self._prepared().activate_topic_owner(
            chat_id=str(chat_id), owner_key=str(owner_key), thread_id=str(thread_id), topic_name=str(topic_name),
            profile_name=profile_name)) or {}

    def set_telegram_topic_owner_shared(self, *, chat_id: str, owner_key: str, canonical_owner_key: str,
                                        topic_name: str, profile_name: str = "default") -> dict:
        return _owner_dict(self._prepared().share_topic_owner(
            chat_id=str(chat_id), owner_key=str(owner_key), canonical_owner_key=str(canonical_owner_key),
            topic_name=str(topic_name), profile_name=profile_name)) or {}

    def set_telegram_topic_owner_state(self, *, chat_id: str, owner_key: str, status: str,
                                       canonical_owner_key: Optional[str] = None, profile_name: str = "default") -> dict:
        return _owner_dict(self._prepared().set_topic_owner_state(
            chat_id=str(chat_id), owner_key=str(owner_key), status=status, canonical_owner_key=canonical_owner_key,
            profile_name=profile_name)) or {}

    # -- bindings ------------------------------------------------------------------------------
    def get_telegram_topic_binding(self, *, chat_id: str, thread_id: str, profile_name: str = "default") -> Optional[dict]:
        binding = self._routing.get_topic_binding(chat_id=str(chat_id), thread_id=str(thread_id),
                                                  profile_name=profile_name)
        return None if binding is None else dataclasses.asdict(binding)

    def list_live_telegram_topic_title_candidates(self, *, chat_id: str, topic_name: str,
                                                  profile_name: str = "default") -> list[dict]:
        return [dict(dataclasses.asdict(candidate.binding), title=candidate.title)
                for candidate in self._routing.live_topic_title_candidates(
                    chat_id=str(chat_id), topic_name=str(topic_name), profile_name=profile_name)]

    def list_telegram_topic_title_bindings(self, *, chat_id: str, topic_name: str,
                                           profile_name: str = "default") -> list[dict]:
        return [dict(dataclasses.asdict(binding), title=str(topic_name))
                for binding in self._routing.topic_title_bindings(
                    chat_id=str(chat_id), topic_name=str(topic_name), profile_name=profile_name)]

    def set_telegram_topic_binding_managed_mode(self, *, chat_id: str, thread_id: str, managed_mode: str,
                                                profile_name: str = "default") -> int:
        return self._routing.set_topic_binding_managed_mode(
            chat_id=str(chat_id), thread_id=str(thread_id), managed_mode=managed_mode, profile_name=profile_name)

    # -- sessions ------------------------------------------------------------------------------
    def get_session(self, session_id: str) -> Optional[dict]:
        """The fields the owner checks read from the session a binding names, or None."""
        record = self._persistence.sessions.get(str(session_id))
        if record is None:
            return None
        return {"id": record.session_id, "title": record.title, "profile_name": record.profile_name,
                "ended_at": record.ended_at, "archived": record.archived, "hidden": record.hidden}


def topic_owner_registry(adapter: Any) -> Optional[TopicOwnerRegistry]:
    """The registry over the adapter's session store handle, or None when it has none."""
    persistence = getattr(getattr(adapter, "_session_store", None), "persistence", None)
    return TopicOwnerRegistry(persistence) if persistence is not None else None
