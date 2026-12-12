"""Session-start provider pacing, the durable admission record, and the billing-lane fence.

Hermes picks a background session's route once, when a logical execution starts: a Kanban claim, a
cron fire, a delegated child or a goal loop. ``pace_pick`` (agent/quota_pacing.py) chooses among the
first ``pace_band`` entries of the role's mapping chain, and the pick is stored in one
``quota_admissions`` row per logical execution in the profile's ``state.db``. A restart or a
compressed continuation of the same owner reuses it, and 2 racing starts both get the stored row.
When the store cannot be read or written the session takes the chain's first entry unpaced.

Everything is off unless ``quota_routing.enabled`` is true.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, UTC
from enum import Enum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from agent import quota_pacing

logger = logging.getLogger(__name__)

EXECUTION_HEADER = "X-Hermes-Execution-Id"
ABANDON_AFTER = timedelta(hours=24)
PACE_REASON = "pace:"
# Reasons that leave the session exactly as it would have started with quota routing off.
UNMANAGED = frozenset({"unmanaged", "protected_role", "explicit_pin", "unclassified"})

Family = str  # the pool name from ``quota_routing.routes``


class Lane(str, Enum):
    INCLUDED = "included"
    PAID = "paid"
    UNKNOWN = "unknown"


class Surface(str, Enum):
    KANBAN = "kanban"
    CRON = "cron"
    DELEGATION = "delegation"
    GOAL = "goal"


@dataclass(frozen=True, slots=True)
class Route:
    """One chain entry: the concrete route plus the pool and billing lane it was classified into."""

    family: Family
    provider: str
    model: str
    lane: Lane
    reasoning_effort: Optional[str] = None
    expensive: bool = False

    def entry(self) -> dict[str, Any]:
        out = {"provider": self.provider, "model": self.model}
        if self.reasoning_effort:
            out["reasoning_effort"] = self.reasoning_effort
        return out


@dataclass(frozen=True, slots=True)
class Work:
    """One logical execution asking for a route. ``key`` is the owner tuple: Kanban
    ``(board, task_id, execution_seq)``, cron ``(job_id, scheduled_instant)``, delegation
    ``(*parent_key, deleg_id, child_index)``, goal ``(*owner_key, "goal", goal_created_at)``.
    ``role`` is the mapping name. ``chain`` is the mapping's resolved chain, first choice first."""

    surface: Surface
    key: tuple[str, ...]
    role: str
    session_id: Optional[str]
    explicit_pin: bool
    chain: tuple[Route, ...] = ()
    band: int = 1

    @property
    def default(self) -> Optional[Route]:
        return self.chain[0] if self.chain else None


@dataclass(frozen=True, slots=True)
class Pick:
    route: Optional[Route]
    reason: str


# ── pool / lane table ────────────────────────────────────────────────────────────────────────────

def _settings(config: Mapping[str, Any]) -> Mapping[str, Any]:
    section = config.get("quota_routing") if isinstance(config, Mapping) else None
    return section if isinstance(section, Mapping) else {}


def enabled(config: Mapping[str, Any]) -> bool:
    return _settings(config).get("enabled") is True


def classify(provider: str, model: str, config: Mapping[str, Any]) -> tuple[Optional[Family], Lane, bool]:
    """Pool, billing lane and expensive flag of ``provider``/``model`` from ``quota_routing.routes``,
    the one table admission and every later bind read. An unmatched route has no pool and an unknown lane."""
    provider = str(provider or "").strip().lower()
    model = str(model or "").strip()
    routes = _settings(config).get("routes")
    for row in routes if isinstance(routes, (tuple, list)) else ():
        if not isinstance(row, Mapping):
            continue
        if str(row.get("provider") or "").strip().lower() != provider:
            continue
        if not fnmatchcase(model.lower(), str(row.get("model") or "*").strip().lower()):
            continue
        pool = str(row.get("family") or "").strip()
        try:
            lane = Lane(str(row.get("lane") or "unknown"))
        except ValueError:
            lane = Lane.UNKNOWN
        return (pool or None), lane, row.get("expensive") is True
    return None, Lane.UNKNOWN, False


def route_for(provider: str, model: str, config: Mapping[str, Any], reasoning_effort: Optional[str] = None,
              ) -> Optional[Route]:
    pool, lane, expensive = classify(provider, model, config)
    if pool is None or not provider or not model:
        return None
    return Route(pool, str(provider), str(model), lane, reasoning_effort, expensive)


# ── a mapping's chain ────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class MappingChain:
    """A mapping's entries, first choice first. ``routes[i]`` has an empty pool when entry ``i`` is not in
    ``quota_routing.routes`` (never a pacing candidate). ``entries`` are the wire-form fallback dicts."""

    name: str
    routes: tuple[Route, ...]
    entries: tuple[dict[str, Any], ...]
    band: int = 1

    def index_of(self, route: Route) -> Optional[int]:
        """``route``'s position, or None when it is not in this chain (a replay that outlived a mapping edit)."""
        from hermes_cli.fallback_config import same_fallback_model
        for index, candidate in enumerate(self.routes):
            if candidate.provider == route.provider and same_fallback_model(candidate.model, route.model):
                return index
        return None

    def fallbacks(self, route: Route) -> list[dict[str, Any]]:
        """Every other entry in chain order: what the session falls back along after starting on ``route``."""
        skip = self.index_of(route)
        return [dict(entry) for index, entry in enumerate(self.entries) if index != skip
                and self.routes[index].lane is Lane.INCLUDED
                and not (entry.get("base_url") or entry.get("api_key"))]


def _entry_route(entry: Mapping[str, Any], config: Mapping[str, Any], *, first: bool) -> Route:
    provider, model = str(entry.get("provider") or ""), str(entry.get("model") or "")
    effort = entry.get("reasoning_effort")
    route = route_for(provider, model, config, effort if isinstance(effort, str) else None)
    # An entry that brings its own endpoint or key is run only as written, as the first entry.
    if route is None or (not first and (entry.get("base_url") or entry.get("api_key"))):
        return Route("", provider, model, Lane.UNKNOWN)
    return route


def single_chain(provider: str, model: str, config: Mapping[str, Any], name: str = "") -> MappingChain:
    entry = {"provider": provider, "model": model}
    return MappingChain(name, (_entry_route(entry, config, first=True),), (entry,), 1)


def chain_for_mapping(name: str, config: Mapping[str, Any], default_provider: str = "") -> MappingChain:
    """The named mapping's chain. Resolving the mapping runs the mapping lint, so a mapping that fails it
    raises ``MappingError`` here exactly as an unknown mapping does."""
    from hermes_cli.kanban_mapping import mapping_route
    return chain_for_route(mapping_route(name, config), config, default_provider)


def chain_for_route(mapped: Any, config: Mapping[str, Any], default_provider: str = "") -> MappingChain:
    """The chain of an already resolved ``MappingRoute``. A route that is not a configured mapping (the
    subagent route an unmapped card runs on) has no ``pace_band`` and keeps chain order."""
    from hermes_cli.fallback_config import get_fallback_chain
    from hermes_cli.kanban_mapping import mapping_options
    from hermes_cli.model_alias_runtime import card_launch_route, expand_alias_entry
    fields, alias = card_launch_route(mapped.model, mapped.provider, mapped.reasoning_effort, config)
    first: dict[str, Any] = {"provider": fields.get("provider") or default_provider, "model": fields.get("model", "")}
    if fields.get("reasoning"):
        first["reasoning_effort"] = fields["reasoning"]
    if fields.get("base_url"):
        first["base_url"] = fields["base_url"]
    if alias is not None and alias.api_key:
        first["api_key"] = alias.api_key
    rest = []
    if mapped.fallback_providers is not None:
        rest = [expand_alias_entry(e, config) for e in
                get_fallback_chain({**config, "fallback_providers": mapped.fallback_providers, "fallback_model": None})]
    entries = (first, *rest)
    routes = tuple(_entry_route(entry, config, first=index == 0) for index, entry in enumerate(entries))
    raw = mapping_options(config).get(mapped.name, {}).get("pace_band")
    band = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1 else 1
    # A primary carrying its own binding cannot be recreated from a stored provider/model pair.
    pinned = bool(first.get("base_url") or first.get("api_key"))
    return MappingChain(mapped.name, routes, entries, 1 if pinned else min(band, len(routes)))


# ── the pick ─────────────────────────────────────────────────────────────────────────────────────

def _pick(work: Work, config: Mapping[str, Any], readings: Mapping[str, quota_pacing.PoolReading]) -> Pick:
    first = work.default
    if first is None or not first.family:
        return Pick(None, "unclassified")
    if work.role in quota_pacing.PROTECTED_ROLES:
        return Pick(None, "protected_role")
    if work.band <= 1 or len(work.chain) < 2:
        return Pick(first, "band_1")
    candidates = [quota_pacing.Candidate(r.family, r.lane is Lane.INCLUDED, r.expensive) for r in work.chain]
    pace = quota_pacing.pace_pick(candidates, work.band, readings, work.role)
    gaps = ",".join(f"{pool}={gap:.1f}" for pool, gap in sorted(pace.gaps.items()))
    return Pick(work.chain[pace.index], f"{PACE_REASON}{pace.reason}" + (f" {gaps}" if gaps else ""))


# ── durable admission record ─────────────────────────────────────────────────────────────────────

_DDL = """
CREATE TABLE IF NOT EXISTS quota_admissions (
    admission_key TEXT PRIMARY KEY,
    surface TEXT NOT NULL,
    session_id TEXT NOT NULL,
    family TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    lane TEXT NOT NULL,
    reason TEXT NOT NULL,
    decided_at REAL NOT NULL,
    reading_observed_at TEXT,
    reset_at TEXT,
    execution_id TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'active',
    reasoning_effort TEXT,
    last_used_at REAL
)"""
_INDEX = "CREATE INDEX IF NOT EXISTS idx_quota_admissions_session ON quota_admissions(session_id)"


def _ensure_schema(conn: Any) -> None:
    conn.execute(_DDL)
    conn.execute(_INDEX)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(quota_admissions)")}
    if "reasoning_effort" not in columns:
        conn.execute("ALTER TABLE quota_admissions ADD COLUMN reasoning_effort TEXT")
    if "last_used_at" not in columns:
        conn.execute("ALTER TABLE quota_admissions ADD COLUMN last_used_at REAL")


def _touch_and_sweep(conn: Any, key: str, now: float) -> None:
    """A lookup is a reference. It stamps the row it resolves and never abandons it, so a replay of a live
    execution reuses its pick and execution id however long the gap, and the 24 hours run from the last use.
    Every other row unreferenced for 24 hours is abandoned (``decided_at`` stands in for a row never looked up)."""
    conn.execute("UPDATE quota_admissions SET last_used_at=? WHERE admission_key=? AND outcome='active'", (now, key))
    conn.execute("UPDATE quota_admissions SET outcome='abandoned' WHERE outcome='active' AND admission_key<>? "
                 "AND COALESCE(last_used_at, decided_at) < ?", (key, now - ABANDON_AFTER.total_seconds()))


class StoreDown(RuntimeError):
    """The admission store could not be read or written."""


class RouteRefused(ValueError):
    """Managed work cannot resolve a route that preserves its admission."""


class ForeignOwner(RuntimeError):
    """Another logical execution already owns this session id."""


@dataclass(frozen=True, slots=True)
class Admitted:
    route: Optional[Route]
    reason: str
    execution_id: Optional[str]
    reused: bool = False


@dataclass(frozen=True, slots=True)
class Stored:
    """What ``record`` returns: the row that won, which every racing start adopts."""

    route: Route
    execution_id: str
    reason: str
    fresh: bool = field(default=True, compare=False)


def _record_in(conn: Any, key: str, surface: Surface, session_id: str, select: Callable[[Any], Pick]) -> Stored:
    """Create-if-absent on the caller's write transaction; an existing active row wins."""
    _ensure_schema(conn)
    existing = conn.execute("SELECT * FROM quota_admissions WHERE admission_key=?", (key,)).fetchone()
    if existing is not None and existing["outcome"] == "active":
        return Stored(_row_route(existing), existing["execution_id"], existing["reason"], fresh=False)
    decision = select(conn)
    chosen = decision.route
    if chosen is None:
        raise ValueError("cannot record an empty route")
    execution_id = "hx_" + uuid.uuid4().hex
    decided_at = time.time()  # the admission is the row's first use, so the 24 hours run from it
    conn.execute(
        "INSERT OR REPLACE INTO quota_admissions (admission_key, surface, session_id, family, provider, model, "
        "lane, reason, decided_at, reading_observed_at, reset_at, execution_id, outcome, reasoning_effort, "
        "last_used_at) VALUES (?,?,?,?,?,?,?,?,?,NULL,NULL,?,'active',?,?)",
        (key, surface.value, session_id, chosen.family, chosen.provider, chosen.model, chosen.lane.value,
         decision.reason, decided_at, execution_id, chosen.reasoning_effort, decided_at))
    return Stored(chosen, execution_id, decision.reason)


def require_route(admitted: Admitted) -> Optional[Route]:
    """The admitted route, or None for work quota routing leaves as it found it. A managed execution that
    resolved no route is refused."""
    if admitted.route is None and admitted.reason not in UNMANAGED:
        raise RouteRefused(f"Quota routing refused ({admitted.reason}): no route to start on")
    return admitted.route


def admission_key(surface: Surface, key: Sequence[str], home: Optional[Path] = None) -> str:
    from hermes_constants import get_hermes_home
    owner = [str((home or get_hermes_home()).resolve()), surface.value, *[str(part) for part in key]]
    return json.dumps(owner, separators=(",", ":"))


def _row_route(row: Mapping[str, Any]) -> Route:
    return Route(row["family"], row["provider"], row["model"], Lane(row["lane"]), row["reasoning_effort"])


def _lineage_ids(db: Any, session_id: str) -> list[str]:
    ids = [session_id]
    try:
        ids.extend(db.get_compression_lineage(session_id) or [])
    except Exception as exc:
        raise StoreDown(f"compression lineage unreadable: {exc}") from exc
    return list(dict.fromkeys(ids))


def lookup(db: Any, key: str, session_id: Optional[str], *, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """The live record for ``key``, stamped as used. A different key's record unused for 24h is abandoned;
    this one never is. A session id (or its compression lineage) already bound to another key raises
    ``ForeignOwner``."""
    if db is None:
        raise StoreDown("no state store")
    now = time.time() if now is None else now

    def _read(conn):
        _ensure_schema(conn)
        _touch_and_sweep(conn, key, now)
        row = conn.execute("SELECT * FROM quota_admissions WHERE admission_key=?", (key,)).fetchone()
        return dict(row) if row is not None else None

    try:
        row = db._execute_write(_read)
    except Exception as exc:
        raise StoreDown(str(exc)) from exc
    if session_id:
        for sid in _lineage_ids(db, session_id):
            try:
                other = db._read_one("SELECT admission_key FROM quota_admissions WHERE session_id=? "
                                     "AND outcome='active' AND admission_key<>?", (sid, key))
            except Exception as exc:
                raise StoreDown(str(exc)) from exc
            if other is not None:
                raise ForeignOwner(f"session {sid} is owned by {other[0]}")
    if row is None or row["outcome"] != "active":
        return None
    return row


def record(db: Any, key: str, surface: Surface, session_id: str, route: Route, reason: str, *,
           route_write: Any = None, select: Optional[Callable[[Any], Pick]] = None) -> Stored:
    """Create-if-absent the active record, together with ``route_write(conn)`` in one transaction: a failed
    route write leaves no active record. Returns the route and execution id the stored row carries, which
    is the existing row's when another start of the same execution won the race (it alone writes the route)."""
    if db is None:
        raise StoreDown("no state store")

    def _write(conn):
        stored = _record_in(conn, key, surface, session_id, select or (lambda _conn: Pick(route, reason)))
        if route_write is not None and stored.fresh:
            route_write(conn)
        return stored

    try:
        return db._execute_write(_write)
    except Exception as exc:
        raise StoreDown(str(exc)) from exc


def end(db: Any, key: str, outcome: str = "ended") -> None:
    if db is None:
        return
    try:
        db._execute_write(lambda conn: conn.execute(
            "UPDATE quota_admissions SET outcome=? WHERE admission_key=? AND outcome='active'", (outcome, key)))
    except Exception:
        logger.warning("quota admission %s could not be marked %s", key, outcome, exc_info=True)


def _with_recent_admissions(conn: Any, readings: Mapping[str, quota_pacing.PoolReading]):
    observed = [w.observed_at.timestamp() for r in readings.values() for w in r.windows
                if not w.stale and w.observed_at is not None]
    if not observed:
        return readings
    rows = conn.execute("SELECT family, decided_at FROM quota_admissions WHERE reason LIKE ? "
                        "AND outcome<>'abandoned' AND decided_at>=?", (PACE_REASON + "%", min(observed)))
    return quota_pacing.apply_burst(readings, [(r[0], r[1]) for r in rows])


def unmanaged_admission(work: Work, config: Mapping[str, Any]) -> Optional[Admitted]:
    """The answer for work quota routing leaves alone, or None when the work is managed."""
    if not enabled(config) or work.explicit_pin or work.default is None:
        return Admitted(None, "explicit_pin" if work.explicit_pin else "unmanaged", None)
    if work.role in quota_pacing.PROTECTED_ROLES or not work.default.family:
        return Admitted(None, "protected_role" if work.role in quota_pacing.PROTECTED_ROLES else "unclassified", None)
    return None


def _readings(work: Work, config: Mapping[str, Any], read_pools: Optional[Callable[[], Any]], now: Optional[datetime]):
    if work.band > 1 and len(work.chain) > 1:
        return read_pools() if read_pools else quota_pacing.read_pools(config, now or quota_pacing.now_utc())
    return {}


def admit(work: Work, config: Mapping[str, Any], db: Any, read_pools: Optional[Callable[[], Any]] = None,
          *, now: Optional[datetime] = None) -> Admitted:
    """Resolve one logical execution's route. A replay reuses the durable record (no re-roll). Otherwise
    ``pace_pick`` chooses among the mapping's band and the pick is stored; the route that comes back from
    the store is the answer, so racing starts agree. Store or quota trouble leaves the first entry."""
    unmanaged = unmanaged_admission(work, config)
    if unmanaged is not None:
        return unmanaged
    if not work.key or not work.session_id:
        return Admitted(work.default, "no_execution_identity", None)
    key = admission_key(work.surface, work.key)
    if callable(getattr(db, "admit_quota", None)):
        return _admit_via_owner(db, work, config, read_pools, now)
    store_ok = True
    try:
        row = lookup(db, key, work.session_id)
    except ForeignOwner as exc:
        logger.warning("quota admission collision for %s: %s", key, exc)
        return Admitted(work.default, "foreign_owner", None)
    except StoreDown as exc:
        logger.warning("quota admission store unavailable for %s: %s", key, exc)
        row, store_ok = None, False
    if row is not None:
        return Admitted(_row_route(row), "replayed", row["execution_id"], reused=True)
    if not store_ok:
        return Admitted(work.default, "store_down", None)
    # Fetch CPA before taking the write lock. Charge intervening admissions under the same
    # transaction as this decision, including concurrent starts with a different execution key.
    readings = _readings(work, config, read_pools, now)

    def select(conn):
        return _pick(work, config, _with_recent_admissions(conn, readings))
    try:
        stored = record(db, key, work.surface, work.session_id, work.chain[0], "chain_order", select=select)
    except StoreDown as exc:
        logger.warning("quota admission %s not recorded (%s); starting on the first entry", key, exc)
        return Admitted(work.default, "store_down", None)
    logger.info("quota admission %s surface=%s role=%s reason=%s pool=%s", key, work.surface.value, work.role,
                stored.reason, stored.route.family)
    return Admitted(stored.route, stored.reason, stored.execution_id)


# ── a worker's admission: the owner hosts the table and records the pick ──────────────────────────

def _route_wire(route: Route) -> dict[str, Any]:
    return {"family": route.family, "provider": route.provider, "model": route.model, "lane": route.lane.value,
            "reasoning_effort": route.reasoning_effort, "expensive": route.expensive}


def _route_from_wire(raw: Mapping[str, Any]) -> Route:
    if not isinstance(raw, Mapping):
        raise TypeError("route is not a mapping")
    effort = raw.get("reasoning_effort")
    return Route(str(raw["family"]), str(raw["provider"]), str(raw["model"]), Lane(raw["lane"]),
                 effort if isinstance(effort, str) else None, raw.get("expensive") is True)


def admission_request(work: Work, config: Mapping[str, Any], read_pools: Optional[Callable[[], Any]] = None,
                      *, now: Optional[datetime] = None) -> dict[str, Any]:
    """A worker's admission, sent to the owner that hosts ``quota_admissions`` (``quota.admit`` for the
    worker's own execution, ``child.reserve`` for a delegated child whose session id the owner mints). The
    owner records the pick in the receipt's transaction, burst control included, with the worker's readings."""
    readings = _readings(work, config, read_pools, now)
    return {"surface": work.surface.value, "key": list(work.key), "role": work.role, "band": work.band,
            "chain": [_route_wire(route) for route in work.chain],
            "readings": [quota_pacing.reading_wire(reading) for reading in readings.values()]}


SETTLED_REASON = PACE_REASON + "settled_first_entry"  # still a pace pick: burst control counts the pool it landed on


def _wire_list(value: Any) -> Sequence[Any]:
    if not isinstance(value, (list, tuple)):
        raise TypeError("expected a list")
    return value


def _parse_request(request: Mapping[str, Any], session_id: str) -> tuple[Work, dict[str, Any], Optional[Route]]:
    """The worker's request as typed values. Any malformed nested value is a ``ValueError`` so the owner
    answers a refusal, never an error that would strand the worker's journal."""
    try:
        surface = Surface(str(request["surface"]))
        key = tuple(str(part) for part in _wire_list(request["key"]))
        chain = tuple(_route_from_wire(raw) for raw in _wire_list(request["chain"]))
        readings = {}
        for raw in _wire_list(request["readings"]):
            if not isinstance(raw, Mapping) or any(not isinstance(w, Mapping) for w in _wire_list(raw.get("windows") or [])):
                raise TypeError("reading is malformed")
            reading = quota_pacing.reading_from_wire(raw)
            readings[reading.name] = reading
        settle = request.get("settle")
        settle_route = _route_from_wire(settle) if settle is not None else None
        work = Work(surface, key, str(request["role"]), session_id, False, chain, int(request["band"]))
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"invalid admission request: {exc}") from exc
    if not key or not chain or not chain[0].family:
        raise ValueError("invalid admission request: no key or chain")
    if settle_route is not None and (settle_route.provider, settle_route.model) != (chain[0].provider, chain[0].model):
        raise ValueError("invalid admission request: settle is not the first entry")
    return work, readings, settle_route


def record_remote(conn: Any, home: Path, request: Mapping[str, Any], session_id: str, *,
                  may_create: Optional[Callable[[Surface, tuple[str, ...]], bool]] = None) -> dict[str, Any]:
    """Owner side of ``admission_request`` on the receipt's write connection. The key is the worker's claim,
    so it is bound to the verified worker before anything is read or written: a key the assignment does
    not derive (``may_create``) is refused (``unbound_key``) unless the worker's own lineage already holds
    its row, and another session's row is never returned (``foreign_owner``). Within that, a replay returns the stored row,
    a session id already bound to another key is refused, and anything else is picked and stored. A
    ``settle`` request records that the worker started on its first entry although a different pick was
    stored, so the durable row, and burst control with it, describe the route actually used."""
    work, readings, settle_route = _parse_request(request, session_id)
    surface, key = work.surface, work.key
    _ensure_schema(conn)
    owned = admission_key(surface, key, home)
    _touch_and_sweep(conn, owned, time.time())
    from hermes_state_runtime_workers import runtime_lineage
    lineage = runtime_lineage(conn, session_id)
    for sid in lineage:
        other = conn.execute("SELECT admission_key FROM quota_admissions WHERE session_id=? "
                             "AND outcome='active' AND admission_key<>?", (sid, owned)).fetchone()
        if other is not None:
            return {"refused": "foreign_owner"}
    row = conn.execute("SELECT session_id, outcome FROM quota_admissions WHERE admission_key=?", (owned,)).fetchone()
    live = row is not None and row["outcome"] == "active"
    if live and row["session_id"] not in lineage:
        return {"refused": "foreign_owner"}
    if not live and may_create is not None and not may_create(surface, key):
        return {"refused": "unbound_key"}
    if settle_route is not None and live:
        conn.execute("UPDATE quota_admissions SET family=?, provider=?, model=?, lane=?, reasoning_effort=?, reason=? "
                     "WHERE admission_key=? AND outcome='active'",
                     (settle_route.family, settle_route.provider, settle_route.model, settle_route.lane.value,
                      settle_route.reasoning_effort, SETTLED_REASON, owned))
    select = ((lambda c: Pick(settle_route, SETTLED_REASON)) if settle_route is not None
              else (lambda c: _pick(work, {}, _with_recent_admissions(c, readings))))
    stored = _record_in(conn, owned, surface, session_id, select)
    return {"route": _route_wire(stored.route), "execution_id": stored.execution_id, "reason": stored.reason,
            "reused": not stored.fresh}


def admitted_from_owner(result: Mapping[str, Any], work: Work) -> Admitted:
    """The owner's answer to ``admission_request``. A refused or malformed answer leaves the first entry,
    exactly as a down store does."""
    if result.get("refused") == "foreign_owner":
        return Admitted(work.default, "foreign_owner", None)
    if "route" not in result:
        logger.warning("quota admission via the owner refused for %s: %s", work.key, result.get("refused"))
        return Admitted(work.default, "store_down", None)
    return Admitted(_route_from_wire(result["route"]), str(result["reason"]), str(result["execution_id"]),
                    reused=result.get("reused") is True)


def _admit_via_owner(db: Any, work: Work, config: Mapping[str, Any], read_pools: Optional[Callable[[], Any]],
                     now: Optional[datetime]) -> Admitted:
    """``admit`` for a worker process: its store has no admission table, so the owner admits on its behalf.
    A refused or unreachable owner leaves the first entry, exactly as a down store does."""
    try:
        result = db.admit_quota(admission_request(work, config, read_pools, now=now))
    except Exception:  # health: allow BLE001 -- an unreachable owner must start the session on its first entry
        logger.warning("quota admission via the owner failed for %s; starting on the first entry", work.key,
                       exc_info=True)
        return Admitted(work.default, "store_down", None)
    return admitted_from_owner(result, work)


@dataclass(frozen=True, slots=True)
class GoalOwner:
    """The session or card that owns a goal loop: its admission key and mapping, and whether it is background."""

    surface: Surface
    key: tuple[str, ...]
    session_id: Optional[str]
    role: str
    background: bool


def admit_goal_loop(owner: GoalOwner, chain: MappingChain, config: Mapping[str, Any], db: Any,
                    read_pools: Optional[Callable[[], Any]] = None) -> Admitted:
    """Goal-loop start. A goal is paced only when its owner is a background role, using the owner's
    mapping, and the loop continues the owner's own stored admission: the same route and execution id,
    never a second pick for a session that is already running."""
    if not owner.background:
        return Admitted(None, "attended_goal", None)
    work = Work(owner.surface, owner.key, owner.role or chain.name, owner.session_id, False, chain.routes, chain.band)
    return admit(work, config, db, read_pools)


# ── billing-lane guard ──────────────────────────────────────────────────────────────────────────

@dataclass(slots=True)
class Fence:
    """Automatic recovery stays on included-lane entries: a paced session falls back along its chain, never to a paid one."""

    route: Route
    config: Mapping[str, Any] = field(default_factory=dict)

    def allows(self, provider: str, model: str) -> bool:
        _, lane, _ = classify(provider, model, self.config)
        return lane is Lane.INCLUDED

    def filter(self, chain: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        return [dict(e) for e in chain if isinstance(e, Mapping)
                and self.allows(str(e.get("provider") or ""), str(e.get("model") or ""))]


@dataclass(frozen=True, slots=True)
class AgentPin:
    """What an admission hands to ``AIAgent(quota_admission=...)``."""

    route: Optional[Route]
    execution_id: Optional[str]
    config: Mapping[str, Any]
    owner_key: tuple[str, ...] = ()
    skipped: tuple[tuple[str, str, str], ...] = ()


def agent_pin(admitted: Admitted, config: Mapping[str, Any], owner_key: Sequence[str] = ()) -> Optional[AgentPin]:
    if admitted.route is None and not admitted.execution_id:
        return None
    return AgentPin(admitted.route, admitted.execution_id, dict(config), tuple(owner_key))


def pin_payload(pin: Optional[AgentPin]) -> Optional[dict[str, Any]]:
    """JSON form of a pin for a worker process (the config is the worker's own frozen snapshot)."""
    if pin is None:
        return None
    route = pin.route
    return {"route": None if route is None else {"family": route.family, "provider": route.provider,
                                                 "model": route.model, "lane": route.lane.value,
                                                 "reasoning_effort": route.reasoning_effort},
            "execution_id": pin.execution_id, "owner_key": list(pin.owner_key)}


def pin_from_payload(payload: Any, config: Mapping[str, Any]) -> Optional[AgentPin]:
    if not isinstance(payload, Mapping):
        return None
    raw = payload.get("route")
    route = None
    if isinstance(raw, Mapping):
        route = Route(raw["family"], raw["provider"], raw["model"], Lane(raw["lane"]), raw.get("reasoning_effort"))
    return AgentPin(route, payload.get("execution_id"), dict(config), tuple(payload.get("owner_key") or ()))


def install(agent: Any, pin: Optional[AgentPin]) -> None:
    """Bind the automatic pin's fence and execution id before the init fallback chain is built."""
    agent._quota_fence = Fence(pin.route, pin.config) if pin is not None and pin.route is not None else None
    agent._quota_execution_id = pin.execution_id if pin is not None else None
    agent._quota_owner_key = pin.owner_key if pin is not None else ()
    if pin is not None:
        agent._quota_skipped_routes = pin.skipped


def recovery_allowed(agent: Any, provider: str, model: str) -> bool:
    """Every automatic recovery path asks this before installing a client. An explicit ``/model``
    clears the fence (user override), so only automatic paths see it."""
    fence = getattr(agent, "_quota_fence", None)
    if not isinstance(fence, Fence):
        return True
    allowed = fence.allows(provider, model)
    if not allowed:
        logger.warning("quota fence refused %s/%s for a %s session", provider, model, fence.route.family)
    return allowed


def clear_fence(agent: Any) -> None:
    agent._quota_fence = None


def with_execution_header(kwargs: dict, execution_id: Any) -> dict:
    """Add the execution id header; ``prompt_cache_key`` and the body are untouched."""
    if not isinstance(execution_id, str) or not execution_id:
        return kwargs
    headers = {k: v for k, v in (kwargs.get("extra_headers") or {}).items() if k.lower() != EXECUTION_HEADER.lower()}
    return {**kwargs, "extra_headers": {**headers, EXECUTION_HEADER: execution_id}}


def with_execution_id(agent: Any, kwargs: dict) -> dict:
    return with_execution_header(kwargs, getattr(agent, "_quota_execution_id", None))
