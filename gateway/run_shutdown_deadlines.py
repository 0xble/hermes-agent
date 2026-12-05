"""Short post-interrupt bounds shared by restart and signal shutdown."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time

from agent.async_utils import consume_detached_task_result

logger = logging.getLogger("gateway.run")


class ShutdownStoreDeadlineExceeded(TimeoutError):
    """A queued shutdown write reached the store too late to start."""


def shutdown_store_budget(ctx) -> float:
    from gateway.run_runtime import STOP_TAIL_RESERVE_SECONDS

    return max(0.0, ctx.deadline - time.monotonic() - STOP_TAIL_RESERVE_SECONDS)


async def wait_for_shutdown_store_phase(ctx, phase, operation, *, limit=1.0):
    """Budget optional routing I/O from the shutdown deadline, not from the final teardown slice."""
    remaining = min(limit, shutdown_store_budget(ctx))
    if remaining > 0:
        deadline = time.monotonic() + remaining
        task = asyncio.create_task(operation(deadline))
        done = set()
        try:
            done, _ = await asyncio.wait({task}, timeout=remaining)
            if task in done:
                try:
                    result = task.result()
                except ShutdownStoreDeadlineExceeded:
                    pass  # The worker observed the deadline before the event-loop timer did.
                except (OSError, sqlite3.Error):
                    ctx.store_recovery_owed = True
                    logger.warning("Shutdown phase: %s failed at +%.2fs; leaving recovery to startup",
                                   phase, ctx.elapsed(), exc_info=True)
                    return None
                else:
                    logger.info("Shutdown phase: %s done at +%.2fs", phase, ctx.elapsed())
                    return result
        finally:
            if task not in done:
                task.cancel()
                task.add_done_callback(consume_detached_task_result)
    ctx.store_recovery_owed = True
    logger.warning("Shutdown phase: %s exceeded its budget at +%.2fs; leaving recovery to startup",
                   phase, ctx.elapsed())
    return None


def bounded_stop_requested(runner) -> bool:
    # The unplanned-signal flag controls revival, not stop latency: operator
    # SIGTERM/SIGINT deliberately leave it false but still race the supervisor.
    return bool(runner._restart_requested or getattr(runner, "_stop_requested_by_signal", False)
                or getattr(runner, "_signal_initiated_shutdown", False))


class GatewayShutdownDeadlinesMixin:
    def _restart_shutdown_bound(self) -> float:
        """Keep restart/signal post-interrupt cleanup within a short process-exit bound."""
        launchd_budget = getattr(self, "_launchd_exit_timeout_s", None)
        if isinstance(launchd_budget, (int, float)) and launchd_budget > 0:
            return max(1.0, min(3.0, float(launchd_budget) - 1.0))
        return 3.0

    def _restart_agent_finalize_bound(self, bound: float) -> float:
        """Reserve the final restart slice for adapter/token teardown."""
        return max(0.1, bound - min(1.0, max(0.5, bound / 3.0)))
