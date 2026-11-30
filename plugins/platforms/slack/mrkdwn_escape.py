"""Slack mrkdwn escaping shared by rendered messages and their plain-text fallbacks."""
from __future__ import annotations

import re
from typing import Callable, Optional

#: ``<!everyone>``/``<!channel>``/``<!here>`` broadcast even when a bot posts them.
SPECIAL_MENTION_RE = re.compile(r"<!(?:everyone|channel|here)(?:\|[^>\n]*)?>", re.IGNORECASE)
HTML_ENTITY_RE = re.compile(r"&(amp|lt|gt);")
HTML_ENTITIES = {"amp": "&", "lt": "<", "gt": ">"}
#: Entities kept intact: user, channel, subteam and date mentions, and links.
_KEPT_ENTITY_RE = re.compile(r"(<(?:[@#!]|(?:https?|mailto|tel):)[^>\n]+>)")


def escape_broadcasts(text: str) -> str:
    return SPECIAL_MENTION_RE.sub(lambda m: m.group(0).replace("<", "&lt;", 1), text)


def escape_mrkdwn(text: str, set_aside: Optional[Callable[[str], str]] = None) -> str:
    """Escape ``&``, ``<`` and ``>`` for Slack while keeping its valid entities.

    Broadcast mentions are escaped so text cannot ping a channel. Other entities are set aside
    (through ``set_aside`` when the caller restores its own placeholders later). Existing
    ``&amp;``/``&lt;``/``&gt;`` are decoded in one pass first, so already-escaped text is not
    escaped twice and ``&amp;lt;`` is not decoded twice.
    """
    kept: dict[str, str] = {}

    def keep(match: re.Match) -> str:
        if set_aside is not None:
            return set_aside(match.group(1))
        key = f"\x00SE{len(kept)}\x00"
        kept[key] = match.group(1)
        return key

    text = _KEPT_ENTITY_RE.sub(keep, escape_broadcasts(text))
    text = HTML_ENTITY_RE.sub(lambda m: HTML_ENTITIES[m.group(1)], text)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    for key in reversed(kept):
        text = text.replace(key, kept[key])
    return text
