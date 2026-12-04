"""When ``tool_search`` may skip the hosted connector search.

The hosted search is a network call on every ``tool_search``. Two cases make it pure cost:

* The account has no connected hosted app. The count is read from the connector list, kept per
  profile for ``CONNECTED_TTL_SECONDS``, and dropped whenever ``manage_connections`` runs or an
  app finishes connecting, so a fresh connection is searched on the next call.
* The gateway just failed. After an ``unreachable`` result the search is skipped for
  ``BREAKER_COOLDOWN_SECONDS``; the first call after that tries again.

Everything here is best effort: a failed count read means "unknown", and unknown never skips.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from hermes_constants import get_hermes_home, hermes_home_key

logger = logging.getLogger(__name__)

CONNECTED_TTL_SECONDS = 300.0
BREAKER_COOLDOWN_SECONDS = 300.0
COUNT_READ_TIMEOUT_SECONDS = 5.0

NONE_CONNECTED = "none_connected"
BREAKER_OPEN = "breaker_open"


@dataclass
class _ProfileState:
    connected: Optional[int] = None
    counted_at: float = 0.0
    opened_at: Optional[float] = None


_states: dict[str, _ProfileState] = {}
_lock = threading.Lock()


def _state() -> _ProfileState:
    key = hermes_home_key(get_hermes_home())
    with _lock:
        return _states.setdefault(key, _ProfileState())


def _count_is_fresh(state: _ProfileState, now: float) -> bool:
    return state.connected is not None and now - state.counted_at < CONNECTED_TTL_SECONDS


def skip_reason() -> Optional[str]:
    """Why to skip the hosted search now, without any network: ``NONE_CONNECTED``,
    ``BREAKER_OPEN``, or None to search."""
    state, now = _state(), time.monotonic()
    with _lock:
        if _count_is_fresh(state, now) and state.connected == 0:
            return NONE_CONNECTED
        if state.opened_at is not None and now - state.opened_at < BREAKER_COOLDOWN_SECONDS:
            return BREAKER_OPEN
    return None


def needs_count() -> bool:
    state = _state()
    with _lock:
        return not _count_is_fresh(state, time.monotonic())


def read_connected_count(call: Optional[Any] = None) -> Optional[int]:
    """Read and remember how many hosted apps are connected; None when it cannot be known.
    Never creates an identity: with none yet, or connectors off, it reads nothing."""
    from tools.connectors.gateway.config import connectors_available, guest_identity_pending
    from tools.connectors.gateway.errors import ToolGatewayError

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
    return note_connector_rows(rows)


def note_connector_rows(rows: Iterable[Any]) -> int:
    """Remember the connected count from a connector list read anywhere in this profile."""
    count = sum(1 for row in rows if isinstance(row, dict) and row.get("connected"))
    state = _state()
    with _lock:
        state.connected, state.counted_at = count, time.monotonic()
    return count


def forget_connected_count() -> None:
    """A connection may have changed: the next search reads the count again."""
    state = _state()
    with _lock:
        state.connected = None


def record_search_outcome(failure: Optional[str]) -> None:
    """Open the breaker on an unreachable gateway; any other outcome closes it."""
    from tools.connectors.gateway.bridge import UNREACHABLE

    state = _state()
    with _lock:
        state.opened_at = time.monotonic() if failure == UNREACHABLE else None


def reset() -> None:
    """Forget every profile's count and breaker (tests)."""
    with _lock:
        _states.clear()
