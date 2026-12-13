"""Run one housekeeping chore without letting it stop, or silently stall, the housekeeping loop."""

from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

SLOW_CHORE_WARN_SECONDS = 30.0
HOUSEKEEPING_THREAD_NAME = "gateway-housekeeping"


def run_chore(label: str, fn, *args, **kwargs) -> None:
    """Run one housekeeping chore; failures log at debug (a persistent failure such as a broken
    import after a partial update would otherwise warn every tick forever) and never stop the loop."""
    started = time.monotonic()
    try:
        fn(*args, **kwargs)
    except Exception as exc:
        logger.debug("%s error: %s", label, exc, exc_info=True)
    finally:
        # The tick also drains queued cron results, so a chore that holds it delays every delivery.
        # A chore on its own worker thread (state.db maintenance, spillover scan) delays nothing.
        if (elapsed := time.monotonic() - started) > SLOW_CHORE_WARN_SECONDS:
            if threading.current_thread().name == HOUSEKEEPING_THREAD_NAME:
                logger.warning("Housekeeping chore %r held the tick for %.0fs; queued deliveries waited behind it",
                               label, elapsed)
            else:
                logger.info("Background housekeeping chore %r ran for %.0fs", label, elapsed)
