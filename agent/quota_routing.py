"""Session-start family picker, durable Grok admission, and the family/lane fence.

Hermes picks a session's model family (Sol, Claude, Grok) once, when a logical execution starts:
a Kanban claim, a cron fire, or a delegated child. Grok is admitted only through
``decide_grok_admission`` on a fresh quota reading. Every other outcome installs the surface's
non-Grok default as the automatic pin, so no fallback can reach Grok afterwards.

The admission is durable: one ``quota_admissions`` row per logical execution in the profile's
``state.db``, written through the store handle's ``state_meta`` transaction cursor. A restart or a compressed continuation of the same owner reuses it; a different owner
presenting the same session id is refused. When the store cannot be read or written, Grok is
refused (fail closed).

Everything is off unless ``quota_routing.enabled`` is true.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, UTC
from enum import Enum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence

from agent.quota_admission import Admission, GrokDecision, QuotaReading, decide_grok_admission

logger = logging.getLogger(__name__)

EXECUTION_HEADER = "X-Hermes-Execution-Id"
ABANDON_AFTER = timedelta(hours=24)
ELIGIBLE_ROLES = frozenset({"kanban_worker", "cron", "worker", "explorer", "coder"})


class Family(str, Enum):
    SOL = "sol"
    CLAUDE = "claude"
    GROK = "grok"


class Lane(str, Enum):
    INCLUDED = "included"
    PAID = "paid"
    UNKNOWN = "unknown"


class Surface(str, Enum):
    KANBAN = "kanban"
    CRON = "cron"
    DELEGATION = "delegation"


@dataclass(frozen=True, slots=True)
class Route:
    """An automatic pin: the concrete route plus the family and billing lane it was admitted on."""

    family: Family
    provider: str
    model: str
    lane: Lane
    reasoning_effort: Optional[str] = None

    def entry(self) -> dict[str, Any]:
        out = {"provider": self.provider, "model": self.model}
        if self.reasoning_effort:
            out["reasoning_effort"] = self.reasoning_effort
        return out


@dataclass(frozen=True, slots=True)
class Work:
    """One logical execution asking for a route. ``key`` is the owner tuple (Definitions):
    Kanban ``(board, task_id, execution_seq)``, cron ``(job_id, scheduled_instant)``, delegation
    ``(*parent_key, deleg_id, child_index)``."""

    surface: Surface
    key: tuple[str, ...]
    role: str
    session_id: Optional[str]
    explicit_pin: bool
    default: Optional[Route]
    inherited_family: Optional[Family] = None


@dataclass(frozen=True, slots=True)
class QuotaState:
    """Everything the pure picker needs, read by the caller just before the decision."""

    now: datetime
    readings: Sequence[QuotaReading] = ()
    interval: timedelta = timedelta(minutes=5)
    account: str = ""
    lane_included: bool = False
    cooldown: bool = True
    short_headroom: Optional[float] = None
    fence_ok: bool = False
    store_ok: bool = False
    grok: Optional[Route] = None


@dataclass(frozen=True, slots=True)
class Pick:
    route: Optional[Route]
    reason: str
    decision: Optional[GrokDecision] = None


# ── family / lane table ──────────────────────────────────────────────────────────────────────────

def _settings(config: Mapping[str, Any]) -> Mapping[str, Any]:
    section = config.get("quota_routing") if isinstance(config, Mapping) else None
    return section if isinstance(section, Mapping) else {}


def enabled(config: Mapping[str, Any]) -> bool:
    return _settings(config).get("enabled") is True


def classify(provider: str, model: str, config: Mapping[str, Any]) -> tuple[Optional[Family], Lane]:
    """Family and billing lane of ``provider``/``model`` from ``quota_routing.routes``, the one table
    admission and every later bind read. An unmatched route has no family and an unknown lane."""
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
        try:
            family = Family(str(row.get("family") or ""))
        except ValueError:
            return None, Lane.UNKNOWN
        try:
            lane = Lane(str(row.get("lane") or "unknown"))
        except ValueError:
            lane = Lane.UNKNOWN
        return family, lane
    return None, Lane.UNKNOWN


def route_for(provider: str, model: str, config: Mapping[str, Any], reasoning_effort: Optional[str] = None,
              ) -> Optional[Route]:
    family, lane = classify(provider, model, config)
    if family is None or not provider or not model:
        return None
    return Route(family, str(provider), str(model), lane, reasoning_effort)


def grok_route(config: Mapping[str, Any]) -> Optional[Route]:
    """The concrete Grok route read from config at admission (never hard-coded)."""
    grok = _settings(config).get("grok")
    if not isinstance(grok, Mapping):
        return None
    route = route_for(str(grok.get("provider") or ""), str(grok.get("model") or ""), config)
    return route if route is not None and route.family is Family.GROK else None


# ── the pure picker ──────────────────────────────────────────────────────────────────────────────

def pick_route(surface: Surface, work: Work, config: Mapping[str, Any], quota_state: QuotaState) -> Optional[Route]:
    """The Grok route when this execution is admitted to Grok, else None. Pure: reads only its
    arguments. None is never permission to use Grok; the caller installs the fenced default."""
    return _pick(surface, work, config, quota_state).route


def _pick(surface: Surface, work: Work, config: Mapping[str, Any], state: QuotaState) -> Pick:
    if not enabled(config):
        return Pick(None, "disabled")
    if work.surface is not surface:
        return Pick(None, "surface_mismatch")
    if work.explicit_pin:
        return Pick(None, "explicit_pin")
    if work.role not in ELIGIBLE_ROLES:
        return Pick(None, "ineligible_role")
    if not work.key or not work.session_id:
        return Pick(None, "no_execution_identity")
    if not state.store_ok:
        return Pick(None, "store_down")
    if not state.fence_ok:
        return Pick(None, "fence_absent")
    grok = state.grok
    if grok is None or grok.family is not Family.GROK or grok.lane is not Lane.INCLUDED:
        return Pick(None, "grok_unconfigured")
    decision = decide_grok_admission(
        Admission(fresh=True, eligible_background=True, has_explicit_pin=False), state.readings,
        now=state.now, interval=state.interval, account=state.account, included=state.lane_included,
        cooldown=state.cooldown, short_headroom=state.short_headroom)
    if not decision.allow:
        return Pick(None, decision.reason, decision)
    return Pick(grok, decision.reason, decision)


def fenced_default(work: Work) -> Optional[Route]:
    """The non-Grok automatic pin a refusal installs. A Grok or family-unknown default is never
    installed: the managed caller must refuse to start rather than run an unfenced route."""
    default = work.default
    if default is None or default.family is Family.GROK:
        return None
    return default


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
    outcome TEXT NOT NULL DEFAULT 'active'
)"""
_INDEX = "CREATE INDEX IF NOT EXISTS idx_quota_admissions_session ON quota_admissions(session_id)"


class StoreDown(RuntimeError):
    """The admission store could not be read or written."""


class RouteRefused(ValueError):
    """Managed work cannot resolve a route that preserves its admission."""


def require_route(admitted: Admitted) -> Route:
    if admitted.route is None:
        raise RouteRefused(f"Quota routing refused ({admitted.reason}): no classified non-Grok default")
    return admitted.route


class ForeignOwner(RuntimeError):
    """Another logical execution already owns this session id."""


@dataclass(frozen=True, slots=True)
class Admitted:
    route: Optional[Route]
    reason: str
    execution_id: Optional[str]
    reused: bool = False


def admission_key(surface: Surface, key: Sequence[str], home: Optional[Path] = None) -> str:
    from hermes_constants import get_hermes_home
    owner = [str((home or get_hermes_home()).resolve()), surface.value, *[str(part) for part in key]]
    return json.dumps(owner, separators=(",", ":"))


def _row_route(row: Mapping[str, Any]) -> Route:
    return Route(Family(row["family"]), row["provider"], row["model"], Lane(row["lane"]))


def _lineage_ids(db: Any, session_id: str) -> list[str]:
    ids = [session_id]
    try:
        ids.extend(db.lineage.lineage(session_id) or ())
    except Exception as exc:
        raise StoreDown(f"compression lineage unreadable: {exc}") from exc
    return list(dict.fromkeys(ids))


def lookup(db: Any, key: str, session_id: Optional[str], *, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """The live record for ``key``. A record past 24h is abandoned and ignored. A session id (or its
    compression lineage) already bound to another key raises ``ForeignOwner``."""
    if db is None:
        raise StoreDown("no state store")
    now = time.time() if now is None else now

    def _read(conn):
        conn.execute(_DDL)
        conn.execute(_INDEX)
        conn.execute("UPDATE quota_admissions SET outcome='abandoned' WHERE outcome='active' AND decided_at < ?",
                     (now - ABANDON_AFTER.total_seconds(),))
        row = conn.execute("SELECT * FROM quota_admissions WHERE admission_key=?", (key,)).fetchone()
        return dict(row) if row is not None else None

    try:
        row = db.state_meta.transaction(_read)
    except Exception as exc:
        raise StoreDown(str(exc)) from exc
    if session_id:
        for sid in _lineage_ids(db, session_id):
            try:
                other = db.state_meta.read(lambda cur, sid=sid: cur.execute(
                    "SELECT admission_key FROM quota_admissions WHERE session_id=? "
                    "AND outcome='active' AND admission_key<>?", (sid, key)).fetchone())
            except Exception as exc:
                raise StoreDown(str(exc)) from exc
            if other is not None:
                raise ForeignOwner(f"session {sid} is owned by {other[0]}")
    if row is None or row["outcome"] != "active":
        return None
    return row


def record(db: Any, key: str, surface: Surface, session_id: str, route: Route, reason: str,
           decision: Optional[GrokDecision] = None, reading: Optional[QuotaReading] = None, *,
           route_write: Any = None) -> str:
    """Create-if-absent the active record, together with ``route_write(conn)`` in one transaction:
    a failed route write leaves no active record. Returns the execution id the row carries."""
    if db is None:
        raise StoreDown("no state store")
    execution_id = "hx_" + uuid.uuid4().hex

    def _write(conn):
        conn.execute(_DDL)
        conn.execute(_INDEX)
        existing = conn.execute("SELECT execution_id, outcome FROM quota_admissions WHERE admission_key=?",
                                (key,)).fetchone()
        if existing is not None and existing[1] == "active":
            if route_write is not None:
                route_write(conn)
            return existing[0]
        conn.execute(
            "INSERT OR REPLACE INTO quota_admissions (admission_key, surface, session_id, family, provider, model, "
            "lane, reason, decided_at, reading_observed_at, reset_at, execution_id, outcome) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'active')",
            (key, surface.value, session_id, route.family.value, route.provider, route.model, route.lane.value,
             reason, time.time(), reading.observed.isoformat() if reading else None,
             reading.reset.isoformat() if reading else None, execution_id))
        if route_write is not None:
            route_write(conn)
        return execution_id

    try:
        return db.state_meta.transaction(_write)
    except Exception as exc:
        raise StoreDown(str(exc)) from exc


def end(db: Any, key: str, outcome: str = "ended") -> None:
    if db is None:
        return
    try:
        db.state_meta.transaction(lambda conn: conn.execute(
            "UPDATE quota_admissions SET outcome=? WHERE admission_key=? AND outcome='active'", (outcome, key)))
    except Exception:
        logger.warning("quota admission %s could not be marked %s", key, outcome, exc_info=True)


def admit(work: Work, config: Mapping[str, Any], db: Any, read_state: Any) -> Admitted:
    """Resolve one logical execution's automatic pin. Replays reuse the durable record (no re-roll);
    otherwise ``pick_route`` decides on a fresh ``read_state(store_ok)`` and a refusal installs the
    fenced default. Never raises for quota or store reasons: those refuse Grok."""
    if not enabled(config) or work.explicit_pin or work.role not in ELIGIBLE_ROLES:
        return Admitted(None, "unmanaged", None)
    if not work.key or not work.session_id:
        return Admitted(fenced_default(work), "no_execution_identity", None)
    key = admission_key(work.surface, work.key)
    store_ok = True
    try:
        row = lookup(db, key, work.session_id)
    except ForeignOwner as exc:
        logger.warning("quota admission collision for %s: %s", key, exc)
        return Admitted(fenced_default(work), "foreign_owner", None)
    except StoreDown as exc:
        logger.warning("quota admission store unavailable for %s: %s", key, exc)
        row, store_ok = None, False
    if row is not None:
        return Admitted(_row_route(row), "replayed", row["execution_id"], reused=True)
    state = read_state(store_ok)
    pick = _pick(work.surface, work, config, state)
    route = pick.route or fenced_default(work)
    logger.info("quota admission %s surface=%s role=%s reason=%s family=%s", key, work.surface.value, work.role,
                pick.reason, route.family.value if route else None)
    if route is None:
        return Admitted(None, pick.reason, None)
    if not store_ok:
        # A non-Grok default needs no record to be safe; Grok never runs without one.
        return Admitted(route, pick.reason, None)
    reading = state.readings[-1] if state.readings else None
    try:
        execution_id = record(db, key, work.surface, work.session_id, route, pick.reason, pick.decision, reading)
    except StoreDown as exc:
        logger.warning("quota admission %s not recorded (%s); refusing Grok", key, exc)
        return Admitted(fenced_default(work), "store_down", None)
    return Admitted(route, pick.reason, execution_id)


# ── quota observation (burn state + shared run.lock) ─────────────────────────────────────────────

@contextmanager
def _shared_lock(path: Path) -> Iterator[bool]:
    try:
        import fcntl  # POSIX only: without it the burn lock cannot be shared, so Grok stays refused
    except ImportError:
        yield False
        return
    try:
        handle = open(path, "a+", encoding="utf-8")
    except OSError:
        yield False
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        yield False
        return
    try:
        yield True
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def _burn_dir(config: Mapping[str, Any]) -> Path:
    from hermes_constants import get_hermes_home
    grok = _settings(config).get("grok")
    configured = str(grok.get("state_dir") or "").strip() if isinstance(grok, Mapping) else ""
    return Path(configured).expanduser() if configured else get_hermes_home() / "state" / "quota-burn"


def _parse_time(value: Any) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.utcoffset() is not None else None


def read_quota_state(config: Mapping[str, Any], *, store_ok: bool, now: Optional[datetime] = None,
                     credentials: Any = None) -> QuotaState:
    """Read the Grok pool under the burn job's ``run.lock`` (shared). The fence holds only when the
    state file says ``writes_fenced`` and no burn record is active or pending (D6)."""
    now = now or datetime.now(UTC)
    grok = grok_route(config)
    raw = _settings(config).get("grok")
    settings: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    base = QuotaState(now=now, store_ok=store_ok, grok=grok)
    try:
        interval = timedelta(seconds=float(settings.get("poll_interval_seconds", 300)))
    except (TypeError, ValueError, OverflowError):
        return base
    if interval <= timedelta(0):
        return base
    directory = _burn_dir(config)
    with _shared_lock(directory / "run.lock") as locked:
        if not locked:
            return base
        try:
            state = json.loads((directory / "state.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return base
    pools = state.get("pools") if isinstance(state, dict) else None
    if not isinstance(pools, dict) or not isinstance(pools.get("grok"), dict):
        return base
    pool = pools["grok"]
    records = []
    for entry in pools.values():
        if not isinstance(entry, dict) or not isinstance(entries := entry.get("records", {}), dict):
            return base
        if not all(isinstance(record, dict) for record in entries.values()):
            return base
        records.extend(entries.values())
    fence_ok = state.get("writes_fenced") is True and not any(r.get("active") or r.get("pending") for r in records)
    reset = _parse_time(pool.get("samples_reset"))
    readings: list[QuotaReading] = []
    samples = pool.get("samples")
    if reset is None or not isinstance(samples, list):
        return base
    for sample in samples[-2:]:
        if not isinstance(sample, list) or len(sample) != 2 or any(type(v) not in (int, float) for v in sample):
            return base
        try:
            observed = datetime.fromtimestamp(sample[0], UTC)
        except (ValueError, OverflowError, OSError):
            return base
        readings.append(QuotaReading("grok", reset, observed, sample[1]))
    included, cooldown = _credential_state(grok, credentials)
    return QuotaState(now=now, readings=tuple(readings), interval=interval, account="grok",
                      lane_included=included, cooldown=cooldown, short_headroom=None,
                      fence_ok=fence_ok, store_ok=store_ok, grok=grok)


def _credential_state(grok: Optional[Route], credentials: Any) -> tuple[bool, bool]:
    """(included lane verified, cooldown active) for the Grok credential; unknown fails closed."""
    if grok is None or grok.lane is not Lane.INCLUDED:
        return False, True
    if credentials is not None:
        return bool(credentials[0]), bool(credentials[1])
    try:
        from agent.credential_pool import load_pool
        pool = load_pool(grok.provider)
        if not pool.has_credentials():
            return False, True
        return True, not pool.has_available(model=grok.model)
    except Exception:
        logger.debug("grok credential state unreadable", exc_info=True)
        return False, True


# ── family / lane guard ──────────────────────────────────────────────────────────────────────────

@dataclass(slots=True)
class Fence:
    """The admitted family, model and lane an agent's automatic recovery must preserve."""

    route: Route
    config: Mapping[str, Any] = field(default_factory=dict)

    def allows(self, provider: str, model: str) -> bool:
        from hermes_cli.fallback_config import same_fallback_model
        family, lane = classify(provider, model, self.config)
        return (family is self.route.family and lane is Lane.INCLUDED
                and same_fallback_model(self.route.model, str(model or "")))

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


def agent_pin(admitted: Admitted, config: Mapping[str, Any], owner_key: Sequence[str] = ()) -> Optional[AgentPin]:
    if admitted.route is None and not admitted.execution_id:
        return None
    return AgentPin(admitted.route, admitted.execution_id, dict(config), tuple(owner_key))


def pin_payload(pin: Optional[AgentPin]) -> Optional[dict[str, Any]]:
    """JSON form of a pin for a worker process (the config is the worker's own frozen snapshot)."""
    if pin is None:
        return None
    route = pin.route
    return {"route": None if route is None else {"family": route.family.value, "provider": route.provider,
                                                 "model": route.model, "lane": route.lane.value},
            "execution_id": pin.execution_id, "owner_key": list(pin.owner_key)}


def pin_from_payload(payload: Any, config: Mapping[str, Any]) -> Optional[AgentPin]:
    if not isinstance(payload, Mapping):
        return None
    raw = payload.get("route")
    route = None
    if isinstance(raw, Mapping):
        route = Route(Family(raw["family"]), raw["provider"], raw["model"], Lane(raw["lane"]))
    return AgentPin(route, payload.get("execution_id"), dict(config), tuple(payload.get("owner_key") or ()))


def install(agent: Any, pin: Optional[AgentPin]) -> None:
    """Bind the automatic pin's fence and execution id before the init fallback chain is built."""
    agent._quota_fence = Fence(pin.route, pin.config) if pin is not None and pin.route is not None else None
    agent._quota_execution_id = pin.execution_id if pin is not None else None
    agent._quota_owner_key = pin.owner_key if pin is not None else ()


def recovery_allowed(agent: Any, provider: str, model: str) -> bool:
    """Every automatic recovery path asks this before installing a client. An explicit ``/model``
    clears the fence (user override), so only automatic paths see it."""
    fence = getattr(agent, "_quota_fence", None)
    if not isinstance(fence, Fence):
        return True
    allowed = fence.allows(provider, model)
    if not allowed:
        logger.warning("quota fence refused %s/%s for a %s session", provider, model, fence.route.family.value)
    return allowed


def clear_fence(agent: Any) -> None:
    agent._quota_fence = None


def with_execution_id(agent: Any, kwargs: dict) -> dict:
    """Add the execution id header; ``prompt_cache_key`` and the body are untouched."""
    execution_id = getattr(agent, "_quota_execution_id", None)
    if not isinstance(execution_id, str) or not execution_id:
        return kwargs
    headers = {k: v for k, v in (kwargs.get("extra_headers") or {}).items() if k.lower() != EXECUTION_HEADER.lower()}
    return {**kwargs, "extra_headers": {**headers, EXECUTION_HEADER: execution_id}}
