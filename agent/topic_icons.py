"""Validate Telegram forum-topic icons against the bot catalog."""

from __future__ import annotations

from typing import Any, Mapping, Optional

DEFAULT_ICON_GUIDANCE = "Choose the most specific recognizable icon for the subject. Reuse is fine."


def _emoji_value(item: Any) -> str:
    return str(item.get("emoji", "") if isinstance(item, Mapping) else item).strip()


def normalize_emoji(value: Any) -> str:
    """Normalize Telegram's optional variation selector for comparisons."""
    return _emoji_value(value).replace("\ufe0f", "")


def allowed_icon_list(allowed_emojis: Any) -> list[str]:
    """The allowed emoji strings, in catalog order."""
    return [value for value in (_emoji_value(item) for item in allowed_emojis or []) if value]


def resolve_override(title: str, overrides: Mapping[str, Any] | None, allowed: list[Any]) -> Optional[str]:
    """Resolve exact or case-insensitive title-substring overrides against the allow-list."""
    if not isinstance(overrides, Mapping):
        return None
    allowed_map = {normalize_emoji(item): _emoji_value(item) for item in allowed if _emoji_value(item)}
    lowered = str(title or "").casefold()
    matches = []
    for key, value in overrides.items():
        if str(key).strip() and str(key).casefold() in lowered:
            candidate = allowed_map.get(normalize_emoji(value))
            if candidate:
                matches.append((len(str(key)), candidate))
    return max(matches, default=(0, None))[1]


def validate_model_icon(value: Any, allowed: list[Any]) -> Optional[str]:
    """Return the canonical allowed emoji for a model proposal, or None."""
    if not isinstance(value, str):
        return None
    normalized = normalize_emoji(value)
    for item in allowed:
        if normalized and normalized == normalize_emoji(item):
            return _emoji_value(item)
    return None
