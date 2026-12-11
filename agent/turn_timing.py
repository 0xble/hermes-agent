"""Per-turn wall-clock marks and lock waits, emitted by the gateway as one line per turn.

The gateway binds a :class:`TurnTiming` to the turn's context when the agent starts; the
executor and tool threads inherit it through ``copy_context``. Marks and waits are kept in
memory only, so instrumented code never writes to disk. A mark records the first time a
phase is reached (later API calls or a delegated child's calls do not move it), and each
wait is charged to the segment that began with the most recent mark.
"""

from __future__ import annotations

import contextvars
import threading
import time
from dataclasses import dataclass, field
from typing import Any

_current: contextvars.ContextVar[TurnTiming | None] = contextvars.ContextVar(
    "hermes_turn_timing", default=None)


@dataclass
class TurnTiming:
    origin: float  # wall clock of the inbound receipt; marks are offsets from it
    marks: dict[str, float] = field(default_factory=dict)
    waits: dict[str, float] = field(default_factory=dict)
    segment: str = "received"
    emitted: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def mark(self, name: str, at: float | None = None) -> None:
        with self._lock:
            if name not in self.marks:
                self.marks[name] = round((time.time() if at is None else at) - self.origin, 3)
                self.segment = name

    def add_wait(self, kind: str, seconds: float) -> None:
        with self._lock:
            key = f"{self.segment}.{kind}"
            self.waits[key] = round(self.waits.get(key, 0.0) + seconds, 3)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            marks, waits = dict(self.marks), dict(self.waits)
        out: dict[str, Any] = {"marks": marks, "waits": waits}
        start, dispatch = marks.get("agent_start"), marks.get("api_dispatch")
        ready, ack = marks.get("response_ready"), marks.get("final_delivery")
        if start is not None and dispatch is not None:
            out["startup_s"] = round(dispatch - start, 3)
        if ready is not None and ack is not None:
            out["delivery_s"] = round(ack - ready, 3)
        return out


def bind(timing: TurnTiming | None) -> None:
    _current.set(timing)


def current() -> TurnTiming | None:
    return _current.get()


def mark(name: str) -> None:
    timing = _current.get()
    if timing is not None:
        timing.mark(name)


def add_wait(kind: str, seconds: float) -> None:
    """Charge a measured block (a lock or barrier wait) to the bound turn, if any."""
    if seconds > 0.0005:
        timing = _current.get()
        if timing is not None:
            timing.add_wait(kind, seconds)


__all__ = ["TurnTiming", "add_wait", "bind", "current", "mark"]
