"""Provider pacing: start a background session on the band entry whose pool is furthest behind pace.

``pace_pick`` is pure. Readings come from CLIProxyAPI's ``GET /v0/management/quota/pools`` (cached),
burst control adds the estimated cost of sessions this profile already admitted since each window was
observed, and the per-pool session cost comes from the report's ``pool-cost.json``.

A pool's gap is the smallest ``elapsed% - used%`` over its windows. Anything unreadable (failed read,
stale or missing window) is gap 0, which keeps chain order.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, UTC
from typing import Any, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

GAP_THRESHOLD = 5.0
PROTECTED_ROLES = frozenset({"main", "critical", "attended"})
MIN_SESSIONS = 20


@dataclass(frozen=True, slots=True)
class Window:
    elapsed_pct: Optional[float]
    used_pct: Optional[float]
    observed_at: Optional[datetime]
    stale: bool = False
    pending: int = 0


@dataclass(frozen=True, slots=True)
class PoolReading:
    name: str
    pace_boost: bool
    windows: tuple[Window, ...]
    cost_pct: Optional[float] = None  # median session cost; None when there is no usable estimate

    def gap(self) -> float:
        if not self.windows:
            return 0.0
        gaps = []
        for window in self.windows:
            if window.stale or window.elapsed_pct is None or window.used_pct is None:
                return 0.0
            burst = window.pending * self.cost_pct if self.cost_pct is not None else 0.0
            gaps.append(window.elapsed_pct - (window.used_pct + burst))
        return min(gaps)


@dataclass(frozen=True, slots=True)
class Candidate:
    pool: str
    included: bool
    expensive: bool = False


@dataclass(frozen=True, slots=True)
class Pace:
    index: int
    reason: str
    gaps: Mapping[str, float]


def pace_pick(chain: Sequence[Candidate], band: int, readings: Mapping[str, PoolReading], role: str) -> Pace:
    """Index of the chain entry to start on. Only the first ``band`` entries compete, the first entry
    wins ties and any gap under ``GAP_THRESHOLD``, and a moved-ahead entry must be an included,
    non-expensive entry whose pool boosts and has a usable cost estimate."""
    if not chain:
        raise ValueError("empty chain")
    if role in PROTECTED_ROLES:
        return Pace(0, "protected_role", {})
    if band <= 1 or len(chain) < 2:
        return Pace(0, "band_1", {})
    gaps: dict[str, float] = {}
    best, best_gap = 0, 0.0
    for index, entry in enumerate(chain[:band]):
        reading = readings.get(entry.pool)
        if reading is None or reading.cost_pct is None:
            continue  # index 0 is still the default, but cannot compete on an uncosted gap
        if index and not (entry.included and not entry.expensive and reading.pace_boost):
            continue
        gap = reading.gap()
        gap = gap if gap >= GAP_THRESHOLD else 0.0
        gaps.setdefault(entry.pool, gap)
        if gap > best_gap:
            best, best_gap = index, gap
    return Pace(best, "paced" if best else "chain_order", gaps)


def reading_wire(reading: PoolReading) -> dict[str, Any]:
    return {"name": reading.name, "pace_boost": reading.pace_boost, "cost_pct": reading.cost_pct,
            "windows": [{"elapsed_pct": w.elapsed_pct, "used_pct": w.used_pct, "stale": w.stale,
                         "observed_at": w.observed_at.isoformat() if w.observed_at else None}
                        for w in reading.windows]}


def reading_from_wire(raw: Mapping[str, Any]) -> PoolReading:
    """A reading a worker sent to its owner. Malformed fields read as stale, never as a gap."""
    cost = raw.get("cost_pct")
    windows = []
    for w in raw.get("windows") or ():
        observed = _parse_time(w.get("observed_at"))
        elapsed, used = _pct(w.get("elapsed_pct")), _pct(w.get("used_pct"))
        windows.append(Window(elapsed, used, observed, w.get("stale") is True or observed is None))
    return PoolReading(str(raw["name"]), raw.get("pace_boost") is True, tuple(windows),
                       float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0
                       else None)


def apply_burst(readings: Mapping[str, PoolReading], admitted: Sequence[tuple[str, float]]) -> dict[str, PoolReading]:
    """Count, per window, the sessions admitted to the pool at or after the window's ``observed_at``."""
    out = {}
    for name, reading in readings.items():
        windows = tuple(
            replace(window, pending=sum(1 for pool, at in admitted
                                        if pool == name and window.observed_at is not None
                                        and at >= window.observed_at.timestamp()))
            for window in reading.windows)
        out[name] = replace(reading, windows=windows)
    return out


# ── readings: CPA quota pools, cached ────────────────────────────────────────────────────────────

_CACHE: dict[tuple[str, str, str], tuple[float, Optional[dict[str, Any]]]] = {}
_CACHE_LOCK = threading.Lock()


def _section(config: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    root = config.get("quota_routing") if isinstance(config, Mapping) else None
    value = root.get(name) if isinstance(root, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def _number(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_time(value: Any) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.utcoffset() is not None else None


def _pct(value: Any) -> Optional[float]:
    return float(value) if type(value) in (int, float) and 0 <= value <= 100 else None


def _fetch(config: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The pools document, cached for ``cache_seconds`` (a failed read is cached too: gap 0 until it expires)."""
    settings = _section(config, "pools")
    url = str(settings.get("url") or "").strip()
    if not url:
        return None
    key_env = str(settings.get("key_env") or "").strip()
    from hermes_constants import hermes_home_key
    # Per profile: one multiplexed process serves several homes, each with its own key and readings.
    cache_key = (hermes_home_key(), url, key_env)
    ttl = _number(settings.get("cache_seconds"), 300.0)
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached is not None and time.monotonic() - cached[0] < ttl:
            return cached[1]
    document: Optional[dict[str, Any]] = None
    try:
        headers = {"Accept": "application/json"}
        if key_env:
            from hermes_cli.config import get_env_value
            token = (get_env_value(key_env) or "").strip()
            if token:
                headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=_number(settings.get("timeout_seconds"), 3.0)) as response:
            parsed = json.loads(response.read())
        document = parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError) as exc:  # URLError/HTTPError/timeouts are OSError, bad JSON is ValueError: gap 0, never a failed start
        logger.warning("quota pools unreadable (%s): %s", url, exc)
    with _CACHE_LOCK:
        _CACHE[cache_key] = (time.monotonic(), document)
    return document


def read_costs(config: Mapping[str, Any], now: datetime) -> dict[str, float]:
    """Median session cost (% of the pool's binding window) per pool, usable estimates only: at least
    ``MIN_SESSIONS`` sessions and a report no older than ``cost.max_age_hours``."""
    from hermes_constants import get_hermes_home
    settings = _section(config, "cost")
    max_age = timedelta(hours=_number(settings.get("max_age_hours"), 36.0))
    path = get_hermes_home() / "state" / "quota-routing" / "pool-cost.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    rows = document.get("pools") if isinstance(document, dict) else None
    costs = {}
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        computed = _parse_time(row.get("computed_at") or document.get("computed_at"))
        median = row.get("median_session_pct")
        sessions = row.get("sessions")
        if computed is None or not timedelta(0) <= now - computed <= max_age:
            continue
        if not isinstance(median, (int, float)) or isinstance(median, bool) or median <= 0:
            continue
        if not isinstance(sessions, int) or sessions < max(MIN_SESSIONS, _number(settings.get("min_sessions"), MIN_SESSIONS)):
            continue
        costs[str(row.get("pool") or "")] = float(median)
    return costs


def read_pools(config: Mapping[str, Any], now: datetime) -> dict[str, PoolReading]:
    """Pool readings with their usable cost estimate. Empty when CPA cannot be read."""
    document = _fetch(config)
    pools = document.get("pools") if isinstance(document, dict) else None
    if not isinstance(pools, list):
        return {}
    max_age = timedelta(seconds=_number(_section(config, "pools").get("max_age_seconds"), 1200.0))
    costs = read_costs(config, now)
    readings = {}
    for pool in pools:
        if not isinstance(pool, dict) or not isinstance(pool.get("windows"), list) or not pool.get("name"):
            continue
        windows = []
        for raw in pool["windows"]:
            if not isinstance(raw, dict):
                continue
            observed = _parse_time(raw.get("observed_at"))
            stale = (raw.get("stale") is True or observed is None or not timedelta(0) <= now - observed <= max_age)
            windows.append(Window(_pct(raw.get("elapsed_percent")), _pct(raw.get("used_percent")), observed, stale))
        name = str(pool["name"])
        readings[name] = PoolReading(name, pool.get("pace_boost") is True, tuple(windows), costs.get(name))
    return readings


def now_utc() -> datetime:
    return datetime.now(UTC)
