"""Shared syntax of the reply anchor carried by a delivered message."""

from __future__ import annotations

import re
from typing import Any

_ANCHOR_RE = re.compile(r"hx-[0-9a-f]{16}")


def is_reply_anchor(name: Any) -> bool:
    return isinstance(name, str) and _ANCHOR_RE.fullmatch(name) is not None
