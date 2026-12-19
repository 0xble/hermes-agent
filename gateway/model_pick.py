"""Opt-in wall-clock deadlines for gateway model picks."""

from __future__ import annotations

import math
import re
from typing import Any


def positive_finite_number(value: Any) -> float:
    """Invalid or disabled durations/deadlines do not enable the feature."""
    if isinstance(value, bool):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def model_pick_ttl_hours(config: dict) -> float:
    model = config.get("model")
    hours = positive_finite_number(model.get("pick_ttl_hours")) if isinstance(model, dict) else 0.0
    return hours if math.isfinite(hours * 3600) else 0.0


def model_pick_deadline(override: dict | None) -> float:
    return positive_finite_number((override or {}).get("expires_at"))


_KNOWN_MODEL_FAMILIES = {"claude", "gemini", "gpt", "llama", "mistral", "qwen", "deepseek", "glm"}
_CLAUDE_DISPLAY_RE = re.compile(
    r"^claude-(?:(?P<version>\d+(?:-\d+)?)-)?(?P<family>opus|sonnet|haiku)"
    r"(?:-(?P<family_version>\d{1,2}(?:-\d{1,2})?))?(?:-(?P<date>\d{8}))?$",
    re.IGNORECASE,
)


def friendly_model_name(model: str) -> str:
    """Return a short card label for a model id, preserving unknown ids verbatim."""
    raw = str(model or "").strip()
    if not raw:
        return raw
    candidate = raw.rsplit("/", 1)[-1]
    if ":" in candidate:
        prefix, suffix = candidate.split(":", 1)
        if prefix.lower() in _KNOWN_MODEL_FAMILIES or prefix.lower().startswith("custom"):
            candidate = suffix
    lower = candidate.lower()
    if lower.startswith("claude-"):
        match = _CLAUDE_DISPLAY_RE.fullmatch(candidate)
        if match:
            version = match.group("version") or ""
            family = match.group("family").capitalize()
            family_version = match.group("family_version") or ""
            if family_version:
                family_version = family_version.replace("-", ".")
                family = f"{family} {family_version}"
            if version:
                version = version.replace("-", ".")
                return f"{version} {family}"
            return family
    if lower.startswith("gpt-"):
        parts = candidate.split("-")[1:]
        if parts:
            first = f"GPT-{parts.pop(0)}"
            return " ".join([first, *(part.capitalize() for part in parts)])
    if lower.startswith("gemini-"):
        return "Gemini " + " ".join(part.capitalize() for part in candidate.split("-")[1:])
    if lower in {"opus", "sonnet", "haiku"}:
        return candidate.capitalize()
    return raw


def resolve_model_role(role, override, config):
    """A concrete pick wins for its scope. Missing saved aliases refuse the request."""
    if not role or (override or {}).get("model"):
        return None
    from hermes_cli.model_alias_runtime import ModelAliasError, resolve_model_alias
    try:
        route = resolve_model_alias(role, config=config or {}, required=True)
        if not route.model:
            raise ValueError("role has no configured model")
        return route
    except (ValueError, TypeError) as exc:
        raise ModelAliasError(f"Stored model alias {role!r} is unavailable; request refused: {exc}") from exc


def selected_role(runner, session_key, assignment=None):
    """A queued selection applies next turn. Its alias definition stays live."""
    if assignment is not None:
        role = assignment.get("model_role")
    else:
        peek = getattr(runner, "_peek_session_state", None)
        state = peek(session_key) if session_key and callable(peek) else None
        role = getattr(getattr(state, "conversation", None), "model_role", None)
    return role if isinstance(role, str) and role else None
