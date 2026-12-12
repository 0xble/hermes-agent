"""Validation and row metadata for a delivered reply anchor (``hx-`` plus 16 hex)."""

from __future__ import annotations

from typing import Any

from session_rules.reply_anchor import is_reply_anchor


def anchor_metadata(anchor: dict[str, Any] | None) -> dict[str, str] | None:
    """Row ``display_metadata`` patch for a delivered anchor, or None when it is malformed."""
    if not isinstance(anchor, dict) or not is_reply_anchor(anchor.get("name")) or not anchor.get("chat_id"):
        return None
    return {"reply_anchor": anchor["name"], "reply_anchor_chat": str(anchor["chat_id"])}
