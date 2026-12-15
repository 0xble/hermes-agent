"""Validation, row metadata and binding rules for a delivered reply anchor (``hx-`` plus 16 hex).

A storage backend reads the candidate rows through its reply-anchor index and passes them to
:func:`bind_reply_anchor`, so every reader applies the same uniqueness and deny rules.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping, Optional, Sequence

_ANCHOR_RE = re.compile(r"hx-[0-9a-f]{16}")
_TELEGRAM_CHAT_RE = re.compile(r"-?[1-9][0-9]*")
_TELEGRAM_MESSAGE_RE = re.compile(r"[1-9][0-9]*")

# Most candidate rows a lookup reads. Each compression hop that carries a receipted row forward adds
# one copy, so a real lineage stays far below this. A lookup that reaches it denies.
MAX_ANCHOR_CANDIDATES = 8


def is_reply_anchor(name: Any) -> bool:
    return isinstance(name, str) and _ANCHOR_RE.fullmatch(name) is not None


def anchor_metadata(anchor: dict[str, Any] | None) -> dict[str, str] | None:
    """Row ``display_metadata`` patch for a delivered anchor, or None when it is malformed."""
    if not isinstance(anchor, dict) or not is_reply_anchor(anchor.get("name")) or not anchor.get("chat_id"):
        return None
    return {"reply_anchor": anchor["name"], "reply_anchor_chat": str(anchor["chat_id"])}


def _receipt(name: str, row: Mapping[str, Any]) -> Optional[tuple[Any, str, str]]:
    """``(message_uid, platform_message_id, chat_id)`` of a well-formed Telegram receipt, else None."""
    try:
        meta = json.loads(row["display_metadata"])
    except (TypeError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("reply_anchor") != name:
        return None
    chat = meta.get("reply_anchor_chat")
    message_id = row["platform_message_id"]
    if not isinstance(chat, str) or _TELEGRAM_CHAT_RE.fullmatch(chat) is None:
        return None
    if not isinstance(message_id, str) or _TELEGRAM_MESSAGE_RE.fullmatch(message_id) is None:
        return None
    if not row["session_exists"] or row["session_source"] != "telegram" or row["session_chat"] not in (None, chat):
        return None
    return row["message_uid"], message_id, chat


def bind_reply_anchor(
    name: str, rows: Sequence[Mapping[str, Any]], chain: Callable[[str], Sequence[str]],
) -> dict[str, Any] | None:
    """The single row an anchor names, or None when that cannot be proven.

    *rows* are the active, visible assistant rows whose metadata names *name* (at most
    ``MAX_ANCHOR_CANDIDATES``), each with its owning session's ``session_exists``, ``session_source``
    and ``session_chat``. *chain(session_id)* is the compression continuation chain from that session
    to its tip, excluding branch, delegate, reset and tool children.

    Context-summary rows never bind. Any malformed, synthetic or foreign candidate denies the lookup.
    Several candidates bind only when they are copies of 1 receipt (same row identity, Telegram
    message and chat), 1 per session, along 1 compression chain. The copy on the newest segment binds,
    because a compression handoff carries the reply forward and that copy is the one the conversation
    now shows. Copies in a reset, branch or other sibling conversation deny.
    """
    if not is_reply_anchor(name) or len(rows) >= MAX_ANCHOR_CANDIDATES:
        return None
    candidates = [row for row in rows if not row["_compressed_summary"]]
    receipts = {_receipt(name, row) for row in candidates}
    receipt = receipts.pop() if len(receipts) == 1 else None
    if receipt is None:
        return None
    uid, message_id, chat = receipt
    if len(candidates) > 1 and not (isinstance(uid, str) and uid.strip()):
        return None
    sessions = [row["session_id"] for row in candidates]
    if len(set(sessions)) != len(sessions):
        return None
    forward = {sid: set(chain(sid)) for sid in sessions} if len(sessions) > 1 else {}
    newest = [row for row in candidates
              if all(row["session_id"] in forward.get(sid, {sid}) for sid in sessions)]
    if len(newest) != 1:
        return None
    row = newest[0]
    return {"anchor": name, "session_id": row["session_id"], "message_row_id": row["id"],
            "chat_id": chat, "platform_message_id": message_id}
