"""Send out of process when the live adapter could not deliver.

The delivery facade resolves the timeout at call time. Its reconnect module
owns handoff to the delivery ledger after both lanes fail.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import logging
from typing import TYPE_CHECKING, Any, Optional

from gateway.session_context import mask_session_context

if TYPE_CHECKING:
    from cron.scheduler_delivery import _TargetDelivery

logger = logging.getLogger("cron.scheduler")

@mask_session_context()
def _standalone_send(
    t: _TargetDelivery, content: str, media_files: list, *, copy_block: bool = False) -> tuple[Any, Optional[str]]:
    """Run the standalone sender for one target: ``(result, None)`` or ``(None, error)`` (already
    logged — WARNING for a shutdown race, ERROR with traceback otherwise). A timeout also sets
    ``t.standalone_in_flight``: the dispatch shield keeps a timed-out send un-cancelled, so the
    payload may STILL be delivered and the caller must not queue it for redelivery (a replay
    would duplicate it)."""
    from gateway.outbound.send import _send_to_platform
    job = t.job
    shutdown_msg = f"delivery to {t.where} skipped — interpreter is shutting down"

    send_timeout = _script._media_scaled_timeout(base_timeout := _delivery._get_standalone_send_timeout(), media_files)

    async def _send():
        # The bound lives inside the coroutine: the running-loop fallback below closes ``coro``
        # unstarted, and a wait_for wrapper created out here would be left never awaited.
        # notify: the live lane's metadata["notify"] (cron.delivery.notify), so a brief rings either way.
        return await asyncio.wait_for(_send_to_platform(
            t.platform, t.pconfig, t.chat_id, content, thread_id=t.thread_id,
            media_files=media_files, notify=t.notify_delivery, force_document=t.force_document,
            args={"copy_block": True} if copy_block else None),
            timeout=send_timeout)

    def _warned(msg: str) -> tuple[None, str]:
        logger.warning("Job '%s': %s", job["id"], msg)
        return None, msg

    def _failed(e) -> tuple[None, str]:
        msg = f"delivery to {t.where} failed: {e}"
        logger.error("Job '%s': %s", job["id"], msg, exc_info=e)
        # An exception escaping the sender says nothing about what already went out, unless it
        # proves the request never left.
        from gateway.platforms._shared import request_never_left
        t.standalone_in_flight = t.standalone_in_flight or not request_never_left(e)
        return None, msg

    def _in_flight(seconds: float) -> tuple[None, str]:
        # The send may still complete on the gateway loop (the dispatch shield keeps an in-flight
        # send un-cancelled); the run is released instead of waiting on it unbounded (#115469).
        msg = (f"standalone send to {t.where} timed out after {seconds:g}s "
               "(the send may still be in flight)")
        logger.error("Job '%s': %s", job["id"], msg)
        t.standalone_in_flight = True
        return None, msg

    # Interpreter finalizing (SIGTERM/restart/OOM): asyncio.run and a fresh ThreadPoolExecutor both
    # raise "cannot schedule new futures after interpreter shutdown" — warn, not ERROR traceback.
    if _sched._interpreter_shutting_down():
        return _warned(shutdown_msg)
    # The live lane failed closed on an empty payload; standalone senders don't (Telegram returns
    # success=True for empty content WITHOUT an API call) — a phantom delivery would result.
    if not content.strip() and not media_files:
        return _warned(f"standalone send skipped (empty text and no media) for {t.where}")
    coro = _send()
    try:
        return asyncio.run(coro), None
    except TimeoutError:
        return _in_flight(send_timeout)
    except RuntimeError as run_err:
        # asyncio.run() refuses inside a running loop; close the unstarted coro, retry in a thread.
        coro.close()
        if _sched._interpreter_shutting_down(run_err):
            return _warned(shutdown_msg)
        # The fallback can itself raise (SMTP, result timeout); catch it or remaining targets skip.
        try:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                # A fresh thread does NOT inherit the profile ContextVars (home override + secret
                # scope); run in the active context or the sender reads the default bot token.
                return pool.submit(contextvars.copy_context().run, asyncio.run, _send()).result(
                    timeout=30 + send_timeout - base_timeout), None
            finally:
                pool.shutdown(wait=False)
        except Exception as e:
            if _sched._interpreter_shutting_down(e):
                return _warned(shutdown_msg)
            # A result timeout leaves the pooled thread's send running: same in-flight ambiguity.
            if isinstance(e, TimeoutError):
                return _in_flight(30 + send_timeout - base_timeout)
            logger.error("Job '%s': delivery to %s failed: %s", job["id"], t.where, e, exc_info=True)
            return _failed(e)
    except Exception as e:
        logger.error("Job '%s': delivery to %s failed: %s", job["id"], t.where, e, exc_info=True)
        return _failed(e)


# Late-bound (see module docstring): the facade imports this module, so these load after it.
from cron import scheduler as _sched
from cron import scheduler_delivery as _delivery
from cron import scheduler_script as _script
