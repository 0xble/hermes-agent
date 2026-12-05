"""Invisible per-reply anchor that ties a reaction on the user's copy to the Hermes reply.

Telegram gives the bot-side and user-side copies of a reply different message ids, but a bot-authored
rich-message anchor block keeps its name on the user-side copy. The name is the only identity; the core
side (``gateway/reply_anchor.py``) validates and stores it.
"""

from __future__ import annotations

import secrets
from typing import Any

REPLY_ANCHOR_KEY = "reply_anchor"


def new_reply_anchor() -> str:
    return "hx-" + secrets.token_hex(8)


def with_reply_anchor(rich_message: dict[str, Any], name: str) -> dict[str, Any]:
    """Return the rich message with one empty anchor appended; visible text is unchanged."""
    return {**rich_message, "markdown": f'{rich_message["markdown"]}\n\n<a name="{name}"></a>'}
