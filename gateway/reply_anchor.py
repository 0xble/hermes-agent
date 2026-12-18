"""Validation, row metadata and binding rules for a delivered reply anchor (``hx-`` plus 16 hex).

A storage backend reads the candidate rows through its reply-anchor index and passes them to
:func:`bind_reply_anchor`, so every reader applies the same uniqueness and deny rules.
"""

from __future__ import annotations

from typing import Any

from session_rules.reply_anchor import MAX_ANCHOR_CANDIDATES, bind_reply_anchor, is_reply_anchor

__all__ = ["MAX_ANCHOR_CANDIDATES", "anchor_metadata", "bind_reply_anchor", "is_reply_anchor"]


def anchor_metadata(anchor: dict[str, Any] | None) -> dict[str, str] | None:
    """Row ``display_metadata`` patch for a delivered anchor, or None when it is malformed."""
    if not isinstance(anchor, dict) or not is_reply_anchor(anchor.get("name")) or not anchor.get("chat_id"):
        return None
    return {"reply_anchor": anchor["name"], "reply_anchor_chat": str(anchor["chat_id"])}
