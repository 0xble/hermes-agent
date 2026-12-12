"""Prove an event loop keeps serving while a slowed call waits, by progress rather than wall time.

A loop-stall test slows a storage choke point and asserts the owner loop keeps running. Measured as
tick lag against a wall-clock bound, that check fails on a loaded runner (a 20 ms tick can land
hundreds of ms late with nothing blocked) and can also miss a real stall: a gap only counts once the
ticker runs again, and the test may cancel it first. ``LoopProgressProbe`` decides by what happened:

- A slowed call made ON the loop's thread stops the loop by construction, since the loop cannot run
  while its own thread waits. It is recorded at once, however fast the call would have been.
- A slowed call made off the loop holds its worker thread until the loop has run ``turns`` callbacks
  the call scheduled, so the loop provably kept serving while the call was outstanding. A loop that
  cannot run them within ``patience`` (blocked behind the call, say waiting on its result or a lock it
  holds) is recorded too.

No maximum tick lag is asserted: each callback the call schedules only has to run within ``patience``,
which bounds how long a genuinely blocked loop is waited for. Ordinary scheduling delays on a loaded
runner are expected to fit well inside it. A runner descheduled for longer than ``patience`` is
indistinguishable from a blocked loop.
"""
from __future__ import annotations

import asyncio
import threading
import traceback


class LoopProgressProbe:
    def __init__(self, loop: asyncio.AbstractEventLoop | None = None, *, turns: int = 3, patience: float = 15.0):
        self.loop = loop or asyncio.get_running_loop()
        self.turns = turns
        self.patience = patience
        self.stalls: list[str] = []
        self.proven = 0  # slowed calls that waited off the loop while it kept running

    def hold(self, what: str) -> None:
        """Call from inside the slowed call, on whatever thread runs it."""
        if self.stalls:
            return  # already failing: one blocked loop must not cost ``patience`` per later call
        try:
            on_loop = asyncio.get_running_loop() is self.loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            stack = ''.join(traceback.format_stack(limit=14)[:-1])
            self.stalls.append(f'{what} ran on the event-loop thread:\n{stack}')
            return
        for _ in range(self.turns):
            ran = threading.Event()
            try:
                self.loop.call_soon_threadsafe(ran.set)
            except RuntimeError:
                # Closed under the call: unmeasured, so it cannot count as kept serving.
                self.stalls.append(f'{what} ran after the event loop closed')
                return
            if not ran.wait(self.patience):
                self.stalls.append(f'the event loop made no progress for {self.patience:.0f}s while {what} waited')
                return
        self.proven += 1

    def slow_writes(self, monkeypatch, what: str) -> None:
        """From now on, hold every ``StoreHolder`` write, the storage choke point used by the gateway."""
        from persistence.sqlite._holder import StoreHolder
        real = StoreHolder._execute_write

        def held(db, *args, **kwargs):
            self.hold(what)
            return real(db, *args, **kwargs)
        monkeypatch.setattr(StoreHolder, '_execute_write', held)

    async def measured(self, what: str, timeout: float = 30.0) -> None:
        """Wait until a slowed call has proved or failed progress (call from a coroutine on ``loop``)."""
        from tests.waiting import async_wait_until
        await async_wait_until(lambda: self.proven or self.stalls, timeout=timeout, what=f'{what} to be measured')

    def assert_kept_serving(self, what: str) -> None:
        """No slowed call stopped the loop, and at least one ran (else the probe proved nothing)."""
        assert not self.stalls, f'the owner loop stalled behind {what}:\n' + '\n'.join(self.stalls)
        assert self.proven, f'no slowed call ran during {what}: the probe measured nothing'
