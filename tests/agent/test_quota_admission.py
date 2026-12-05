"""Quota is permission to consider a fresh start, not permission to change a route."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone, UTC
from typing import cast

import pytest

from agent.quota_admission import Admission, QuotaReading, decide_grok_admission

RESET = datetime(2026, 12, 9, 12, 39, tzinfo=UTC)
OPEN = RESET - timedelta(hours=48)
INTERVAL = timedelta(minutes=5)
ADMISSION = Admission(fresh=True, eligible_background=True, has_explicit_pin=False)


def readings(now):
    return (
        QuotaReading('included-grok', RESET, now - INTERVAL, 1.0),
        QuotaReading('included-grok', RESET, now, 1.1),
    )


def decide(now=OPEN, *, admission=ADMISSION, observed=None, included=True, cooldown=False, short_headroom=None):
    return decide_grok_admission(
        admission, readings(now) if observed is None else observed,
        now=now, interval=INTERVAL, account='included-grok', included=included,
        cooldown=cooldown, short_headroom=short_headroom,
    )


def test_admit_only_fresh_unpinned_eligible_sessions_in_the_open_window():
    assert decide().allow
    assert not decide(OPEN - timedelta(microseconds=1)).allow
    assert decide(RESET - timedelta(microseconds=1)).allow
    assert not decide(RESET).allow
    assert not decide(admission=replace(ADMISSION, fresh=False)).allow
    assert not decide(admission=replace(ADMISSION, eligible_background=False)).allow
    assert not decide(admission=replace(ADMISSION, has_explicit_pin=True)).allow
    assert not decide(included=False).allow
    assert not decide(cooldown=True).allow
    assert not decide(short_headroom=0).allow
    assert decide(short_headroom=0.1).allow


def test_pace_keeps_weekly_units_and_respects_the_reserve():
    # At 12h left with 15% remaining, exactly 1 point/hour reaches the 3% reserve.
    now = RESET - timedelta(hours=12)
    earlier, current = readings(now)
    earlier = replace(earlier, observed=now - timedelta(minutes=7, seconds=30), used_pct=84.875)
    current = replace(current, used_pct=85)
    decision = decide(now, observed=(earlier, current))
    assert not decision.allow
    assert decision.actual_pph == decision.required_pph == 1
    assert decide(now, observed=(replace(earlier, used_pct=84.95), current)).allow
    assert not decide(now, observed=(earlier, replace(current, used_pct=97))).allow


def test_absent_or_non_boolean_authority_cannot_open_a_route():
    # Exercise invalid dynamic input without weakening the typed caller contract.
    assert not decide(included=cast(bool, 'unknown')).allow
    assert not decide(cooldown=cast(bool, None)).allow
    assert not decide(admission=replace(ADMISSION, fresh=cast(bool, 'unknown'))).allow
    assert not decide(admission=replace(ADMISSION, eligible_background=cast(bool, 1))).allow
    assert not decide(admission=replace(ADMISSION, has_explicit_pin=cast(bool, None))).allow


@pytest.mark.parametrize('changes', [
    {'account': 'other'}, {'reset': RESET + timedelta(days=7)}, {'reset': datetime(2026, 12, 9)},
    {'reset': datetime.min.replace(tzinfo=UTC)}, {'reset': None}, {'observed': None},
    {'observed': OPEN + timedelta(seconds=1)}, {'observed': OPEN - timedelta(seconds=1)},
    {'used_pct': float('nan')}, {'used_pct': -1}, {'used_pct': 100.1}, {'used_pct': 0.9},
])
def test_bad_observation_does_not_open_capacity(changes):
    prior, current = readings(OPEN)
    assert not decide(observed=(prior, replace(current, **changes))).allow


def test_need_two_current_ordered_observations():
    prior, current = readings(OPEN)
    for observed in ((), (current,), (current, prior),
                     (replace(prior, observed=OPEN - INTERVAL * 2 - timedelta(microseconds=1)), current)):
        assert not decide(observed=observed).allow


def test_extra_observations_do_not_hide_a_full_interval_of_fresh_data():
    prior, current = readings(OPEN)
    extra = replace(current, observed=OPEN - timedelta(minutes=1), used_pct=1.05)
    assert decide(observed=(prior, extra, current)).allow
    assert not decide(observed=(extra, current)).allow
    assert not decide(observed=(prior, current, extra)).allow
    assert not decide(observed=(prior, extra, replace(current, used_pct=1.04))).allow
    assert not decide(observed=(prior, extra, replace(current, reset=RESET + timedelta(days=7)))).allow
