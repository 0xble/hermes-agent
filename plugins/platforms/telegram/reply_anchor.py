"""Invisible per-reply anchor that ties a reaction on the user's copy to the Hermes reply.

Telegram gives the bot-side and user-side copies of a reply different message ids, but a bot-authored
rich-message anchor block keeps its name on the user-side copy. The name is the only identity.
"""

from __future__ import annotations

import re
import secrets
from typing import Any

REPLY_ANCHOR_KEY = "reply_anchor"
_ANCHOR_RE = re.compile(r"hx-[0-9a-f]{16}")


def new_reply_anchor() -> str:
    return "hx-" + secrets.token_hex(8)


def is_reply_anchor(name: Any) -> bool:
    return isinstance(name, str) and _ANCHOR_RE.fullmatch(name) is not None


def with_reply_anchor(rich_message: dict[str, Any], name: str) -> dict[str, Any]:
    """Return the rich message with one empty anchor appended; visible text is unchanged."""
    return {**rich_message, "markdown": f'{rich_message["markdown"]}\n\n<a name="{name}"></a>'}


def anchor_metadata(anchor: dict[str, Any] | None) -> dict[str, str] | None:
    """Row ``display_metadata`` patch for a delivered anchor, or None when it is malformed."""
    if not isinstance(anchor, dict) or not is_reply_anchor(anchor.get("name")) or not anchor.get("chat_id"):
        return None
    return {"reply_anchor": anchor["name"], "reply_anchor_chat": str(anchor["chat_id"])}
