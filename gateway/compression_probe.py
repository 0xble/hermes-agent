"""Bounded fail-closed handling of unreadable compression-lock state.

``GatewayRunner._session_has_compression_in_flight`` treats a lock-state read error as a held lock,
so a follow-up never starts against a parent session that compression may be rotating (#56391).
Unbounded, a persistent state.db error stalls the session silently: the compression-deferred ingress
wait re-probes every 0.1 s and never proceeds. This module bounds it per failure episode.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from time import monotonic

from persistence.sqlite.conversation._store.compression import COMPRESSION_LOCK_TTL_SECONDS

logger = logging.getLogger("gateway.run")

# A bounded-stall trade, not a safety proof: the lease refresher keeps a live compression's lock
# beyond one TTL, so proceeding after this long can still start a follow-up against a rotating
# parent. Past one lease TTL of continuous unreadable state, that risk is preferred to an
# indefinite silent stall.
UNREADABLE_LOCK_HOLD_S = COMPRESSION_LOCK_TTL_SECONDS
# Failures further apart than this are separate episodes. The ingress wait re-probes every 0.1 s, so
# a continuous outage never has a gap this long, while a single-shot caller's old error cannot shorten
# the fail-closed window of an unrelated later one.
EPISODE_GAP_S = 30.0


@dataclass
class _Episode:
    first: float
    last: float
    gave_up: bool = False


class UnreadableLockEpisodes:
    """Per-session record of consecutive lock-state read failures."""

    def __init__(self) -> None:
        self._episodes: dict[str, _Episode] = {}

    def failed(self, session_key: str, what: str, ident) -> bool:
        """Record a failed read; True while the session should still be treated as compressing.

        Logs once when an episode starts and once when it gives up, not once per poll."""
        now = monotonic()
        for key in [k for k, ep in self._episodes.items() if now - ep.last > EPISODE_GAP_S]:
            del self._episodes[key]
        episode = self._episodes.get(session_key)
        if episode is None:
            self._episodes[session_key] = _Episode(first=now, last=now)
            logger.warning(
                "Compression in-flight check failed while reading %s %s; treating compression as active "
                "for up to %.0fs to avoid interrupting a possible parent-session rotation",
                what, ident, UNREADABLE_LOCK_HOLD_S, exc_info=True)
            return True
        episode.last = now
        if now - episode.first < UNREADABLE_LOCK_HOLD_S:
            return True
        if not episode.gave_up:
            episode.gave_up = True
            logger.warning(
                "Compression in-flight check still failing for %s %s after %.0fs; proceeding as not "
                "compressing", what, ident, now - episode.first, exc_info=True)
        return False

    def read_ok(self, session_key: str) -> None:
        """A successful read (or a definitive answer) ends the session's episode."""
        self._episodes.pop(session_key, None)
