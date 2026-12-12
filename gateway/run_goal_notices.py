"""Classify goal status messages for outbound delivery and retries."""

from typing import Optional

from gateway.platforms.base import OUTBOUND_FINAL, OUTBOUND_NOTICE


def _goal_notice_kind(message: str) -> str:
    """Stable warning label for the user-visible goal state a notice represents."""
    text = str(message or "")
    lowered = text.lower()
    if text.startswith("⚠ Goal judge unavailable"):
        return "failed"
    if text.startswith("⏳"):
        return "parked"
    if text.startswith("↻"):
        return "continuing"
    if text.startswith("✓"):
        return "achieved"
    if text.startswith("✗"):
        return "failed"
    if text.startswith("▶"):
        return "resumed"
    if text.startswith("⏸"):
        return "blocked" if "blocked" in lowered else "paused"
    if "blocked" in lowered:
        return "blocked"
    return "status"


def _goal_notice_outbound_class(message: str, notice_kind: Optional[str] = None) -> str:
    """Protect outcomes/control receipts, not routine automatic status chatter.

    Infer the actual outcome before a caller hint: an idle lifetime-ceiling pause
    arrives on the same wait-age path as a routine recheck. Retries use this same
    classification after the first send's context exits.
    """
    kind = _goal_notice_kind(message)
    if kind == "status":
        kind = notice_kind or kind
    return OUTBOUND_FINAL if kind in {"achieved", "blocked", "paused", "failed", "resumed"} else OUTBOUND_NOTICE
