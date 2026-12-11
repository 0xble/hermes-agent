"""When ``tool_search`` may skip the hosted connector search.

The hosted search is a network call on every ``tool_search``. Two cases make it pure cost:

* The account has no connected hosted app. The count is read from the connector list, kept per
  profile for ``CONNECTED_TTL_SECONDS``, and dropped whenever ``manage_connections`` runs or an
  app finishes connecting, so a fresh connection is searched on the next call.
* The gateway just failed. After an ``unreachable`` result the search is skipped for
  ``BREAKER_COOLDOWN_SECONDS``; the first call after that tries again.

A zero count older than the TTL but younger than ``STALE_ZERO_MAX_SECONDS`` still skips while
``tool_search`` refreshes it in the background, so the expiry never costs a hosted round trip.

The count and breaker live in ``<profile>/cache/connectors/search_gate.json`` as well as in
memory. Every Hermes process of the profile (gateway, Kanban workers, subagents) reads the same
file, picks up another process's change on its next call, and so starts warm instead of paying
the hosted search to learn what the profile already knows.

Everything here is best effort: a failed count read means "unknown", and unknown never skips.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from hermes_constants import get_hermes_home, hermes_home_key

logger = logging.getLogger(__name__)

CONNECTED_TTL_SECONDS = 300.0
STALE_ZERO_MAX_SECONDS = 3600.0
BREAKER_COOLDOWN_SECONDS = 300.0
COUNT_READ_TIMEOUT_SECONDS = 5.0

NONE_CONNECTED = "none_connected"
BREAKER_OPEN = "breaker_open"


@dataclass
class _ProfileState:
    connected: Optional[int] = None
    counted_at: float = 0.0
    opened_at: Optional[float] = None
    generation: int = 0
    count_read_inflight: bool = False
    search_serial: int = 0
    latest_search: Optional[int] = None
    timed_out_search: Optional[int] = None
    path: Optional[Path] = None
    disk_mtime: Optional[int] = None


_states: dict[str, _ProfileState] = {}
_lock = threading.Lock()


def _state_path(home: Path) -> Path:
    return home / "cache" / "connectors" / "search_gate.json"


def _state() -> _ProfileState:
    home = get_hermes_home()
    key = hermes_home_key(home)
    with _lock:
        state = _states.get(key)
        if state is None:
            state = _states[key] = _ProfileState(path=_state_path(Path(home)))
        _load_if_changed(state)
        return state


def _mono_from_wall(wall: Any) -> Optional[float]:
    """A persisted wall-clock stamp as monotonic time; None when it is missing or implausible.

    A non-numeric, non-finite or future stamp (a clock stepped backward, a hand-edited file)
    would read as a negative age and hold the skip open forever, so it counts as unknown.
    """
    if isinstance(wall, bool) or not isinstance(wall, (int, float)) or not math.isfinite(wall):
        return None
    age = time.time() - wall
    return time.monotonic() - age if age >= 0 else None


def _wall_from_mono(mono: Optional[float]) -> Optional[float]:
    return None if mono is None else time.time() - (time.monotonic() - mono)


def _load_if_changed(state: _ProfileState) -> None:
    """Adopt the profile's shared state when another process changed it. Caller holds ``_lock``."""
    assert state.path is not None
    try:
        mtime = state.path.stat().st_mtime_ns
    except OSError:
        return
    if mtime == state.disk_mtime:
        return
    state.disk_mtime = mtime
    try:
        data = json.loads(state.path.read_text(encoding="utf-8-sig"))
        connected = data.get("connected")
        counted_at = _mono_from_wall(data.get("counted_at")) if connected is not None else None
        opened_at = _mono_from_wall(data.get("opened_at"))
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.debug("tool_search gate state unreadable at %s: %s", state.path, exc)
        return
    # Another process's write supersedes anything this process had in flight.
    state.generation += 1
    # A count without a plausible timestamp is unknown, never a count taken at monotonic 0.
    if isinstance(connected, int) and counted_at is not None:
        state.connected, state.counted_at = connected, counted_at
    else:
        state.connected, state.counted_at = None, 0.0
    state.opened_at = opened_at


def _save(state: _ProfileState) -> None:
    """Share this process's view with the profile's other processes. Caller holds ``_lock``."""
    assert state.path is not None
    data = {"connected": state.connected,
            "counted_at": _wall_from_mono(state.counted_at) if state.connected is not None else None,
            "opened_at": _wall_from_mono(state.opened_at)}
    tmp = state.path.with_name(f".{state.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        state.path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, state.path)
        state.disk_mtime = state.path.stat().st_mtime_ns
    except OSError as exc:
        logger.debug("tool_search gate state not saved to %s: %s", state.path, exc)
        try:
            tmp.unlink()
        except OSError:
            pass


def _count_is_fresh(state: _ProfileState, now: float) -> bool:
    return state.connected is not None and now - state.counted_at < CONNECTED_TTL_SECONDS


def skip_reason() -> Optional[str]:
    """Why to skip the hosted search now, without any network: ``NONE_CONNECTED``,
    ``BREAKER_OPEN``, or None to search. A zero count past its TTL still skips; the caller
    refreshes it in the background when ``needs_count()`` says so."""
    state, now = _state(), time.monotonic()
    with _lock:
        if state.connected == 0 and now - state.counted_at < STALE_ZERO_MAX_SECONDS:
            return NONE_CONNECTED
        if state.opened_at is not None and now - state.opened_at < BREAKER_COOLDOWN_SECONDS:
            return BREAKER_OPEN
    return None


def needs_count() -> bool:
    state = _state()
    with _lock:
        return not _count_is_fresh(state, time.monotonic())


def begin_search() -> tuple[int, int]:
    """Return a token for a hosted search attempt in this profile.

    The token prevents a late worker from changing breaker state after a newer
    search or a connection-state invalidation has superseded it.
    """
    state = _state()
    with _lock:
        state.search_serial += 1
        state.latest_search = state.search_serial
        state.timed_out_search = None
        return state.generation, state.search_serial


def read_connected_count(call: Optional[Any] = None) -> Optional[int]:
    """Read and remember how many hosted apps are connected; None when it cannot be known.
    Never creates an identity: with none yet, or connectors off, it reads nothing."""
    from tools.connectors.gateway.config import connectors_available, guest_identity_pending
    from tools.connectors.gateway.errors import ToolGatewayError

    state = _state()
    with _lock:
        if _count_is_fresh(state, time.monotonic()):
            return state.connected
        if state.count_read_inflight:
            return None
        state.count_read_inflight = True
        generation = state.generation

    try:
        if not connectors_available() or guest_identity_pending():
            return None
        from tools.connectors.gateway.client import ConnectorClient

        rows = ConnectorClient(call=call).list_connectors(timeout=COUNT_READ_TIMEOUT_SECONDS)
    except ToolGatewayError as exc:
        logger.debug("connected-app count for tool_search failed: %s", exc)
        return None
    except Exception:
        # Best-effort boundary: an unknown count only means "search", so log and carry on.
        logger.warning("connected-app count for tool_search failed unexpectedly", exc_info=True)
        return None
    finally:
        _finish_count_read()
    count = sum(1 for row in rows if isinstance(row, dict) and row.get("connected"))
    with _lock:
        # A status read or connection action may have invalidated this request
        # while the gateway was in flight. Never publish its older snapshot.
        if state.generation == generation:
            state.connected, state.counted_at = count, time.monotonic()
            _save(state)
    return count


def _finish_count_read() -> None:
    state = _state()
    with _lock:
        state.count_read_inflight = False


def note_connector_rows(rows: Iterable[Any], *, invalidate: bool = True) -> int:
    """Remember the connected count from a connector list read anywhere in this profile.

    A direct count read is the observation belonging to the current search and
    must not invalidate that search's token. Status reads, which may race a
    worker that started earlier, keep the default invalidation behavior.
    """
    count = sum(1 for row in rows if isinstance(row, dict) and row.get("connected"))
    state = _state()
    with _lock:
        if invalidate:
            state.generation += 1
        state.connected, state.counted_at = count, time.monotonic()
        if invalidate:
            state.opened_at = None
        _save(state)
    return count


def forget_connected_count() -> None:
    """A connection may have changed: the next search reads the count again."""
    state = _state()
    with _lock:
        state.generation += 1
        state.connected = None
        state.counted_at = 0.0
        # A completed manage_connections action is a fresh gateway signal. Do
        # not hide a newly connected app behind an older breaker window.
        state.opened_at = None
        _save(state)


def record_search_outcome(failure: Optional[str], token: Optional[tuple[int, int]] = None) -> None:
    """Open the breaker on an unreachable gateway; any other outcome closes it."""
    from tools.connectors.gateway.bridge import UNREACHABLE

    state = _state()
    with _lock:
        if token is not None:
            generation, serial = token
            if (generation != state.generation or serial != state.latest_search or
                    serial == state.timed_out_search):
                return
        opened_at = time.monotonic() if failure == UNREACHABLE else None
        if opened_at is None and state.opened_at is None:
            return
        state.opened_at = opened_at
        _save(state)


def record_search_timeout(token: tuple[int, int]) -> None:
    """Open the breaker and mark a timed-out attempt immutable against late results."""
    state = _state()
    with _lock:
        generation, serial = token
        if generation != state.generation or serial != state.latest_search:
            return
        state.timed_out_search = serial
        state.opened_at = time.monotonic()
        _save(state)


def reset() -> None:
    """Forget every profile's count and breaker, in memory and in the current profile's file (tests)."""
    with _lock:
        _states.clear()
    try:
        _state_path(Path(get_hermes_home())).unlink()
    except OSError:
        pass
