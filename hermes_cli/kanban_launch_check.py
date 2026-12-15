"""Kanban launch check: launch a card only when 1 model on its chain has usage it may spend.

The dispatcher asks :func:`check` before it claims a ready or review card. A card whose chain has
no usable model is parked ``scheduled`` until the earliest reset on that chain, with the reason
on its ``scheduled`` event, instead of launching a worker into a wall. The park reuses the
rate-limit park's path (``kanban_db_schedule``): a deadline wake at the latest, plus
:func:`recheck_parks`, a read every ``recheck_seconds`` that only moves a park's deadline to now
when its pool came back (account added, usage reset, cooldown cleared). It never launches.

Usage sources, per route on the card's chain:

1. The shared cooldown store (``agent/shared_primary_cooldown.py``): any provider's 429 reset and
   the short overload pause. An overload pauses that model only and is not quota.
2. CLIProxyAPI's management ``auth-files`` listing for its Claude and Codex pools: per-credential
   ``unavailable``/``next_retry_after`` and the weekly and 5-hour utilization headers.

Priority levels sit on the existing numeric ``priority`` field (higher runs first); the table
below is the only place that maps a number to a level. Every level, P0 included, launches on a
reserve pool (Claude) only while a credential keeps its floors: the weekly reserve (smaller in the
final window before the weekly reset) and the 5-hour reserve. The floors protect Brian's chats, so
no priority, retry, fallback or night releases them. A reserve-pool credential with no fresh weekly
reading counts as exhausted for cards; chats never pass through this check. P4 runs only on usage
about to expire, or at night when shifts are on.
"""

from __future__ import annotations

import contextlib
import fnmatch
import http.client
import json
import logging
import math
import os
import shlex
import subprocess
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, ContextManager, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

# ── priority levels ─────────────────────────────────────────────────────────────────────────────
# (level, lowest priority number at that level, urgent). Checked top-down. Urgent levels get the
# pool-empty notice; no level may spend the reserve.
LEVELS: tuple[tuple[str, int, bool], ...] = (
    ("P0", 200, True),
    ("P1", 150, True),
    ("P2", 50, False),
    ("P3", 0, False),
    ("P4", -(2 ** 31), False),
)
LEVEL_PRIORITY = {"P0": 200, "P1": 150, "P2": 50, "P3": 0, "P4": -50}
LEVEL_NAMES = {"P0": "Critical", "P1": "Urgent", "P2": "High", "P3": "Normal", "P4": "Low"}
URGENT_LEVELS = frozenset(name for name, _, urgent in LEVELS if urgent)

PARK_REASON = "launch_check"
DEFAULTS: dict[str, Any] = {
    "enabled": False,
    # Weekly reserve held back from every card on reserve_pools: reserve_percent until the final window before
    # the weekly reset, then final_reserve_percent. A credential at exactly the floor still launches.
    "reserve_percent": 35,
    "final_reserve_percent": 10,
    "final_window_hours": 24,
    # The 5-hour share held back for Brian's chats, from every card, day and night.
    "five_hour_reserve_percent": 30,
    # A reserve-pool reading older than this is stale, and a stale or missing reading excludes that
    # credential for cards until fresh traffic (a chat, or a reset) refreshes it.
    "max_reading_age_hours": 6,
    # "About to expire" for P4: the weekly window resets within this many hours.
    "expiring_hours": 12,
    # A pinned model cooling down for longer than this falls back to the card's mapping chain.
    "pin_wait_seconds": 900,
    # Read of proxy state that wakes parks whose pool came back. Launches nothing.
    "recheck_seconds": 300,
    # A park with no known reset re-checks after this long at the latest.
    "unknown_reset_seconds": 3600,
    "cpa_url": "http://127.0.0.1:8317",
    "cpa_key_env": "CLIPROXYAPI_MANAGEMENT_KEY",
    "cpa_key_command": "",
    # Route model glob -> CLIProxyAPI pool provider.
    "pools": {"claude*": "claude", "gpt-*": "codex", "*codex*": "codex"},
    # Pools that hold back the weekly and 5-hour reserves above. Every other pool launches
    # whenever it has usage left: GPT has no card reserve.
    "reserve_pools": ["claude"],
    "shifts": {"enabled": False, "night_start": "00:00", "night_end": "06:00",
               "timezone": "America/Los_Angeles"},
    # Brian is told once per park when a P0 or P1 card has no eligible pool.
    "notify_command": "",
}


def level_for(priority: Any) -> str:
    try:
        value = int(priority or 0)
    except (TypeError, ValueError):
        value = 0
    for name, floor, _ in LEVELS:
        if value >= floor:
            return name
    return "P4"


def settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    kanban = (config or {}).get("kanban")
    raw = kanban.get("launch_check") if isinstance(kanban, Mapping) else None
    out = dict(DEFAULTS)
    if isinstance(raw, Mapping):
        out.update({k: v for k, v in raw.items() if v is not None})
    return out


def enabled(config: Mapping[str, Any] | None) -> bool:
    return settings(config).get("enabled") is True


# ── shifts ──────────────────────────────────────────────────────────────────────────────────────

def _minutes(text: Any) -> Optional[int]:
    try:
        hours, minutes = str(text).split(":", 1)
        return int(hours) * 60 + int(minutes)
    except (TypeError, ValueError):
        return None


def is_night(cfg: Mapping[str, Any], now: float) -> bool:
    shifts = cfg.get("shifts")
    if not isinstance(shifts, Mapping) or shifts.get("enabled") is not True:
        return False
    start, end = _minutes(shifts.get("night_start")), _minutes(shifts.get("night_end"))
    if start is None or end is None or start == end:
        return False
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        local = datetime.fromtimestamp(now, ZoneInfo(str(shifts.get("timezone") or "UTC")))
    except (ZoneInfoNotFoundError, ValueError):
        return False
    at = local.hour * 60 + local.minute
    return start <= at < end if start < end else (at >= start or at < end)


# ── CLIProxyAPI pool state ──────────────────────────────────────────────────────────────────────

@dataclass
class PoolVerdict:
    usable: bool
    reset_at: Optional[float]
    detail: str
    expiring: bool = False


_CPA_CACHE: dict[str, Any] = {"at": 0.0, "files": None, "url": "", "failed_at": 0.0}
_CPA_LOCK = threading.Lock()
_CPA_TTL = 60.0
# A failed read (proxy down, no key) is remembered this long, so a tick over many ready cards
# pays the timeout once instead of once per card.
_CPA_FAIL_TTL = 30.0


def _cpa_key(cfg: Mapping[str, Any]) -> str:
    env = str(cfg.get("cpa_key_env") or "")
    if env and os.environ.get(env):
        return os.environ[env]
    command = str(cfg.get("cpa_key_command") or "").strip()
    if not command:
        return ""
    try:
        argv = [os.path.expanduser(part) for part in shlex.split(command)]
        done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", timeout=10, check=False)
        return done.stdout.strip() if done.returncode == 0 else ""
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def read_cpa_files(cfg: Mapping[str, Any], *, now: Optional[float] = None,
                   fresh: bool = False) -> Optional[list[dict[str, Any]]]:
    """CLIProxyAPI's credential listing, cached for a minute. None when unreadable: reserve pools
    then count as exhausted for cards (floors unchecked); other pools count as unknown."""
    now = time.time() if now is None else now
    url = str(cfg.get("cpa_url") or "").rstrip("/")
    if not url:
        return None
    with _CPA_LOCK:
        if _CPA_CACHE["url"] == url and not fresh:
            if _CPA_CACHE["files"] is not None and now - _CPA_CACHE["at"] < _CPA_TTL:
                return _CPA_CACHE["files"]
            if now - _CPA_CACHE["failed_at"] < _CPA_FAIL_TTL:
                return None
    files = _fetch_cpa_files(cfg, url)
    with _CPA_LOCK:
        if files is None:
            _CPA_CACHE.update(failed_at=now, url=url, files=None)
        else:
            _CPA_CACHE.update(at=now, files=files, url=url, failed_at=0.0)
    return files


def _fetch_cpa_files(cfg: Mapping[str, Any], url: str) -> Optional[list[dict[str, Any]]]:
    key = _cpa_key(cfg)
    if not key:
        return None
    try:
        # Inside the guard: a malformed cpa_url fails here, and that is unreadable state too.
        request = urllib.request.Request(url + "/v0/management/auth-files",
                                         headers={"Authorization": "Bearer " + key})
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read() or b"{}")
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, TimeoutError):
        # A truncated or malformed response (IncompleteRead, BadStatusLine) is unreadable state,
        # which keeps cards off Claude; it must never reach the dispatcher's launch-anyway handler.
        logger.debug("kanban launch check: CLIProxyAPI auth-files unreadable", exc_info=True)
        return None
    files = body.get("files") if isinstance(body, dict) else None
    return files if isinstance(files, list) else None


_MAX_EPOCH = 253402300799.0


def _epoch(value: Any) -> Optional[float]:
    """A finite, in-range epoch, or None. NaN, infinities, absurd magnitudes and unparseable text
    are not timestamps."""
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except OverflowError:
        return None
    except (TypeError, ValueError):
        try:
            out = datetime.fromisoformat(str(value)).timestamp()
        except (ValueError, OverflowError):
            return None
    # Year 9999 at most: a park deadline must fit SQLite's signed 64-bit integer.
    return out if math.isfinite(out) and abs(out) <= _MAX_EPOCH else None


def _float(value: Any) -> Optional[float]:
    """A finite number, or None."""
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _fraction(value: Any, scale: float = 1.0) -> Optional[float]:
    """A used share, or None when missing or negative. A negative reading is malformed, never
    extra capacity. An over-full reading is kept, so a non-reserve pool treats it as exhausted;
    reserve pools reject it as malformed in ``judge_pool``."""
    used = _float(value)
    if used is None:
        return None
    used /= scale
    return used if used >= 0.0 else None


def _windows(signals: Mapping[str, Any], now: float) -> list[tuple[str, float, Optional[float]]]:
    """``(window, used fraction, reset epoch)`` for the weekly and 5-hour windows a credential
    reports. Claude sends ``Anthropic-Ratelimit-Unified-{7d,5h}-*``; Codex sends a primary window
    (``X-Codex-Primary-*``, weekly when its length is a week) and a secondary one."""
    lower = {str(k).lower(): v for k, v in signals.items()}
    out: list[tuple[str, float, Optional[float]]] = []
    for window, prefix in (("week", "anthropic-ratelimit-unified-7d-"),
                           ("5h", "anthropic-ratelimit-unified-5h-")):
        used = _fraction(lower.get(prefix + "utilization"))
        if used is not None:
            out.append((window, used, _epoch(lower.get(prefix + "reset"))))
    for prefix in ("x-codex-primary-", "x-codex-secondary-"):
        used = _fraction(lower.get(prefix + "used-percent"), 100.0)
        minutes = _float(lower.get(prefix + "window-minutes"))
        if used is None or not minutes:
            continue
        reset = _epoch(lower.get(prefix + "reset-at"))
        if reset is None:
            after = _float(lower.get(prefix + "reset-after-seconds"))
            # The derived deadline gets the same bound as a stated one: it may become a park deadline.
            reset = _epoch(now + after) if after else None
        out.append(("week" if minutes >= 24 * 60 else "5h", used, reset))
    return out


def _reserve(cfg: Mapping[str, Any], window: str, reset: Optional[float], now: float) -> float:
    """The share of ``window`` a card must leave unspent."""
    if window == "5h":
        return float(cfg.get("five_hour_reserve_percent") or 0) / 100.0
    final_window = float(cfg.get("final_window_hours") or 0) * 3600
    if reset is not None and reset - now <= final_window:
        return float(cfg.get("final_reserve_percent") or 0) / 100.0
    return float(cfg.get("reserve_percent") or 0) / 100.0


def pool_for_model(cfg: Mapping[str, Any], model: str) -> Optional[str]:
    pools = cfg.get("pools")
    for pattern, pool in (pools.items() if isinstance(pools, Mapping) else ()):
        if fnmatch.fnmatchcase(model.lower(), str(pattern).lower()):
            return str(pool)
    return None


def is_reserve_pool(cfg: Mapping[str, Any], pool: Optional[str]) -> bool:
    reserve_pools = cfg.get("reserve_pools") or ()
    if isinstance(reserve_pools, str):
        reserve_pools = (reserve_pools,)
    return pool is not None and pool in reserve_pools


def _below_floor(used: float, reserve: float) -> bool:
    """Whether ``used`` leaves less than ``reserve`` of the window. Exact decimal arithmetic on the
    readings' shortest repr, so 0.65 used meets a 35% floor and 0.65004 does not."""
    from decimal import Decimal
    return Decimal(1) - Decimal(repr(used)) < Decimal(repr(reserve))


def _reading_fresh(source: Optional[Mapping[str, Any]], cfg: Mapping[str, Any], now: float) -> bool:
    observed = _epoch((source or {}).get("observed_at"))
    hours = _float(cfg.get("max_reading_age_hours"))
    if hours is None and cfg.get("max_reading_age_hours") not in (None, "", 0):
        hours = DEFAULTS["max_reading_age_hours"]  # malformed: keep the shipped bound, never "any age"
    max_age = (hours or 0) * 3600
    # A reading from the future is a clock or data fault, not freshness (5 minutes of skew allowed).
    return observed is not None and observed <= now + 300 and (max_age <= 0 or now - observed <= max_age)


# Pools whose usage windows are account-wide, so any model's newest reading is the account's state.
ACCOUNT_WIDE_POOLS = frozenset({"claude"})


def _has_signals(reading: Any) -> bool:
    return isinstance(reading, Mapping) and isinstance(reading.get("signals"), Mapping) and bool(reading["signals"])


def _newest_reading(cred: Mapping[str, Any], model: str, pool: str) -> Optional[Mapping[str, Any]]:
    """The reading that describes this credential's current state for ``model``.

    Claude's unified windows are account-wide, so the most recently observed snapshot across the
    credential's shared reading and EVERY model's reading decides, even when its signals are
    empty or malformed; the caller then rejects it rather than falling back to an older healthy
    one. A snapshot with no valid timestamp loses to one that has it. Other pools keep
    model-specific precedence: the model's own reading, else the credential's."""
    quotas = cred.get("model_quotas")
    own = quotas.get(model) if isinstance(quotas, Mapping) else None
    shared = cred.get("quota")
    if pool not in ACCOUNT_WIDE_POOLS:
        return own if _has_signals(own) else shared if _has_signals(shared) else None
    every = [shared, *(quotas.values() if isinstance(quotas, Mapping) else ())]
    snapshots = [r for r in every if isinstance(r, Mapping) and r]
    if not snapshots:
        return None
    return max(snapshots, key=lambda r: _epoch(r.get("observed_at")) or float("-inf"))


def judge_pool(files: Sequence[Mapping[str, Any]], pool: str, model: str, level: str,
               cfg: Mapping[str, Any], now: float, *, night: bool = False) -> PoolVerdict:
    """Whether 1 credential of ``pool`` has usage this level may spend on ``model``."""
    reserve_pool = is_reserve_pool(cfg, pool)
    resets: list[float] = []
    seen = 0
    expiring_hours = float(cfg.get("expiring_hours") or 0) * 3600
    for cred in files:
        if not isinstance(cred, Mapping):
            continue  # a malformed row is no credential; its siblings are judged on their own
        if str(cred.get("provider") or "") != pool or cred.get("disabled"):
            continue
        seen += 1
        retry = _epoch(cred.get("next_retry_after"))
        if cred.get("unavailable") or cred.get("quota_blocked"):
            if retry is not None and retry > now:
                resets.append(retry)
                continue
            if retry is None and cred.get("unavailable"):
                continue
        source = _newest_reading(cred, model, pool)
        signals = source.get("signals") if source is not None else None
        windows = _windows(signals if isinstance(signals, Mapping) else {}, now)
        if reserve_pool:
            # Floors cannot be checked without a fresh, valid reading of BOTH the weekly and the
            # 5-hour window, each with a reset still ahead. Anything less excludes only this
            # credential; its siblings are judged on their own readings.
            if not _reading_fresh(source, cfg, now) or any(used > 1.0 for _, used, _ in windows) or not all(
                    any(w == name and reset is not None and reset > now for w, _, reset in windows)
                    for name in ("week", "5h")):
                continue
        usable, expiring, blocked_until = True, False, None
        for window, used, reset in windows:
            reserve = _reserve(cfg, window, reset, now) if reserve_pool else 0.0
            if _below_floor(used, reserve) or used >= 1.0:
                usable = False
                if reset is not None and reset > now:
                    blocked_until = max(blocked_until or 0.0, reset)
            if window == "week" and reset is not None and 0 < reset - now <= expiring_hours and used < 1.0:
                expiring = True
        if level == "P4" and not night and not expiring:
            usable = False
            week = [reset for window, _, reset in windows if window == "week" and reset]
            if week:
                blocked_until = max(blocked_until or 0.0, min(week) - expiring_hours)
        if usable:
            return PoolVerdict(True, None, f"{pool} {cred.get('label') or cred.get('auth_index')} has usage",
                               expiring)
        if blocked_until is not None:
            resets.append(blocked_until)
    if not seen:
        if reserve_pool:
            return PoolVerdict(False, None, f"no {pool} credentials listed; cards keep off the reserve pool")
        return PoolVerdict(True, None, f"no {pool} credentials listed; unknown")
    return PoolVerdict(False, min(resets) if resets else None,
                       f"{pool}: {seen} credentials walled, under the card reserve, or without a fresh reading")


# ── the card's chain ────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ChainRoute:
    provider: str
    base_url: str
    model: str
    pinned: bool = False


def card_chain(task: Any, config: Mapping[str, Any], *, use_pin: bool = True) -> list[ChainRoute]:
    """The routes a claim of ``task`` would try, in order: its pin (``model_override``) or its
    mapping's model, then the mapping's chain or the profile's. Without the pin when
    ``use_pin`` is False (the mapping chain a walled pin falls back to)."""
    from agent.shared_primary_cooldown import canonical_route
    from agent.shared_primary_probe_runtime import _builtin_base_url, _configured_base_url
    from hermes_cli.fallback_config import get_fallback_chain
    from hermes_cli.kanban_mapping import dispatch_mapping
    from hermes_cli.model_alias_runtime import card_launch_route, resolve_default_route

    pin_model = getattr(task, "model_override", None) if use_pin else None
    pin_provider = getattr(task, "provider_override", None) if use_pin else None
    mapped, _ = dispatch_mapping(getattr(task, "mapping", None), pin_model, config)
    head_model, head_provider = pin_model, pin_provider
    if mapped is not None and not head_model:
        head_model, head_provider = mapped.model, mapped.provider
    fields: dict[str, Any] = {}
    if head_model:
        fields, _ = card_launch_route(head_model, head_provider, None, config)
    if not fields.get("provider") or not fields.get("model"):
        default = resolve_default_route(config)
        fields = {"model": fields.get("model") or default.model, "provider": default.provider,
                  "base_url": fields.get("base_url") or default.base_url}
    if mapped is not None and not pin_model and mapped.fallback_providers is not None:
        chain = get_fallback_chain({**config, "fallback_providers": mapped.fallback_providers,
                                    "fallback_model": None})
    else:
        chain = get_fallback_chain(dict(config))
    routes: list[ChainRoute] = []
    seen: set[tuple[str, str, str]] = set()
    for index, entry in enumerate([fields, *chain]):
        provider = str(entry.get("provider") or "").strip().lower()
        model = str(entry.get("model") or "").strip()
        if not provider or not model:
            continue
        base_url = (str(entry.get("base_url") or "").strip() or _configured_base_url(provider, model)
                    or _builtin_base_url(provider))
        key = canonical_route((provider, base_url, model))
        if key in seen:
            continue
        seen.add(key)
        routes.append(ChainRoute(*key, pinned=bool(pin_model) and index == 0))
    return routes


# ── the check ───────────────────────────────────────────────────────────────────────────────────

@dataclass
class Verdict:
    launch: bool
    level: str
    reset_at: Optional[float] = None
    reason: str = ""
    routes: list[dict[str, Any]] = field(default_factory=list)
    release_pin: bool = False
    overload_only: bool = False


def _route_verdict(route: ChainRoute, level: str, cfg: Mapping[str, Any], now: float,
                   files: Optional[list[dict[str, Any]]], night: bool) -> dict[str, Any]:
    from agent.shared_primary_cooldown import read_cooldown
    out: dict[str, Any] = {"provider": route.provider, "model": route.model, "usable": True}
    try:
        record = read_cooldown((route.provider, route.base_url, route.model))
    except OSError:
        record = None
    reset = _epoch((record or {}).get("reset_at"))
    if record and reset is not None and reset > now:
        out.update(usable=False, reset_at=reset, why=str(record.get("reason") or "cooldown"))
        return out
    pool = pool_for_model(cfg, route.model)
    if pool and files is not None:
        verdict = judge_pool(files, pool, route.model, level, cfg, now, night=night)
        if not verdict.usable:
            out.update(usable=False, reset_at=verdict.reset_at, why=verdict.detail)
        return out
    if pool and is_reserve_pool(cfg, pool):
        # Unreadable proxy state: the floors cannot be checked, so cards keep off the reserve pool.
        out.update(usable=False, reset_at=None, why=f"{pool} usage unreadable; floors unchecked")
        return out
    if level == "P4" and not night:
        # No usage reading for this pool: nothing shows its usage is about to expire.
        out.update(usable=False, reset_at=None, why="P4 runs only on expiring usage or at night")
    return out


def check(task: Any, config: Mapping[str, Any], *, priority: Optional[int] = None,
          now: Optional[float] = None) -> Verdict:
    """The launch decision for ``task`` at its (effective) ``priority``. Never raises: an
    unreadable chain launches, as before the check existed."""
    now = time.time() if now is None else now
    cfg = settings(config)
    level = level_for(getattr(task, "priority", 0) if priority is None else priority)
    try:
        routes = card_chain(task, config)
    except Exception as exc:  # health: allow BLE001 -- an unresolvable chain launches as before the check; traceback logged
        logger.warning("kanban launch check: chain unreadable for %s", getattr(task, "id", "?"), exc_info=True)
        return Verdict(True, level, reason=f"chain unreadable: {exc}")
    if not routes:
        return Verdict(True, level, reason="no routes resolved")
    night = is_night(cfg, now)
    needs_cpa = any(pool_for_model(cfg, r.model) for r in routes)
    files = read_cpa_files(cfg, now=now) if needs_cpa else None
    judged = [_route_verdict(r, level, cfg, now, files, night) for r in routes]
    if routes[0].pinned and not judged[0]["usable"]:
        reset = judged[0].get("reset_at")
        wait = float(cfg.get("pin_wait_seconds") or 0)
        if reset is not None and reset - now <= wait:
            return Verdict(False, level, reset, f"pinned {routes[0].model} resets in "
                           f"{int(reset - now)}s; waiting for it", judged)
        # The pin is a preference, not a lock: a long wall falls back to the mapping chain.
        try:
            fallback = card_chain(task, config, use_pin=False)
        except Exception:  # health: allow BLE001 -- same unresolvable-chain boundary as above; logged
            logger.warning("kanban launch check: mapping chain unreadable for %s",
                           getattr(task, "id", "?"), exc_info=True)
            fallback = []
        if not needs_cpa and any(pool_for_model(cfg, r.model) for r in fallback):
            # The pin's chain never asked for proxy state; the mapping chain does. Unread is not unreadable.
            files = read_cpa_files(cfg, now=now)
        fallback_judged = [_route_verdict(r, level, cfg, now, files, night) for r in fallback]
        if any(item["usable"] for item in fallback_judged):
            return Verdict(True, level, reason=f"pinned {routes[0].model} walled; "
                           "falling back to the mapping chain", routes=judged, release_pin=True)
        resets = [item["reset_at"] for item in [judged[0], *fallback_judged] if item.get("reset_at")]
        return Verdict(False, level, min(resets) if resets else None,
                       f"pinned {routes[0].model} walled and the mapping chain has no usable model",
                       judged)
    if any(item["usable"] for item in judged):
        first = next(item for item in judged if item["usable"])
        return Verdict(True, level, reason=f"{first['model']} has usage", routes=judged)
    resets = [item["reset_at"] for item in judged if item.get("reset_at")]
    reset_at = min(resets) if resets else None
    overload_only = all(item.get("why") == "overloaded" for item in judged)
    reason = "; ".join(f"{item['model']}: {item.get('why')}" for item in judged)
    return Verdict(False, level, reset_at, reason, judged, overload_only=overload_only)


# ── park, wake, and the urgent notice ───────────────────────────────────────────────────────────

def effective_priority(conn: sqlite3.Connection, task_id: str, own: int) -> int:
    """The card's priority, raised to that of any unfinished card waiting on it (transitively)."""
    row = conn.execute(
        """
        WITH RECURSIVE waiting(id) AS (
            SELECT child_id FROM task_links WHERE parent_id = ?
            UNION
            SELECT l.child_id FROM task_links l JOIN waiting w ON l.parent_id = w.id
        )
        SELECT MAX(t.priority) FROM tasks t JOIN waiting w ON t.id = w.id
         WHERE t.status IN ('todo', 'ready', 'scheduled', 'blocked', 'triage')
        """, (task_id,),
    ).fetchone()
    inherited = row[0] if row and row[0] is not None else None
    return max(int(own or 0), int(inherited)) if inherited is not None else int(own or 0)


def park(conn: sqlite3.Connection, task_id: str, lane: str, verdict: Verdict, cfg: Mapping[str, Any],
         *, now: Optional[float] = None) -> Optional[int]:
    """Park a ``lane`` card ``scheduled`` until its chain's earliest reset; the deadline, else
    ``None`` when another tick took the card first."""
    from hermes_cli import kanban_db as _kb
    now = time.time() if now is None else now
    if verdict.reset_at is not None and verdict.reset_at > now:
        deadline = int(verdict.reset_at) + 1
    else:
        deadline = int(now + float(cfg.get("unknown_reset_seconds") or 3600))
    with _kb.write_txn(conn):
        cur = conn.execute(
            "UPDATE tasks SET status = 'scheduled', scheduled_until = ? WHERE id = ? "
            "AND status = ? AND current_run_id IS NULL AND claim_lock IS NULL",
            (deadline, task_id, lane),
        )
        if cur.rowcount != 1:
            return None
        _kb._append_event(conn, task_id, "scheduled", {
            "reason": PARK_REASON, "scheduled_until": deadline, "retry_status": lane,
            "level": verdict.level, "detail": verdict.reason[:500],
            **({"kind": "overloaded"} if verdict.overload_only else {}),
        })
    return deadline


def parked_cards(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Scheduled cards whose newest park is a launch-check or rate-limit park. A rate-limit park
    on backoff (no known reset) is left to its deadline: with no record, the check would see
    nothing wrong and end the backoff the park exists to enforce."""
    rows = conn.execute(
        """
        SELECT t.id, t.priority, t.scheduled_until, e.payload FROM tasks t
          JOIN task_events e ON e.id = (SELECT MAX(id) FROM task_events
                                        WHERE task_id = t.id AND kind = 'scheduled')
         WHERE t.status = 'scheduled'
        """
    ).fetchall()
    out = []
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}") or {}
        except ValueError:
            continue
        reason = payload.get("reason")
        if reason == PARK_REASON or (reason == "rate_limited" and payload.get("source") != "backoff"):
            out.append(row)
    return out


def wake_now(conn: sqlite3.Connection, task_id: str, why: str, *, now: Optional[float] = None) -> bool:
    """Move a quota park's deadline to now, so the next tick's scheduled wake re-gates it and the
    launch check runs again. Inside or outside a txn the caller owns."""
    from hermes_cli import kanban_db as _kb
    now_i = int(time.time() if now is None else now)
    cur = conn.execute(
        "UPDATE tasks SET scheduled_until = ? WHERE id = ? AND status = 'scheduled' "
        "AND (scheduled_until IS NULL OR scheduled_until > ?)", (now_i, task_id, now_i))
    if cur.rowcount == 1:
        _kb._append_event(conn, task_id, "park_recheck", {"why": why})
        return True
    return False


# Last recheck per board database: every board's tick runs its own 5-minute read.
_LAST_RECHECK: dict[str, float] = {}


def _db_key(conn: sqlite3.Connection) -> str:
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        return str(row[2] or "") if row else ""
    except sqlite3.Error:
        return ""


def recheck_parks(conn: sqlite3.Connection, config: Mapping[str, Any], *,
                  now: Optional[float] = None, force: bool = False,
                  scope: Optional[Callable[[Optional[str]], ContextManager[Mapping[str, Any]]]] = None,
                  ) -> list[str]:
    """Every ``recheck_seconds``, wake the quota parks whose pool came back. Launches nothing:
    a woken card goes through the dispatcher's normal order and the launch check again.
    ``scope(assignee)`` binds the assignee profile (its config and cooldown store) per card."""
    from hermes_cli import kanban_db as _kb
    cfg = settings(config)
    now = time.time() if now is None else now
    key = _db_key(conn)
    if not force and now - _LAST_RECHECK.get(key, 0.0) < float(cfg.get("recheck_seconds") or 300):
        return []
    rows = parked_cards(conn)
    if rows:
        read_cpa_files(cfg, now=now, fresh=True)
    woken: list[str] = []
    try:
        for row in rows:
            # One card's bad assignee or check must not abort the rest, or re-run the read each tick.
            try:
                task = _kb.get_task(conn, row["id"])
                if task is None:
                    continue
                with (scope(task.assignee) if scope else contextlib.nullcontext(config)) as card_config:
                    if not enabled(card_config):
                        continue
                    verdict = check(task, card_config,
                                    priority=effective_priority(conn, task.id, task.priority), now=now)
                if verdict.launch:
                    with _kb.write_txn(conn):
                        if wake_now(conn, task.id, "pool available: " + verdict.reason[:200], now=now):
                            woken.append(task.id)
            except Exception:
                logger.warning("kanban park recheck failed for %s", row["id"], exc_info=True)
    finally:
        _LAST_RECHECK[key] = now
    return woken


def notify_pool_empty(conn: sqlite3.Connection, task: Any, verdict: Verdict,
                      cfg: Mapping[str, Any], deadline: int) -> bool:
    """Tell Brian once per park that a P0 or P1 card has no eligible pool: the earliest reset and
    1 option. Recorded on the card so a re-park of the same wall does not message again."""
    from hermes_cli import kanban_db as _kb
    if verdict.level not in URGENT_LEVELS:
        return False
    command = str(cfg.get("notify_command") or "").strip()
    if not command:
        return False
    # Once per wall: the same level against the same routes is the same wall, however often the
    # card re-parks on it (an unknown reset re-parks hourly).
    wall = verdict.level + ":" + ",".join(sorted(str(r.get("model")) for r in verdict.routes))
    prior = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'pool_empty_notified' "
        "ORDER BY id DESC LIMIT 1", (task.id,)).fetchone()
    if prior is not None:
        try:
            if (json.loads(prior["payload"] or "{}") or {}).get("wall") == wall:
                return False
        except ValueError:
            pass
    if verdict.reset_at is not None:
        at = datetime.fromtimestamp(verdict.reset_at).astimezone().strftime("%-I:%M %p %Z on %b %-d")
        when = f"The earliest reset is {at}."
    else:
        when = "No reset time is known; it checks again every hour."
    title = f"{verdict.level} card waiting on usage"
    message = (f"{task.title[:120]} has no model with usage left. {when} "
               f"Option: pin it to a model with usage left (hermes kanban set-model {task.id} <model> --reason ...), "
               "or it starts on its own when usage comes back.")
    try:
        argv = [os.path.expanduser(p) for p in shlex.split(command)] + [
            "--title", title, "--message", message, "--key", f"kanban-pool-empty-{task.id}",
            "--kind", "decision", "--no-url"]
        sent = subprocess.run(argv, capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        logger.warning("kanban launch check: pool-empty notice for %s failed", task.id, exc_info=True)
        sent = False
    if not sent:
        return False  # not recorded: the next park of this wall tries again
    with _kb.write_txn(conn):
        _kb._append_event(conn, task.id, "pool_empty_notified",
                          {"until": deadline, "wall": wall, "level": verdict.level})
    return True
