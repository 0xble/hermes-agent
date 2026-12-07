"""Invisible per-reply anchor that ties a reaction on the user's copy to the Hermes reply.

Telegram gives the bot-side and user-side copies of a reply different message ids, but a bot-authored
rich-message anchor block keeps its name on the user-side copy. The name is the only identity; the core
side (``gateway/reply_anchor.py``) validates and stores it.
"""

from __future__ import annotations

import secrets
from typing import Any

REPLY_ANCHOR_KEY = "reply_anchor"
# The first part's anchor on a partial split failure, so the resumed tail's success can still bind it.
DELIVERED_ANCHOR_KEY = "delivered_reply_anchor"


def new_reply_anchor() -> str:
    return "hx-" + secrets.token_hex(8)


def with_reply_anchor(rich_message: dict[str, Any], name: str) -> dict[str, Any]:
    """Return the rich message with one empty anchor appended; visible text is unchanged."""
    return {**rich_message, "markdown": f'{rich_message["markdown"]}\n\n<a name="{name}"></a>'}


def carry_reply_anchor(result: Any, anchor: dict[str, Any] | None) -> Any:
    """Keep an already-delivered first part's anchor on a later outcome of the same reply.

    A success binds it only when its ``message_id`` is the anchored message; a failure keeps it under
    ``DELIVERED_ANCHOR_KEY`` for the next resume. Anything else gets no anchor, never a guess.
    """
    if result is None or not isinstance(anchor, dict):
        return result
    raw = dict(result.raw_response) if isinstance(result.raw_response, dict) else {}
    if not result.success:
        raw[DELIVERED_ANCHOR_KEY] = anchor
    elif str(result.message_id) == str(anchor.get("message_id")):
        raw[REPLY_ANCHOR_KEY] = anchor  # a resume reports the first delivered id, the anchored part
    else:
        return result
    result.raw_response = raw
    return result
