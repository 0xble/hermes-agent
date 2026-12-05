"""Decide whether quota permits an automatic Grok start before a route is committed."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, UTC
from itertools import pairwise
from math import isfinite


@dataclass(frozen=True, slots=True)
class Admission:
    """Facts established by the session owner, never taken from a prompt."""

    fresh: bool
    eligible_background: bool
    has_explicit_pin: bool


@dataclass(frozen=True, slots=True)
class QuotaReading:
    account: str
    reset: datetime
    observed: datetime
    used_pct: float


@dataclass(frozen=True, slots=True)
class GrokDecision:
    reason: str
    actual_pph: float | None = None
    required_pph: float | None = None

    @property
    def allow(self) -> bool:
        return self.reason == 'behind_pace'


def _aware(value: object) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _percent(value: float) -> bool:
    return type(value) in (int, float) and 0 <= value <= 100 and isfinite(value)


def _comparable_pace(
    readings: Sequence[QuotaReading], *, now: datetime, reset: datetime, interval: timedelta,
) -> float | None:
    max_age = min(interval, timedelta(minutes=7, seconds=30)) * 2
    timestamps = [row.observed.astimezone(UTC) for row in readings]
    if not timedelta(0) <= now - timestamps[0] <= max_age or timestamps[-1] > now:
        return None
    if reset - timestamps[0] > timedelta(days=7):
        return None
    if any(row.reset.astimezone(UTC) != reset for row in readings):
        return None
    if any(previous >= following for previous, following in pairwise(timestamps)):
        return None
    if any(previous.used_pct > following.used_pct for previous, following in pairwise(readings)):
        return None
    elapsed = timestamps[-1] - timestamps[0]
    if elapsed < interval:
        return None
    return (readings[-1].used_pct - readings[0].used_pct) / (elapsed.total_seconds() / 3600)


def decide_grok_admission(
    admission: Admission,
    readings: Sequence[QuotaReading],
    *,
    now: datetime,
    interval: timedelta,
    account: str,
    included: bool,
    cooldown: bool,
    short_headroom: float | None,
) -> GrokDecision:
    """Evaluate ordered provider observations; never select or mutate a live route.

    The caller supplies consecutive observations from the current freshness window
    (in chronological order, including the latest observation) and verifies the
    account's included lane and cooldown state. ``short_headroom=None`` is valid
    only for a provider that does not expose a short window; an unreadable window
    is a failed observation, not permission to treat it as absent.
    """
    if (admission.fresh is not True or admission.eligible_background is not True
            or admission.has_explicit_pin is not False):
        return GrokDecision('ineligible_start')
    if included is not True or cooldown is not False or (short_headroom is not None and (
        not _percent(short_headroom) or short_headroom == 0
    )):
        return GrokDecision('lane_unavailable')
    if not account or not _aware(now) or interval <= timedelta(0) or len(readings) < 2:
        return GrokDecision('quota_unknown')
    now = now.astimezone(UTC)
    if any(row.account != account or not _aware(row.reset) or not _aware(row.observed)
           or not _percent(row.used_pct) for row in readings):
        return GrokDecision('quota_unknown')
    latest = readings[-1]
    reset = latest.reset.astimezone(UTC)
    remaining = reset - now
    if not timedelta(0) < remaining <= timedelta(hours=48):
        return GrokDecision('outside_window')
    actual = _comparable_pace(readings, now=now, reset=reset, interval=interval)
    if actual is None:
        return GrokDecision('quota_unknown')
    spare = 97 - latest.used_pct
    if spare <= 0:
        return GrokDecision('weekly_reserve')

    required = spare / (remaining.total_seconds() / 3600)
    return GrokDecision('behind_pace' if actual < required else 'on_pace', actual, required)
