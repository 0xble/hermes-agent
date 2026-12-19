"""Async-delegation ledger calls from the gateway loop, run on a worker thread (#146507).

Split out of ``gateway/run_notifications.py``. Every ledger op opens ``state.db`` under the module
``_DB_LOCK`` and waits out the store's busy timeout and write retries, so on the event loop a busy
``state.db`` freezes every adapter heartbeat. Ops run on a daemon pool that keeps each caller's context, so the profile
scope that picked this ledger's ``state.db`` follows the hop, and an op wedged behind a held SQLite
lock (#160366) cannot hold process exit open (the ledger already survives a crash mid-op: leases
expire).

While the process runs, a cancelled caller never leaves a row claimed (a claim still stuck at exit
expires with its lease). A claim hands its cleanup to the worker that makes it:
whenever the claim lands, a cancelled caller's row is deferred (refunding the attempt: nothing was
delivered). A settle on the way out of a cancel is waited for at most ``CANCEL_LAND_TIMEOUT_S`` and
then finishes on the pool. Shutdown counts every op still on the pool through :func:`quiesce` and
keeps ``state.db`` open while one runs.
"""

from __future__ import annotations

import asyncio
import contextvars
from agent.memory_provider import spawn_context_thread
import logging
import threading
from typing import Any, Callable, Iterable, Optional, TypeVar

from agent.daemon_pool import DaemonThreadPoolExecutor
from gateway.run_shutdown import _log_suppressed

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.run")

Settle = Callable[[str, str, str], None]

_POOL = DaemonThreadPoolExecutor(max_workers=4, thread_name_prefix="delegation-ledger")
# One thread for the best-effort orphan sweep, which runs one at a time.
_SWEEP_POOL = DaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="orphan-sweep")
_inflight = 0
_inflight_changed = threading.Condition()

# How long a cancelled caller waits for its in-flight settle before leaving it to finish alone.
CANCEL_LAND_TIMEOUT_S = 5.0
# How long a watcher tick waits for the orphan sweep or the batch in delivery before draining on.
WATCHER_WAIT_S = 1.0


def _op_done(_future: Any = None) -> None:
    global _inflight
    with _inflight_changed:
        _inflight -= 1
        _inflight_changed.notify_all()


def _submit_op(fn: Callable[[], Any], pool: DaemonThreadPoolExecutor = _POOL):
    """Run ``fn`` on a ledger pool in the caller's context; the concurrent future. :func:`quiesce`
    counts it from submission until the future is done, which includes a cancel before it ran."""
    global _inflight
    with _inflight_changed:
        _inflight += 1
    try:
        future = pool.submit(fn)
    except BaseException:
        _op_done()
        raise
    future.add_done_callback(_op_done)
    return future


def _submit(fn: Callable[[], Any]) -> asyncio.Future:
    return asyncio.wrap_future(_submit_op(fn))


def quiesce(timeout: float) -> int:
    """Wait up to ``timeout`` seconds for every submitted ledger op (claims, settles, late defers,
    the orphan sweep) to return; the number still running. Shutdown calls this before it closes
    ``state.db``: these ops write through the profile's shared store writer."""
    with _inflight_changed:
        _inflight_changed.wait_for(lambda: _inflight == 0, timeout=max(0.0, timeout))
        return _inflight


async def _landed(future: asyncio.Future) -> None:
    """Wait for a settle the caller was cancelled out of, for at most ``CANCEL_LAND_TIMEOUT_S``."""
    try:
        await asyncio.wait_for(asyncio.shield(future), CANCEL_LAND_TIMEOUT_S)
    except TimeoutError:
        logger.warning("Ledger settle still running %.0fs after its caller was cancelled; not waiting for it",
                       CANCEL_LAND_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    # health: allow BLE001 -- the cancelled caller is already unwinding; the failure is logged at DEBUG
    except Exception:
        logger.debug("Ledger settle failed after its caller was cancelled", exc_info=True)


async def settle_claims(settle: Settle, ops: Iterable[tuple[str, str, str]]) -> None:
    """Run ``settle(kind, delegation_id, claim_id)`` for every op in one worker hop."""
    ops = [op for op in ops if op[2]]
    if not ops:
        return
    future = _submit(lambda: [settle(*op) for op in ops])
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        # Settling on the way out of a cancel (a finally after a stuck claim): wait only as long as a
        # cancelled caller would, once; the settle keeps running on the pool if it is stuck behind a lock.
        await _landed(future)
        return
    try:
        await asyncio.shield(future)
    except asyncio.CancelledError:
        await _landed(future)
        raise


async def claim(settle: Settle, fn: Callable[[], Optional[str]], delegation_id: str) -> Optional[str]:
    """Run one ledger claim off the loop: ``fn`` returns the claim id it holds, or None. A cancel while
    it runs re-raises at once and leaves the claim to its worker, which defers it when it lands."""
    late = _LateClaim(settle, delegation_id)
    future = _submit(lambda: late.landed(fn()))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        late.give_up()
        raise


class _LateClaim:
    """Hands a claim whose caller was cancelled to the worker that makes it: whichever of ``landed``
    and ``give_up`` runs second defers the row, exactly once, in the caller's profile scope."""

    def __init__(self, settle: Settle, delegation_id: str):
        self._settle, self._delegation_id = settle, delegation_id
        self._lock = threading.Lock()
        self._claim_id: Optional[str] = None
        self._landed = self._gave_up = self._deferred = False

    def landed(self, claim_id: Optional[str]) -> Optional[str]:
        """Called on the worker thread with the claim's result; defers it if the caller gave up."""
        with self._lock:
            self._claim_id, self._landed = claim_id, True
            defer = self._take()
        if defer:
            self._settle("defer", self._delegation_id, claim_id or "")
        return claim_id

    def give_up(self) -> None:
        """Called on the loop when the caller is cancelled; defers a claim that already landed."""
        with self._lock:
            self._gave_up = True
            defer = self._take()
        if defer:
            _submit_op(lambda: self._settle("defer", self._delegation_id, self._claim_id or ""))

    def _take(self) -> bool:
        if self._landed and self._gave_up and self._claim_id and not self._deferred:
            self._deferred = True
            return True
        return False


# Watcher-side delivery, moved here with the off-loop ledger calls they drive.


async def claim_async_delegation_siblings(runner, deliverable) -> Optional[list[tuple[dict, str, str]]]:
    """Claim each sibling row this runner can take, as ``(evt, text, claim_id)``. A ledger error
    (``database is locked``) or a cancel defers the rows already claimed; an error returns None so
    the group retries."""
    from agent.subagents import background as async_delegation
    claimed: list[tuple[dict, str, str]] = []
    complete = False
    try:
        for evt, synth_text in deliverable:
            claim_id = await claim(
                runner._settle_durable_claim,
                lambda evt=evt: async_delegation.claim_event_delivery(evt, f"gateway-batch:{id(runner)}"),
                str(evt.get("delegation_id") or ""),
            )
            # None: another consumer owns this row, so it never enters our text (no double-inject).
            if claim_id is not None:
                claimed.append((evt, synth_text, claim_id))
        complete = True
    # health: allow BLE001 -- ledger boundary: defer the claims already taken and retry the group
    except Exception:
        logger.warning("Could not claim an async-completion sibling; deferring the group", exc_info=True)
    finally:
        if not complete:
            await settle_claims(runner._settle_durable_claim, [
                ("defer", str(evt.get("delegation_id") or ""), claim_id) for evt, _text, claim_id in claimed])
    return claimed if complete else None


async def run_orphan_sweep(runner, monotonic: Callable[[], float]) -> None:
    """One best-effort orphan sweep on the sweep pool's daemon thread (a stuck sweep must not hold
    ``asyncio.run()`` open at shutdown); ``monotonic`` is the watcher's clock, so the next sweep's
    interval is measured on the same clock as the check that schedules it."""
    try:
        await asyncio.wrap_future(_submit_op(runner._sweep_orphaned_completion_ledgers, _SWEEP_POOL))
        drive = getattr(runner, "_drive_delegation_retries", None)
        if drive is not None:
            await drive()
    finally:
        runner._orphan_sweep_finished_at = monotonic()  # Leave time to drain before the next sweep.


def start_async_delivery(runner, async_events: list[dict], _pr, monotonic: Callable[[], float]) -> asyncio.Task:
    """Deliver a batch drained with ``awaiting.take_ready`` on a new task; its holds end when the task does."""
    # Publish before yielding: a ready restart poll must see this batch even before its task starts.
    runner._async_notices_in_delivery = async_events
    batch = list(async_events)
    task = asyncio.create_task(deliver_async_events(runner, async_events, _pr, monotonic))

    def finished(_task: asyncio.Task) -> None:  # also runs for a batch cancelled before entry
        from agent.completion_notices.awaiting import release
        async_events.clear()
        release(batch)
    task.add_done_callback(finished)
    return task


async def deliver_async_events(runner, async_events: list[dict], _pr, monotonic: Callable[[], float]) -> None:
    """Group one drained batch of async completions by route and deliver each group; ``monotonic``
    is the watcher's clock, the one the retry backoff was stamped with."""
    groups: dict[tuple[str, ...], list[dict]] = {}
    with _log_suppressed(logging.DEBUG, "Async delegation delivery error: %s"):
        auto_resume = []
        for evt in async_events:
            if evt.get("type") == "delegation_auto_resume":
                auto_resume.append(evt)
                continue
            runner._enrich_async_delegation_routing(evt)
            groups.setdefault(runner._event_route_key(evt, runner._ASYNC_GROUP_KEY_FIELDS), []).append(evt)
        await deliver_async_delegation_groups(runner, groups, _pr, monotonic)
        for evt in auto_resume:
            try:
                if await runner._deliver_auto_resume_notice(evt) is False:
                    _pr.completion_queue.put(evt)
            except Exception:
                _pr.completion_queue.put(evt)
                logger.debug("Boot auto-resume notice error", exc_info=True)


async def deliver_async_delegation_groups(runner, groups: dict, _pr, monotonic: Callable[[], float]) -> None:
    """Deliver each route group as one turn; a refused or failed group goes back on the queue."""
    from agent.subagents.background import is_interim_delegation_event
    sweep = getattr(runner, "_orphan_sweep_task", None)
    for group in groups.values():
        # Requeue durable groups without spending a retry while the sweep may hold the ledger lock.
        wait_for_sweep = sweep is not None and not sweep.done() and any(
            evt.get("delegation_id") and not is_interim_delegation_event(evt) for evt in group
        )
        if wait_for_sweep or any(evt.get("_watch_next_retry_at", 0) > monotonic() for evt in group):
            for evt in group:
                _pr.completion_queue.put(evt)
            continue
        try:
            delivered = await runner._enqueue_async_delegation_group(group)
            if delivered is False:
                runner._back_off_refused_completions(group)
                for evt in group:
                    _pr.completion_queue.put(evt)
        except Exception as e:
            for evt in group:
                _pr.completion_queue.put(evt)
            logger.error("Async delegation injection error: %s", e, exc_info=True)


_T = TypeVar("_T")


class _PartialClaimsError(RuntimeError):
    """A batch claim failed after taking some claims; ``claimed`` is what ``claim_off_loop`` refunds."""

    def __init__(self, cause: BaseException, claimed: list) -> None:
        super().__init__(str(cause))
        self.claimed = claimed
        self.__cause__ = cause

# kind -> (agent.subagents.background function, failure log).
_DURABLE_CLAIM_OPS = {
    "drop": ("drop_completion_delivery", "Could not drop durable completion claim"),
    "release": ("release_completion_delivery", "Could not release durable completion claim"),
    "defer": ("defer_completion_delivery", "Could not defer unadmitted completion claim"),
    "complete": ("complete_completion_delivery", "Could not acknowledge durable completion claim"),
}


def settle_durable_claim(kind: str, delegation_id: str, claim_id: str) -> bool:
    """Report whether one durable transition succeeded. Blocking: never call on the loop."""
    fn_name, fail_msg = _DURABLE_CLAIM_OPS[kind]
    try:
        import agent.subagents.background as _ad
        return getattr(_ad, fn_name)(delegation_id, claim_id)
    except Exception:
        logger.log(logging.WARNING if kind == "complete" else logging.DEBUG, fail_msg, exc_info=True)
        return False


async def settle_durable_claims(
    operations: Iterable[tuple[str, str, str]],
    settle: Callable[[str, str, str], bool | None] = settle_durable_claim,
    *,
    on_settled: Callable[[], None] | None = None, tracked: bool = False,
) -> bool:
    """Settle ``(kind, delegation_id, claim_id)`` claims in ONE worker-thread hop.

    The copied context ensures the caller's profile scope still selects the ledger. One hop keeps a
    batch whole: the worker future is shielded so cancellation of the awaiting task cannot cancel a
    queued settle before the thread starts, and the thread finishes every settle regardless.
    Operations without a claim id are skipped. False reports an unsettled transition; legacy
    custom settlers returning None retain their successful no-result contract.

    ``on_settled`` runs exactly once, after every settle has actually finished (or raised): in the
    worker thread itself, so neither cancellation of the awaiting task nor loop teardown can run it
    early or skip it. It runs inline when nothing needs settling. If the default executor is gone,
    the batch settles on a dedicated thread and the callback follows it there; when no worker can
    start at all nothing settled, so the callback does not run and the error propagates.
    """
    pending = [op for op in operations if op[2]]

    def _finish() -> None:
        if on_settled is not None:
            try:
                on_settled()
            except Exception:
                logger.warning("Durable claim settle callback failed", exc_info=True)

    if not pending:
        _finish()
        return True

    def _settle_all() -> bool:
        settled = True
        try:
            for kind, delegation_id, claim_id in pending:
                if settle(kind, delegation_id, claim_id) is False:
                    settled = False
        finally:
            _finish()
        return settled

    loop = asyncio.get_running_loop()
    settle_ctx = contextvars.copy_context()
    try:
        future = _submit(_settle_all) if tracked else loop.run_in_executor(None, settle_ctx.run, _settle_all)
    except RuntimeError:
        # The default executor is gone (loop teardown). Settle on a dedicated non-daemon thread so
        # the claims are still durably settled; ``on_settled`` runs there only after they are. If
        # even that thread cannot start, nothing settled, so the callback must not run either.
        spawn_context_thread(
            settle_ctx.run, args=(_settle_all,), name="completion-claim-settle", daemon=False,
        ).start()
        return True  # Handed off whole; a failed transition still logs from the dedicated thread.
    if tracked and (task := asyncio.current_task()) and task.cancelling():
        await _landed(future)
        return bool(future.done() and not future.cancelled() and future.result())
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        if tracked:
            await _landed(future)
        raise


async def claim_off_loop(claim: Callable[[], _T], release: Callable[[_T], None], *, tracked: bool = False) -> _T:
    """Run blocking ``claim()`` in a worker thread and return its result.

    The thread cannot be cancelled. If the awaiting task is cancelled first, the claim can still
    succeed with nobody left to record it, stranding its lease until expiry. Refund abandoned
    results off-loop in the copied context, even after the loop or default executor shuts down.
    ``CancelledError`` still propagates to the caller.
    """
    loop = asyncio.get_running_loop()
    claim_ctx = contextvars.copy_context()
    release_ctx = claim_ctx.copy()
    lock = threading.Lock()
    abandoned = False
    handed_over: list[_T] = []

    def _release_abandoned(result: _T) -> None:
        try:
            release_ctx.run(release, result)
        except Exception:
            logger.warning("Could not refund abandoned durable claim", exc_info=True)

    def _claim_and_handoff() -> _T:
        try:
            result = claim()  # A failed claim has nothing to release...
        except _PartialClaimsError as exc:
            # ...unless it failed partway through a batch: refund the claims already taken, here in
            # the worker, so neither the caller's cancellation nor loop teardown can strand them.
            if exc.claimed:
                _release_abandoned(exc.claimed)
            raise
        with lock:
            if not abandoned:
                handed_over.append(result)
                return result
        _release_abandoned(result)  # No loop callback or executor submission during teardown.
        return result

    future = _submit(_claim_and_handoff) if tracked else loop.run_in_executor(None, claim_ctx.run, _claim_and_handoff)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        with lock:
            abandoned = True
        if handed_over:
            # The worker finished before cancellation, but its result was never consumed.
            if tracked:
                _submit_op(lambda: _release_abandoned(handed_over[0]))
            else:
                threading.Thread(
                    target=_release_abandoned, args=(handed_over[0],), daemon=False,
                ).start()
        raise


async def claim_siblings_off_loop(entries, consumer: str, *, tracked: bool = False) -> list:
    """Claim each ``(evt, text)`` sibling in one worker-thread hop -> ``[(evt, text, claim_id|None)]``.
    If the awaiting task is cancelled mid-claim, every claim taken is deferred (no attempt spent)."""
    from agent.subagents.background import claim_event_delivery, defer_completion_delivery

    def _claim() -> list:
        claimed = []
        try:
            for evt, text in entries:
                claimed.append((evt, text, claim_event_delivery(evt, consumer)))
            return claimed
        except BaseException as exc:
            # Let claim_off_loop refund every claim taken before the later claim failed.
            raise _PartialClaimsError(exc, claimed) from exc

    def _defer(claimed) -> None:
        for evt, _text, claim_id in claimed:
            if claim_id:
                defer_completion_delivery(str(evt.get("delegation_id") or ""), claim_id)

    return await claim_off_loop(_claim, _defer, tracked=tracked)
