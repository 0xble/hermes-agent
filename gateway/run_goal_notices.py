"""Classify and deliver goal status messages without holding up a turn."""

import asyncio
import logging
from contextlib import suppress
from typing import Any, Optional

from hermes_cli.goal_notices import HIDDEN, notice_level

from gateway.platforms.base import OUTBOUND_FINAL, OUTBOUND_NOTICE


logger = logging.getLogger("gateway.run")
# The retry runs as a tracked background task so post-delivery callbacks and the next turn do not
# wait on Telegram's flood window. The shared short-wait helper owns the 15s budget and 0.5s slack;
# this attempt cap bounds additional traffic when Telegram keeps extending the penalty.
_GOAL_NOTICE_MAX_ATTEMPTS = 3
# Goal card kinds that mean the goal stopped making progress. Hidden ones wake the session.
_STALL_KINDS = frozenset({"blocked", "paused", "failed"})


def _goal_notice_kind(message: str) -> str:
    """Stable warning label for the user-visible goal state a notice represents."""
    text = str(message or "")
    lowered = text.lower()
    if text.startswith("⚠ Goal judge unavailable"):
        return "failed"
    if text.startswith("⏳"):
        return "parked"
    if text.startswith("↻"):
        return "continuing"
    if text.startswith("✓"):
        return "achieved"
    if text.startswith("✗"):
        return "failed"
    if text.startswith("▶"):
        return "resumed"
    if text.startswith("⏸"):
        return "blocked" if "blocked" in lowered else "paused"
    if "blocked" in lowered:
        return "blocked"
    return "status"


def _goal_notice_outbound_class(message: str, notice_kind: Optional[str] = None) -> str:
    """Protect outcomes/control receipts, not routine automatic status chatter.

    Infer the actual outcome before a caller hint: an idle lifetime-ceiling pause
    arrives on the same wait-age path as a routine recheck. Retries use this same
    classification after the first send's context exits.
    """
    kind = _goal_notice_kind(message)
    if kind == "status":
        kind = notice_kind or kind
    return OUTBOUND_FINAL if kind in {"achieved", "blocked", "paused", "failed", "resumed"} else OUTBOUND_NOTICE


class GatewayGoalNoticeMixin:
    def _goal_notice_adapter(self, source: Any):
        adapter = self._delivery_adapter_for(source)
        if not adapter:
            logger.debug("goal continuation: no adapter for %s", getattr(source, "platform", None))
        return adapter

    def _log_goal_status_notice_failure(
        self, message: str, error: Any, attempts: int, *, notice_kind: Optional[str] = None,
    ) -> None:
        logger.warning(
            "goal continuation: status send failed notice_kind=%s attempts=%d: %s",
            notice_kind or _goal_notice_kind(message), attempts, error or "unknown error",
        )

    def _track_goal_notice_retry(self, task: asyncio.Task) -> None:
        retain = getattr(self, "_retain_background_task", None)
        if callable(retain):
            retain(task)
            return
        tasks = getattr(self, "_background_tasks", None)
        if not isinstance(tasks, set):
            tasks = self._background_tasks = set()
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _hidden_card(self, source: Any, message: str, section: str, stall: Optional[bool]) -> None:
        """A card ``<section>.notices`` keeps out of chat. Under ``hidden``, a stall card durably
        wakes the session (hermes_cli/lifecycle_wakes.py) so a stuck goal or loop never goes
        silent. Other hidden cards only log: the goal or loop row keeps the outcome."""
        if stall is None:
            stall = _goal_notice_kind(message) in _STALL_KINDS
        if not stall or notice_level(section) != HIDDEN:
            logger.info("%s card hidden: %s", section, message)
            return
        session_key = None
        with suppress(Exception):
            session_key = self._session_key_for_source(source)
        store = getattr(self, "session_store", None)
        if not session_key or store is None:
            logger.warning("%s stall card hidden with no session to wake: %s", section, message)
            return

        def record() -> bool:
            from hermes_cli import lifecycle_wakes
            entry = store.lookup_by_session_key(session_key)
            if entry is None:
                return False
            return lifecycle_wakes.record_stall(session_key=session_key, session_id=entry.session_id,
                                                section=section, message=str(message))

        try:
            queued = await self._run_in_executor_with_context(record)
        except Exception:
            logger.warning("%s stall card wake could not be recorded: %s", section, message, exc_info=True)
            return
        logger.info("%s stall card hidden; %s: %s", section,
                    "session wake queued" if queued else "already woke recently", message)

    async def _retry_goal_status_notice(
        self, source: Any, message: str, metadata: Any, wait: float, already_waited: float,
        attempts: int, notice_kind: Optional[str] = None, *, section: str = "goals",
    ) -> None:
        from gateway.delivery_ledger import short_flood_wait

        error: Any = "retry attempts exhausted"
        while attempts < _GOAL_NOTICE_MAX_ATTEMPTS:
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                logger.warning(
                    "goal continuation: status retry cancelled notice_kind=%s attempts=%d",
                    notice_kind or _goal_notice_kind(message), attempts,
                )
                raise
            if notice_level(section) != "all":
                return
            adapter = self._goal_notice_adapter(source)
            if not adapter:
                self._log_goal_status_notice_failure(
                    message, "delivery adapter unavailable", attempts, notice_kind=notice_kind,
                )
                return
            try:
                from gateway.platforms.base import outbound_class
                # The retry task runs after the first send's class context exited.
                with outbound_class(_goal_notice_outbound_class(message, notice_kind)):
                    result = await adapter.send(source.chat_id, message, metadata=metadata)
            except Exception as exc:
                error = exc
                result = None
            else:
                if result is None or getattr(result, "success", True):
                    return
                error = getattr(result, "error", "unknown error")
            attempts += 1
            next_wait = short_flood_wait(error, already_waited)
            if next_wait is None:
                self._log_goal_status_notice_failure(
                    message, error, attempts, notice_kind=notice_kind,
                )
                return
            already_waited += next_wait
            wait = next_wait

        self._log_goal_status_notice_failure(message, error, attempts, notice_kind=notice_kind)
