"""Topical helpers extracted from gateway/run_busy.py."""
from __future__ import annotations
from typing import Optional

from gateway.config import Platform
from gateway.session_identity import receiving_bridge_home
from gateway.whatsapp_identity import canonical_whatsapp_identifier


def _strip_slot(text: str, slot: str) -> Optional[str]:
    """Remainder after ``slot`` when ``text`` starts with it as a WHOLE slot, else None.

    The ``:``-delimited slot layout is ``build_session_key``'s: an id that merely starts with another
    must never match, so a whole-slot comparison is what every caller here uses. A text that IS the
    slot yields ``""``."""
    if text == slot:
        return ""
    if text.startswith(slot + ":"):
        return text[len(slot) + 1:]
    return None


def _tail_has_slot(tail: str, slot: str) -> bool:
    """True when ``tail``'s FIRST slot is ``slot`` (``tail`` is ``""`` when the key ends at the
    chat id)."""
    return _strip_slot(tail, slot) is not None


def _same_chat_key_slots(
    key: str, *, prefix: str, chat_id: str, scope_id: Optional[str],
) -> Optional[tuple[str, str]]:
    """``(chat_type, tail)`` when ``key`` names the SAME chat as ``prefix`` + ``chat_id``, else None.

    ``prefix`` is the key's fixed-shape head, ``agent:<profile>:<platform>:``. Everything after it is
    matched as TEXT, because ids may themselves contain ``:`` (Matrix ``!room:example.org``).
    ``scope_id`` is Slack's workspace slot — ``build_session_key`` emits it there alone — and a key
    without it still names the same chat; a key carrying a DIFFERENT known scope is another
    workspace's chat. ``tail`` is ``""`` when the key ends at the chat id.
    """
    if not key.startswith(prefix):
        return None
    chat_type, _, rem = key[len(prefix):].partition(":")
    candidates = (f"{scope_id}:{chat_id}", chat_id) if scope_id else (chat_id,)
    for candidate in candidates:
        tail = _strip_slot(rem, candidate)
        if tail is not None:
            return chat_type, tail
    return None


def same_chat_runs(source, own_key: str, snapshot) -> list[tuple[str, str, str]]:
    """``(key, chat_type, tail)`` for every OTHER running turn in the caller's chat (``tail`` is
    the key text after the chat id, ``""`` when the key ends there).

    The namespace comes from ``own_key`` — the session store's own answer, so a named-profile
    stop matches that profile's runs and never a literal. ``_snapshot_running_agents`` already
    drops the pending sentinel (a session still being set up has no agent). Callers gate on
    authorization; ``own_key`` is excluded. Both tiers share one call.
    """
    chat_id = str(getattr(source, "chat_id", None) or "")
    if not chat_id:
        return []
    if source.chat_type == "dm" and source.platform == Platform.WHATSAPP:
        # Match the same text build_session_key keyed: WhatsApp DM chat ids are canonicalised
        # there, so a raw JID/LID alias would never line up with the stored key.
        chat_id = canonical_whatsapp_identifier(chat_id, receiving_bridge_home(source)) or chat_id
    namespace = ":".join(own_key.split(":", 2)[:2])
    prefix = f"{namespace}:{source.platform.value}:"
    scope_id = str(getattr(source, "scope_id", None) or "") or None
    runs = []
    for key in snapshot():
        if key == own_key:
            continue
        parsed = _same_chat_key_slots(key, prefix=prefix, chat_id=chat_id, scope_id=scope_id)
        if parsed is not None:
            runs.append((key, parsed[0], parsed[1]))
    return runs
