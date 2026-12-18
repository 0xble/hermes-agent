"""Goal/heartbeat continuation, post-turn hooks and loop-wakeup watcher methods for GatewayRunner.

Split out of ``gateway/run.py``; bound onto ``GatewayRunner`` via the MRO.
``gateway.run`` internals are imported lazily inside method bodies (import cycle),
so ``patch("gateway.run.X")`` keeps intercepting them at call time.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import functools
import logging
import time
import uuid
from contextlib import nullcontext, suppress
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Dict, Optional, cast

from gateway.config import Platform
from gateway.delivery import prime_revived_egress
from gateway.platforms.event import (
    GOAL_CONTINUATION_METADATA_KEY,
    MessageEvent,
    MessageType,
    is_goal_continuation_event,
)
from hermes_cli.goal_notices import HIDDEN, notice_level
from gateway.run_background_admission import BACKGROUND_RESERVATION_ATTR
from gateway.run_loop_acceptance import LOOP_TICK_METADATA, claim_of_identity, loop_tick_id
from gateway.run_goal_notices import _goal_notice_kind, _goal_notice_outbound_class
from gateway.run_goal_wait import pause_failed_goal, settlement_event
from gateway.session_persistence import authority_persistence
from gateway.shutdown_goal_wakes import track_goal_settlement
from gateway.run_loop_wake import GatewayLoopWakeMixin
from session_rules.automation import DEFAULT_MAX_TURNS

if TYPE_CHECKING:  # string annotations only; never imported at runtime (cycle)
    from gateway.run import GatewayRunner
    from gateway.run_turn_runner import TurnRunner

# A queued tick's admission commits right after its claim is saved; never release a claim younger than this.
_QUEUED_TICK_GRACE_SECONDS = 30.0

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.run")
_post_turn_delivered = ContextVar("gateway_post_turn_delivered", default=False)


# Parallels the CLI's "user-interrupted (Ctrl+C)": an explicit pause that user input never revives.
_GOAL_STOP_PAUSE_REASON = "user-interrupted (/stop)"

# A long loop cadence should not give a runnable but idle goal hours of priority.
_IDLE_GOAL_LOOP_GRACE_SECONDS = 15 * 60

# The retry runs as a tracked background task so post-delivery callbacks and the next turn do not
# wait on Telegram's flood window. The shared short-wait helper owns the 15s budget and 0.5s slack;
# this attempt cap bounds additional traffic when Telegram keeps extending the penalty.
_GOAL_NOTICE_MAX_ATTEMPTS = 3
# Goal card kinds that mean the goal stopped making progress. Hidden ones wake the session.
_STALL_KINDS = frozenset({"blocked", "paused", "failed"})


def _admission_row_exists(conn, *, key) -> bool:
    """Whether the (principal, request) admission committed, read in the caller's txn. The request
    id is unique per attempt, so the target (a local chat id, a compression root) is not needed."""
    return conn.execute('SELECT 1 FROM session_admissions WHERE principal_id=? AND request_id=?',
                        key).fetchone() is not None


def _human_preempted(result):
    return isinstance(result, dict) and result.get("interrupt_source") == "gateway_user_turn_preemption"


def _unstarted_goal_retry(event, result):
    from gateway.run_interrupt_cause import unstarted_shutdown
    if event is not None and is_goal_continuation_event(event) and isinstance(result, dict) and unstarted_shutdown(result):
        return (event.metadata or {}).get('gateway_internal_retry_count', 0)
    return None


def _executed_failure(result):
    return (isinstance(result, dict) and not result.get("interrupted")
            and bool(result.get("failed") or result.get("completed") is False))


def _retryable_failure(result):
    return (_executed_failure(result) and result.get("failure_retryable") is not False
            and result.get("failure_reason") not in {"context_overflow", "content_policy_blocked"})


def _goal_suspended_while_private(session_entry) -> bool:
    """A goal neither judges nor changes during a private interval and resumes untouched after it.

    The judge would send the private reply to the auxiliary goal_judge provider, and every goal
    write is withheld from state.db while private anyway.
    """
    return bool(getattr(session_entry, "incognito", False)) or session_private(
        getattr(session_entry, "session_id", None), getattr(session_entry, "session_key", None),
    )


def session_private(*identities) -> bool:
    """Suspend background work for private sessions, including an in-flight privacy switch."""
    from agent.incognito import is_registered
    from gateway.incognito import transition_pending
    return any(is_registered(identity) or transition_pending(identity) for identity in identities)


# A reply is delivered before its goal/loop bookkeeping; until that deferred pass finishes, its
# session still has a turn owner for the loop watcher and goal wakeups (not for new admissions).
POST_TURN_DELIVERY_WAIT_S = 60.0


def _pending_bookkeeping(runner) -> dict:
    pending = getattr(runner, "_pending_post_turn_bookkeeping", None)
    if pending is None:
        pending = {}
        runner._pending_post_turn_bookkeeping = pending
    return pending


def post_turn_bookkeeping_pending(runner, session_key) -> bool:
    return bool(session_key) and getattr(runner, "_pending_post_turn_bookkeeping", {}).get(session_key, 0) > 0


class GatewayGoalsMixin(GatewayLoopWakeMixin):
    """Goal/heartbeat continuation, post-turn hooks and loop-wakeup watcher methods for GatewayRunner."""

    # ── /goal — persistent cross-turn goals (Ralph-style loop) ──────────
    def _goal_max_turns_from_config(self) -> int:
        """Configured /goal turn budget. GatewayRunner.config is a GatewayConfig dataclass, so the
        top-level ``goals`` block is only reachable via hermes_cli.config.load_config()."""
        try:
            goals_cfg = (
                (self.config or {}).get("goals", {})
                if isinstance(self.config, dict)
                else getattr(self.config, "goals", {}) or {}
            )
            if not goals_cfg:
                from hermes_cli.config import load_config

                goals_cfg = (load_config() or {}).get("goals") or {}
            from hermes_cli.goals import normalize_goal_max_turns

            return normalize_goal_max_turns(goals_cfg.get("max_turns", DEFAULT_MAX_TURNS))
        except Exception:
            return DEFAULT_MAX_TURNS

    def _goal_min_continuation_gap_from_config(self) -> float:
        """Configured minimum interval between autonomous goal continuations."""
        try:
            goals_cfg = (
                (self.config or {}).get("goals", {})
                if isinstance(self.config, dict)
                else getattr(self.config, "goals", {}) or {}
            )
            if not goals_cfg:
                from hermes_cli.config import load_config
                goals_cfg = (load_config() or {}).get("goals") or {}
            from hermes_cli.goals import normalize_goal_continuation_gap
            return normalize_goal_continuation_gap(goals_cfg.get("min_continuation_gap_seconds", 15 * 60))
        except Exception:
            return 15 * 60

    async def _warm_goals_session_db(self, label: str) -> None:
        """Warm the goals SessionDB cache off-loop (best-effort): a cold cache runs the state.db
        init on the loop thread and freezes the loop. The executor hop keeps the profile home
        override alive under multiplex; a failed warm-up is a bounded stall, never a crash."""
        try:
            from hermes_cli.goals.manager import _get_session_db as _warm_goals_db

            await self._run_in_executor_with_context(_warm_goals_db)
        except Exception as exc:
            logger.warning("%s: session DB warm-up failed: %s", label, exc)

    async def _session_entry_for_manager(self, event: MessageEvent, label: str):
        """Session entry for a /goal or /heartbeat manager, or None when lookup fails. Warms the
        SessionDB cache first (a cold cache drops the first write while the reply claims it was
        set). Internal events never touch activity (idle/daily reset clock)."""
        await self._warm_goals_session_db(label)
        try:
            session_entry = await self.async_session_store.get_or_create_session(
                event.source, touch_activity=not bool(getattr(event, "internal", False)),
            )
        except Exception as exc:
            logger.debug("%s: session lookup failed: %s", label, exc)
            return None
        return session_entry if getattr(session_entry, "session_id", None) else None

    async def _manager_for_event(self, event: MessageEvent, kind: str, load):
        """``(manager, session_entry)`` for *kind* ("goal"/"heartbeat"), or ``(None, None)``.
        ``load()`` imports the manager class and returns a ``session_id -> manager`` factory."""
        try:
            factory = load()
        except Exception as exc:
            logger.debug("%s manager unavailable: %s", kind, exc)
            return None, None
        session_entry = await self._session_entry_for_manager(event, f"{kind} manager")
        if session_entry is None:
            return None, None
        return await self._run_in_executor_with_context(factory, session_entry.session_id), session_entry

    async def _get_goal_manager_for_event(self, event: MessageEvent):
        """Return ``(GoalManager, session_entry)`` for this event, or ``(None, None)``."""
        def _load():
            from hermes_cli.goals import GoalManager
            max_turns = self._goal_max_turns_from_config()
            min_gap = self._goal_min_continuation_gap_from_config()
            return lambda sid: GoalManager(
                session_id=sid, default_max_turns=max_turns, min_continuation_gap_seconds=min_gap,
            )
        return await self._manager_for_event(event, "goal", _load)

    async def _get_heartbeat_manager_for_event(self, event: MessageEvent):
        """Return ``(HeartbeatManager, session_entry)`` for this event, or ``(None, None)``."""
        def _load():
            from hermes_cli.heartbeat import HeartbeatManager
            return lambda sid: HeartbeatManager(session_id=sid)
        return await self._manager_for_event(event, "heartbeat", _load)

    @staticmethod
    def _synthetic_prompt_event(
        source: Any, text: str, *, internal: bool = False, reply_expected: Optional[bool] = None,
        goal_continuation: bool = False, goal_session_id: str = "",
        goal_state: Any = None, goal_fingerprint: Optional[str] = None, goal_instance: Optional[float] = None,
    ) -> MessageEvent:
        """Build the TEXT event used to inject a goal/heartbeat/loop prompt into a session.

        The stored source's ``message_id`` is the message that registered the watch; a synthetic
        prompt is not a reply to it, so it is dropped or every progress bubble and final reply
        would quote that stale message (Telegram DM topics route anchorless via the topic id).

        ``reply_expected=False`` marks a gateway-authored wake that may end silently (a goal
        continuation on a no-change tick). A typed message absorbed into the same turn still
        restores the human contract through ``MessageEvent.absorb_reply_expected``.
        ``replace_source`` keeps the receiving-adapter provenance native admission reads.
        """
        metadata = {}
        if goal_continuation:
            from hermes_cli.session_controls import _definition_fingerprint
            # Instance fences replacement; definition edits refresh when the queue is consumed.
            fingerprint = goal_fingerprint if goal_fingerprint is not None else _definition_fingerprint(
                "goal", goal_state.to_json() if goal_state is not None else None,
            )
            metadata = {
                GOAL_CONTINUATION_METADATA_KEY: True,
                "goal_continuation_session_id": goal_session_id,
                "goal_continuation_fingerprint": fingerprint,
                "goal_continuation_instance": (
                    goal_instance if goal_instance is not None else getattr(goal_state, "created_at", None)
                ),
                "goal_continuation_created_at": time.time(),
            }
        if getattr(source, "message_id", None):
            from gateway.session_identity import replace_source
            source = replace_source(source, message_id=None)
        event = MessageEvent(
            text=text, message_type=MessageType.TEXT, source=source, internal=internal,
            reply_expected=reply_expected,
            metadata=metadata,
            inherit_channel_pin=True,
        )
        from gateway.session_synthetic import mark_synthetic
        mark_synthetic(event)
        return event

    def _register_heartbeat_watch(self, quick_key: str, source: Any, session_id: str) -> None:
        """Track the canonical route and start the restart-recoverable poller."""
        watch = getattr(self, "_heartbeat_watch", None)
        if watch is None:
            watch = self._heartbeat_watch = {}
        watch[quick_key] = (source, session_id)
        self._start_heartbeat_poller()

    def _unregister_heartbeat_watch(self, quick_key: str) -> None:
        (getattr(self, "_heartbeat_watch", None) or {}).pop(quick_key, None)

    async def _heartbeat_poll_once(self, watch: dict) -> None:
        """Wake each idle watched session once; leave busy sessions' ticks unclaimed."""
        for quick_key, (source, session_id) in list(watch.items()):
            try:
                with self._profile_scope_for_source(source):
                    await self._heartbeat_poll_watch(watch, quick_key, source, session_id)
            except Exception as exc:
                logger.debug("heartbeat poll for %s failed: %s", quick_key, exc)

    async def _heartbeat_poll_watch(self, watch, quick_key, source, session_id):
        await self._warm_goals_session_db("heartbeat poll")
        store = getattr(self, "session_store", None)
        if store is not None:
            current = store.peek_session_id(quick_key)
            if not current:
                watch.pop(quick_key, None)
                return
            session_id = current
            watch[quick_key] = (source, session_id)
        adapter = self._delivery_adapter_for(source)
        from gateway.session_local import LocalSessionAdapter
        from gateway.session_viewer_automation import viewer_driven
        local = isinstance(adapter, LocalSessionAdapter)
        # A local chat has no message handler: its owner admits the tick (``admit_heartbeat``).
        if adapter is None or not (adapter._message_handler or local):
            return
        if local and viewer_driven(adapter.authority, source.chat_id, "viewer_heartbeat"):
            return  # the classic CLI's watchdog fires it: that CLI paints only the turns it submits
        # Both lanes below answer through this adapter: warm a Relay's egress routing first.
        self._prime_revived_route(adapter, source)
        # Under an authority the tick is admitted to its FIFO. A route that has committed no human
        # input yet (only slash commands) gives that admission no provenance to borrow, and the
        # authority refuses a non-internal synthetic event too: the tick runs as an internal turn
        # there, as a /loop tick does when ``admit_route_wake`` declines.
        internal = False
        if getattr(self, 'session_authority', None) is not None:
            from gateway.run_heartbeat_acceptance import admit_heartbeat
            if await admit_heartbeat(self, adapter, source, session_id, quick_key):
                return
            if not self._revived_sender_authorized(source, "heartbeat", session_id):
                return  # an internal turn skips the inbound allowlist: re-check the saved sender
            internal = True
        if (
            self._is_session_running(quick_key)
            or quick_key in adapter._active_sessions
            or self._queue_depth(quick_key, adapter=adapter) > 0
        ):
            return  # keep missed intervals due until user work has drained
        from agent.estop import check_paused

        if check_paused("heartbeat", logger):
            return  # `hermes pause`: leave the tick unclaimed so it fires after `hermes resume`
        from hermes_cli.heartbeat import HeartbeatManager

        mgr = HeartbeatManager(session_id=session_id)
        if not mgr.has_heartbeat():
            watch.pop(quick_key, None)
            return
        prompt = mgr.due_prompt()
        if not prompt:
            return
        event = self._synthetic_prompt_event(source, prompt, internal=internal)
        event.metadata["gateway_session_key"] = quick_key
        event._heartbeat_execution_started = False
        # Provenance read by display_kind_for_event / the turn's quiet surfaces; without an
        # authority the event stays non-internal so authorization and the emergency stop still apply.
        event._heartbeat_session_id = session_id
        # A pinned route skips topic recovery: no await between the idle
        # check and adapter claim. FIFO alone never wakes an idle session.
        try:
            await adapter.handle_message(event)
        finally:
            task = getattr(adapter, "_session_tasks", {}).get(quick_key)
            if task is not None:
                from gateway.run_heartbeat_acceptance import settle_heartbeat_attempt
                task.add_done_callback(lambda done: settle_heartbeat_attempt(event, mgr))
            elif quick_key not in adapter._active_sessions:
                mgr.abandon_fire()

    def _revived_sender_authorized(self, source: Any, kind: str, session_id: str) -> bool:
        """Whether the sender who saved this heartbeat or /loop may still start turns. Its internal
        turn bypasses the inbound allowlist, so a sender the operator has since removed is re-checked
        here with the same rule an ordinary message meets; a refusal is logged once per session."""
        if self._is_user_authorized_for_source(source):
            return True
        warned = self.__dict__.setdefault("_revived_unauthorized_warned", set())
        if (kind, session_id) not in warned:
            warned.add((kind, session_id))
            logger.warning("%s for session %s not fired: its sender is no longer authorized on %s",
                           kind, session_id, getattr(getattr(source, "platform", None), "value", "?"))
        return False

    @staticmethod
    def _prime_revived_route(adapter: Any, source: Any) -> None:
        """Warm *adapter*'s per-chat egress routing (a Relay's) before a prompt revived from saved
        state (heartbeat, /loop wakeup) answers through it. Those caches fill only on live inbound,
        so after a restart the reply would leave without the chat's ``user_id`` and be declined."""
        prime_revived_egress(adapter, MessageEvent(text="", source=source))

    def _start_heartbeat_poller(self) -> None:
        """Start the single gateway-wide heartbeat poll task (idempotent)."""
        existing = getattr(self, "_heartbeat_poll_task", None)
        if existing is not None and not existing.done():
            return

        from hermes_cli.heartbeat import POLL_SECONDS

        async def _poll_loop():
            while True:
                await asyncio.sleep(POLL_SECONDS)
                from gateway.run_heartbeat_restore import restore_heartbeat_watches
                await restore_heartbeat_watches(self)
                watch = getattr(self, "_heartbeat_watch", None)
                if watch:
                    await self._heartbeat_poll_once(watch)

        try:
            task = self._heartbeat_poll_task = asyncio.create_task(_poll_loop())
            # PERMANENT once started (infinite loop) — tag it like a _spawn_supervised watcher so
            # _scale_to_zero_has_live_background_work() doesn't treat the gateway as busy forever.
            task._hermes_supervised_watcher = True  # type: ignore[attr-defined]
            _bg = getattr(self, "_background_tasks", None)
            if _bg is not None:
                _bg.add(task)
                task.add_done_callback(_bg.discard)
        except Exception:
            logger.debug("Failed to start heartbeat poller", exc_info=True)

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

    async def _send_goal_status_notice(
        self, source: Any, message: str, *, notice_kind: Optional[str] = None, section: str = "goals",
        stall: Optional[bool] = None,
    ) -> None:
        """Send a /goal or /loop status line without holding the turn open for flood recovery.

        ``section`` names the config section whose ``notices`` level gates the card. ``stall``
        says whether a hidden card must wake the session; None infers it from a goal card's kind.
        """
        if notice_level(section) != "all":
            await self._hidden_card(source, message, section, stall)
            return
        if getattr(source, "platform", None) == Platform.LOCAL:
            # The local adapter's send is a no-op (viewers read the event stream): main's TUI
            # painted the verdict from ``status.update {kind: goal}``.
            from gateway.session_authorities import active_authority
            authority = active_authority(self)
            live = authority.sessions.get(source.chat_id) if authority is not None else None
            if live is not None:
                live.event_stream.publish(
                    source.chat_id, {"kind": "goal", "text": message}, event_type="status.update",
                )
            return
        adapter = self._goal_notice_adapter(source)
        if not adapter:
            return
        metadata = None
        with suppress(Exception):
            metadata = self._thread_metadata_for_source(source)
        from agent.notice_style import notice_metadata
        metadata = notice_metadata(metadata, platform=source.platform, style=getattr(message, "notice_style", None))
        from gateway.platforms.base import outbound_class
        try:
            with outbound_class(_goal_notice_outbound_class(message, notice_kind)):
                result = await adapter.send(source.chat_id, message, metadata=metadata)
        except Exception as exc:
            error = exc
            result = None
        else:
            if result is None or getattr(result, "success", True):
                return
            error = getattr(result, "error", "unknown error")

        from gateway.delivery_ledger import short_flood_wait
        wait = short_flood_wait(error)
        if wait is None:
            self._log_goal_status_notice_failure(
                message, error, attempts=1, notice_kind=notice_kind,
            )
            return
        task = asyncio.create_task(
            self._retry_goal_status_notice(
                source, message, metadata, wait, wait, attempts=1, notice_kind=notice_kind,
                section=section,
            ),
            name=f"goal-status-retry:{notice_kind or _goal_notice_kind(message)}",
        )
        self._track_goal_notice_retry(task)

    async def _defer_goal_status_notice_after_delivery(
        self, source: Any, message: str, *, section: str = "goals", stall: Optional[bool] = None,
        run_generation: int | None = None,) -> None:
        """Send a /goal status line after the main response is delivered.

        The adapter sends the agent response after this caller returns, so for reading order use
        its one-shot post-delivery callback when available, else deliver directly (never drop).
        """
        if notice_level(section) != "all":
            await self._hidden_card(source, message, section, stall)
            return
        adapter = self._goal_notice_adapter(source)
        if not adapter:
            return

        async def _deliver() -> None:
            try:
                # Adapters invoke post-delivery callbacks after the turn's profile scope exits.
                with self._profile_scope_for_source(source):
                    await self._send_goal_status_notice(source, message, section=section)
            except Exception as exc:
                logger.warning("goal continuation: status send failed: %s", exc, exc_info=True)

        session_key = None
        with suppress(Exception):
            session_key = self._session_key_for_source(source)
        if session_key and not _post_turn_delivered.get() and hasattr(adapter, "register_post_delivery_callback"):
            try:
                # Authority-run busy follow-ups have no per-turn adapter guard. Their own
                # event's generation must win over the shared guard (or lack of one), or this
                # /goal notice turns a generated bubble-cleanup slot into a generationless one.
                generation = run_generation
                if generation is None:
                    active = getattr(adapter, "_active_sessions", {}).get(session_key)
                    generation = getattr(active, "_hermes_run_generation", None) if active is not None else None
                adapter.register_post_delivery_callback(session_key, _deliver, generation=generation)
                return
            except Exception as exc:
                logger.debug("goal continuation: post-delivery callback registration failed: %s", exc)
        await _deliver()

    async def _post_turn_manager(self, session_entry: Any, label: str, module: str, load):
        """Shared head of the post-turn hooks: ``load()`` imports the manager module and returns a
        ``session_id -> manager`` factory; None when unavailable / no session id. Warms the
        SessionDB cache first, then constructs/loads the manager off-loop too."""
        try:
            factory = load()
        except Exception as exc:
            logger.debug("%s: %s module unavailable: %s", label, module, exc)
            return None
        sid = getattr(session_entry, "session_id", None) or ""
        if not sid:
            return None
        await self._warm_goals_session_db(label)
        # The manager loads its state from state.db on construction: off the loop, in this scope.
        return await self._run_in_executor_with_context(factory, sid)

    async def _pause_goal_for_stop(
        self, session_key: str, source: Any, *, run_generation: Optional[int] = None,
    ) -> bool:
        """``/stop`` pauses the standing goal and drops its queued continuations (CLI Ctrl+C parity).

        A judge BLOCKED pause is overwritten too: an explicit stop must not be revived by the next
        user message, only by ``/goal resume``. Best-effort; a failure never breaks the stop.
        Returns True when a goal was paused by this call.
        """
        try:
            session_id = await asyncio.to_thread(
                self._lookup_session_id_under_store_lock, self.session_store, session_key)
        except Exception as exc:
            logger.debug("goal stop: session lookup failed for %s: %s", session_key, exc)
            session_id = None
        def is_current():
            return run_generation is None or self._is_session_run_current(session_key, run_generation)

        if not is_current():
            return False
        adapter = self._delivery_adapter_for(source)
        with suppress(Exception):
            self._clear_goal_pending_continuations(session_key, adapter)
        if not session_id:
            return False
        from hermes_cli.goals import GoalManager

        def _pause() -> Optional[str]:
            mgr = GoalManager(
                session_id=str(session_id),
                default_max_turns=self._goal_max_turns_from_config(),
                min_continuation_gap_seconds=self._goal_min_continuation_gap_from_config(),
            )
            if not mgr.has_goal():
                return None
            if mgr.state.status == "paused" and mgr.state.paused_reason == _GOAL_STOP_PAUSE_REASON:
                return None
            if not is_current():
                return None
            mgr.pause(reason=_GOAL_STOP_PAUSE_REASON)
            return mgr.state.goal

        with self._profile_scope_for_source(source):
            await self._warm_goals_session_db("goal stop")
            if not is_current():
                return False
            try:
                goal = await self._run_in_executor_with_context(_pause)
            except Exception as exc:
                logger.warning("goal stop: pause failed for session %s: %s", session_id, exc)
                return False
            if not goal or not is_current():
                return False
            logger.info("goal stop: paused standing goal for session %s", session_id)
            try:
                await self._send_goal_status_notice(
                    source, f"⏸ Goal paused: {goal}\nUse /goal resume to continue, or /goal clear to end it.",
                    notice_kind="paused", stall=False,  # the user's own /stop: never wake the agent
                )
            except Exception as exc:
                logger.debug("goal stop: notice failed: %s", exc)
            return True

    def _post_turn_goal_identity(self, event, *, queued=False) -> dict[str, Any]:
        """Plain-data identity of the turn whose response the post-turn goal judge evaluates."""
        if event is None:
            return {"user_turn": False, "goal_instance": None, "loop_tick": None}
        metadata = getattr(event, "metadata", None) or {}
        instance = metadata.get("goal_continuation_instance") if metadata.get(
            GOAL_CONTINUATION_METADATA_KEY) else None
        from hermes_cli.session_controls import LOOP_WAKE_METADATA_KEY
        loop_tick = None
        if metadata.get(LOOP_WAKE_METADATA_KEY):
            loop_tick = [metadata.get("loop_wakeup_instance"), metadata.get("loop_wakeup_tick")]
        else:
            # Older in-process callers stamped the same exact identity under this name. Keep the
            # compatibility path strict to a two-part tick; tick settlement still requires its identity.
            legacy_tick = metadata.get("gateway_loop_tick")
            if isinstance(legacy_tick, (list, tuple)) and len(legacy_tick) == 2:
                loop_tick = list(legacy_tick)
        wake = {key: metadata[key] for key in (
            GOAL_CONTINUATION_METADATA_KEY, "goal_continuation_session_id", "goal_continuation_instance",
            "goal_continuation_created_at", "gateway_internal_retry_count",
        ) if key in metadata} if queued and instance is not None else None
        return {**({"terminal_wake": wake} if wake else {}),
                "user_turn": self._is_user_turn_event(event),
                "received_at": getattr(event, "_received_at", None),
                "goal_instance": instance if type(instance) in (int, float) else None,
                "loop_tick": loop_tick}

    def _is_user_turn_event(self, event) -> bool:
        """An admitted turn the user sent, not a wake, continuation, heartbeat or relayed message."""
        return not (getattr(event, "internal", False)
                    or not getattr(event, "allow_gateway_control", True)
                    or getattr(event, "_heartbeat_session_id", None)
                    or self._is_goal_continuation_event(event))

    def _is_attended_turn_event(self, event) -> bool:
        """A person's turn: one they sent, or the restart auto-resume of one they started.

        The resume event is internal, so this is the human flag durable turn and restart markers
        persist; otherwise a second interruption would demote the person's turn to a machine turn.
        """
        return bool(getattr(event, "_resume_human", False)) or self._is_user_turn_event(event)

    def _quiet_turn_progress(self, event) -> bool:
        """Suppress routine activity for machine turns, not an attended turn or owed reply.

        Decided once at turn start: a person folded into a running machine turn later gets its
        final reply (``reply_expected``) but not the progress chrome the turn started without.
        """
        if event is None or getattr(event, "reply_expected", None) is True:
            return False
        return not self._is_attended_turn_event(event)

    async def _revive_blocked_goal_for_user_turn(self, session_entry, source, event) -> None:
        """Resume only after turn admission, independently of model success or delivery."""
        if not self._is_user_turn_event(event) or _goal_suspended_while_private(session_entry):
            return
        from hermes_cli.goals import GoalManager

        with self._profile_scope_for_source(source):
            await self._warm_goals_session_db("goal recovery")
            # A warm handle still takes the writer lock for metadata reads/writes.
            max_turns = self._goal_max_turns_from_config()
            min_gap = self._goal_min_continuation_gap_from_config()

            def _revive():
                mgr = GoalManager(session_entry.session_id, default_max_turns=max_turns,
                                  min_continuation_gap_seconds=min_gap)
                return mgr if mgr.resume_for_user_input() else None

            mgr = await self._run_in_executor_with_context(_revive)
            if mgr is None:
                return
            try:
                from agent.notice_style import ContextNotice
                await self._send_goal_status_notice(
                    source, ContextNotice(f"▶ Goal resumed: {mgr.state.goal}"), notice_kind="resumed",
                )
            except Exception as exc:
                logger.debug("goal recovery notice failed: %s", exc)

    async def _post_turn_goal_continuation(
        self: GatewayRunner, *, session_entry: Any, source: Any, final_response: str,
        user_initiated: bool = False, external_event: bool = False, notice_event: bool = False,
        goal_instance: Optional[float] = None,
        invalidation_epoch: Optional[int] = None,
        run_generation: int | None = None, turn_received_at: float | None = None,
    ) -> None:
        """Judge after delivery and admit the continuation behind work already admitted to the route.
        If no admission or live adapter drain can own it, hand it to the durable goal-wait watcher.
        """
        from gateway.wake import automatic_route_available

        def is_current():
            return invalidation_epoch is None or (
                self._session_invalidation_epoch(self._session_key_for_source(source))
                == invalidation_epoch)

        def _load():
            from hermes_cli.goals import GoalManager
            max_turns = self._goal_max_turns_from_config()
            min_gap = self._goal_min_continuation_gap_from_config()
            return lambda sid: GoalManager(
                session_id=sid, default_max_turns=max_turns, min_continuation_gap_seconds=min_gap,
            )

        mgr = await self._post_turn_manager(session_entry, "goal continuation", "goals", _load)
        # A goal paused waiting on the user is judged too: this reply may clear its blocker.
        if mgr is None or not mgr.judges_after_turn():
            return
        if isinstance(turn_received_at, (int, float)) and turn_received_at < mgr.state.created_at:
            return
        # A continuation turn answers the goal instance it was stamped for. If that goal was
        # replaced or cleared and re-set while the turn ran, its response is not evidence for the
        # new goal: judging it would spend the new goal's turns and verdicts on old work.
        if goal_instance is not None and getattr(mgr.state, "created_at", None) != goal_instance:
            logger.info("goal continuation: turn answered a superseded goal instance; not judged")
            return

        # Probe only eligible goals, but before judging can spend a retired topic's turns.
        if source is not None and not await automatic_route_available(self, source, idle_backoff=True):
            return

        _bg_procs, _active_deleg = None, 0
        with suppress(Exception):
            from hermes_cli.goals import count_active_delegations, gather_background_processes as _gather_bg
            # Only THIS session's processes (gateway turns register under turn_ctx.session_id):
            # subagents' pollers must not park the parent's goal.
            _bg_procs = _gather_bg(owner_task_id=getattr(session_entry, "session_id", None) or None)
            _active_deleg = count_active_delegations(getattr(session_entry, "session_id", None))

        # judge_goal() is a synchronous aux-LLM HTTP call (10-40 s; would block Discord heartbeats).
        # _run_in_executor_with_context carries the profile secret scope / aux runtime contextvars
        # without which aux credential resolution fails under multiplexing.
        turn_state = getattr(self, "_peek_session_state", lambda _key: None)(
            getattr(session_entry, "session_key", ""))
        turn_started_at = (turn_state.conversation.last_turn_started_at or None) if turn_state else None

        def judge():
            if not is_current():
                return {}
            with mgr.unless_replaced():
                return mgr.evaluate_after_turn(
                    final_response or "", user_initiated=user_initiated,
                    external_event=external_event, notice_event=notice_event,
                    turn_started_at=turn_started_at, background_processes=_bg_procs,
                    active_delegations=_active_deleg,
                )
        from gateway.session_authorities import active_authority
        from gateway.session_runtime_workers import track_mutation
        authority = active_authority(self)

        async def settle():
            decision = await self._run_in_executor_with_context(judge)
            if not is_current() or mgr.superseded is True:
                return
            msg = decision.get("message") or ""
            # Routine parked/continuing/wait-age text remains durable bookkeeping and log output, but
            # never consumes chat budget. Outcome/control notices still follow the visible path.
            if msg and source is not None:
                notice_kind = _goal_notice_kind(msg)
                if notice_kind in {"achieved", "blocked", "paused", "failed", "resumed"}:
                    await self._defer_goal_status_notice_after_delivery(
                        source, msg, run_generation=run_generation)
                else:
                    logger.info("goal continuation: routine status notice suppressed kind=%s message=%s",
                                notice_kind, msg)
            prompt = decision.get("continuation_prompt") or ""
            if not is_current() or not decision.get("should_continue") or not prompt or source is None:
                return
            runner = cast("GatewayRunner", self)
            adapter = runner._delivery_adapter_for(source)
            route = runner._session_key_for_source(source)
            owned, identity = await self._admit_goal_continuation(session_entry, source, mgr, prompt, adapter, route)
            if owned:
                return
            # No durable row and no live adapter drain owns this wake. Without a handoff the goal
            # stays active with nothing scheduled until a human types; the wait watcher retries
            # admission with its busy-session, route and once-only fences.
            from hermes_cli.goals_evaluation import hand_off_continuation_to_watcher

            def hand_off():
                committed = None
                if authority is not None and identity:
                    # The admission may have committed and lost its receipt. Its row decides, in the
                    # same transaction that would install the wait, so the wake never runs twice.
                    committed = functools.partial(_admission_row_exists, key=('automation:' + route, identity))
                return hand_off_continuation_to_watcher(
                    mgr, is_current, db=authority_persistence(authority) if authority is not None else None, committed=committed)

            try:
                await self._run_in_executor_with_context(hand_off)
            except Exception:  # health: allow BLE001 -- the store refused both owners; say so loudly
                logger.error("goal continuation: could not hand session %s to the goal watcher; "
                             "the goal stays idle until its next turn", mgr.session_id, exc_info=True)

        # The executor can commit a decision even after adapter teardown cancels its observer.
        # Drain the decision and its admission together, never race a still-running writer.
        if authority is None:
            await settle()
        else:
            await asyncio.shield(track_mutation(authority, settle()))

    async def _admit_goal_continuation(self, session_entry, source, mgr, prompt, adapter, route):
        """``(owned, identity)``: owned once a durable row, the unmanaged adapter FIFO, or a privacy
        suspension owns the wake; ``identity`` is the durable request id an admission attempt used."""
        import json
        import uuid
        from gateway.session_authorities import active_authority
        runner = cast("GatewayRunner", self)
        event = self._synthetic_prompt_event(
            source, prompt, reply_expected=False, goal_continuation=True,
            goal_session_id=mgr.session_id, goal_state=mgr.state,
        )
        authority = active_authority(self)
        managed = authority is not None or hasattr(self, "session_authority") or hasattr(self, "session_authorities")
        if not managed and source.platform != Platform.LOCAL:
            # Bookkeeping can outlive the adapter's join timeout. Check and enqueue without
            # yielding: after the drain releases this key, a slot would block the idle watcher.
            task = getattr(adapter, "_session_tasks", {}).get(route)
            if task is not None and not task.done() and not task.cancelling():
                runner._enqueue_fifo(route, event, adapter)
            return getattr(event, "_gateway_accepted", False) is True, None
        # The adapter slot would jump ahead of already durable human rows.
        from gateway.session_route_wake import admit_route_wake_receipt
        from persistence.authority.admissions import GoalContinuation
        from persistence.core.errors import AuthorityRefusal
        if _goal_suspended_while_private(session_entry):
            return True, None
        event.metadata.update(gateway_session_strict=True, gateway_session_id=mgr.session_id)
        identity = json.dumps(["goal-continuation", route, uuid.uuid4().hex], separators=(",", ":"))

        def check():
            if session_private(mgr.session_id, route):
                raise AuthorityRefusal('admission_conflict', field='incognito')

        try:
            guard = GoalContinuation(mgr.session_id, mgr.state.to_json())
            receipt = await admit_route_wake_receipt(self, adapter, source, prompt, "goal-continuation",
                                                     event=event, identity=identity,
                                                     goal_wait_factory=lambda: guard, check=check)
        except Exception:  # health: allow BLE001 -- the watcher handoff owns every refusal
            logger.warning("goal continuation: admission failed for session %s; handing to goal watcher",
                           mgr.session_id, exc_info=True)
            return False, identity
        if receipt is None:
            logger.warning("goal continuation: no durable admission for session %s; handing to goal watcher",
                           mgr.session_id)
            return False, identity
        return True, identity

    async def _defer_post_turn_hooks(
        self, *, agent_result, source, is_internal, event, session_key, generation, invalidation_epoch=None,
    ) -> None:
        """Let the durable FIFO settle and the transport answer before auxiliary bookkeeping.

        Only a delivery owner can promise to fire the callback. Direct callers
        finish inline. Invalidation fences superseded work without rejecting FIFO successors.
        """
        from gateway.session_results import execution_result
        captured = execution_result.get()
        if invalidation_epoch is None:
            invalidation_epoch = self._session_invalidation_epoch(session_key)
        # No early return on invalidation: the delivered turn's loop tick still settles; only the goal
        # continuation is fenced (it checks the epoch itself, and the hook loop skips it below).
        started = False

        async def finish(*, deferred=False):
            nonlocal started
            if started:
                return
            started = True
            token = execution_result.set(captured)
            delivered_token = _post_turn_delivered.set(True)
            try:
                with self._profile_scope_for_source(source):
                    await self._run_post_turn_hooks(
                        agent_result=agent_result, source=source, is_internal=is_internal, event=event,
                        invalidation_epoch=invalidation_epoch, existing_session_only=deferred)
            except Exception:
                logger.warning("Post-delivery goal/loop bookkeeping failed", exc_info=True)
            finally:
                _post_turn_delivered.reset(delivered_token)
                execution_result.reset(token)
                if release_wake is not None:
                    release_wake()

        release_wake = track_goal_settlement(finish, settlement_event(event))
        adapter = self._delivery_adapter_for(source)
        from gateway.platforms.base import post_delivery_owner
        owner = post_delivery_owner.get()
        register = getattr(adapter, 'register_post_delivery_callback', None)
        fifo_owned = captured is not None and captured.get('post_delivery_owned') is True
        if fifo_owned and is_goal_continuation_event(settlement_event(event)):
            from gateway.run_interrupt_cause import is_owner_shutdown_interrupt
            outcome = captured.get("terminal_result", captured.get("result"))
            if isinstance(outcome, dict) and outcome.get("interrupted") and is_owner_shutdown_interrupt(outcome):
                # Only terminal settlement can release this hook. A delivery timeout can
                # beat the shutdown requeue, which retains the original claim and budget.
                captured["on_terminal"] = finish
                return
        delivery_owned = fifo_owned or (
            owner is not None and owner[0] is adapter and owner[1] is event)
        # FIFO execution hands off an explicit owner below. Legacy adapter delivery
        # instead reads the guard's generation, which an early return may never bind.
        guard = getattr(adapter, '_active_sessions', {}).get(session_key)
        mismatched_guard = (not fifo_owned and guard is not None
                            and getattr(guard, '_hermes_run_generation', None) != generation)
        if not callable(register) or not delivery_owned or mismatched_guard:
            # Inline bookkeeping delays the reply by the judge's runtime; name why it was not deferred.
            logger.info("post-turn bookkeeping inline for %s: register=%s fifo_owned=%s owner_match=%s "
                        "mismatched_guard=%s", session_key, callable(register), fifo_owned,
                        delivery_owned and not fifo_owned, mismatched_guard)
            await finish()
            return
        delivered = asyncio.Event()
        try:
            registered = register(session_key, delivered.set, generation=generation, first=True)
        except TypeError:  # an adapter double without the ``first`` keyword
            registered = register(session_key, delivered.set, generation=generation)
        if registered is not True:
            logger.info("post-turn bookkeeping inline for %s: post-delivery callback not registered",
                        session_key)
            await finish()
            return

        async def finish_inline():
            delivered.set()
            await finish(deferred=True)

        pending = _pending_bookkeeping(self)
        pending[session_key] = pending.get(session_key, 0) + 1

        async def wait_for_delivery():
            try:
                try:
                    # The delivered signal rides the cosmetic cleanup chain, which can time out.
                    await asyncio.wait_for(delivered.wait(), POST_TURN_DELIVERY_WAIT_S)
                except TimeoutError:
                    logger.warning("post-turn bookkeeping for %s ran without a delivery signal after %.0fs",
                                   session_key, POST_TURN_DELIVERY_WAIT_S)
                await finish(deferred=True)
            finally:
                left = pending.get(session_key, 0) - 1
                if left > 0:
                    pending[session_key] = left
                else:
                    pending.pop(session_key, None)

        # Track before settlement can report idle. Only the signal callback enters
        # the cosmetic cleanup chain, never the auxiliary judge's lifetime.
        task = self._retain_background_task(asyncio.create_task(wait_for_delivery()))
        self._track_task_in(adapter._background_tasks, task)
        event._post_turn_bookkeeping_task = task
        event._post_turn_bookkeeping_fallback = finish_inline
        if captured is not None:
            from gateway.session_ingress import post_delivery_owners
            owners = post_delivery_owners(captured.get('post_delivery'))
            bookkeeping_owner = (adapter, session_key, generation)
            if bookkeeping_owner not in owners:
                owners.append(bookkeeping_owner)
            captured['post_delivery'] = owners

    async def _retry_failed_synthetic_event(
        self, event: Any, source: Any, agent_result: Any, *, invalidation_epoch: Optional[int] = None,
    ) -> bool:
        """Requeue one failed internal delivery instead of exposing failed-turn copy.

        Admission is durable, but inference can still fail after the admission is consumed. One
        retry covers provider-transient races without turning a user/lifecycle interrupt into new
        work; user events and context/safety refusals never enter this path.
        """
        if not isinstance(agent_result, dict) or event is None:
            return False
        metadata = getattr(event, "metadata", None) or {}
        if is_goal_continuation_event(event) or not getattr(event, "internal", False):
            return False  # goal retries belong to the durable watcher, never an adapter slot
        if metadata.get("gateway_internal_retry_count", 0) >= 1:
            return False
        from hermes_cli.session_controls import LOOP_WAKE_METADATA_KEY
        if metadata.get("gateway_loop_tick") or metadata.get(LOOP_WAKE_METADATA_KEY):
            return False  # loop settlement schedules the next due tick
        if not _retryable_failure(agent_result):
            return False
        try:
            key = self._session_key_for_source(source)
            if invalidation_epoch is not None:
                current_epoch = getattr(self, "_session_invalidation_epoch", lambda _key: invalidation_epoch)(key)
                if current_epoch != invalidation_epoch:
                    return False
            if getattr(self, "_user_stop_latched", lambda *_keys: False)(key):
                return False
            retry = copy.copy(event)
            retry.metadata = {**metadata, "gateway_internal_retry_count": 1}
            # A copied event must not carry the consumed transport/admission identity. Durable
            # outbox treats those stamps as deduplication keys, so issue a fresh transport id.
            for name in tuple(vars(retry)):
                if name.startswith("_outbox_"):
                    delattr(retry, name)
            retry._outbox_transport_id = uuid.uuid4().hex
            adapter = self._delivery_adapter_for(source)
            if getattr(source, "platform", None) == Platform.LOCAL:
                from gateway.session_automation import admit_route_wake
                accepted = await admit_route_wake(
                    self, adapter, source, retry.text, "internal-failure-retry",
                    metadata=retry.metadata, event=retry,
                )
                if not accepted:
                    return False
            elif adapter and key:
                from gateway.wake import automatic_event_is_current
                if not await automatic_event_is_current(self, retry):
                    return False
                self._enqueue_fifo(key, retry, adapter)
            else:
                return False
            logger.info("requeued failed internal turn for %s", key or "unknown")
            return True
        except Exception:
            logger.debug("failed internal turn requeue failed", exc_info=True)
            return False

    async def _rearm_failed_goal_continuation(
        self, *, event: Any, agent_result: Any, source: Any, session_entry: Any,
        invalidation_epoch: Optional[int] = None,
    ) -> Optional[str]:
        """Re-arm an active goal when its synthetic continuation never produced a response.

        This is deliberately before ordinary post-turn settlement: failed/empty turns do not reach
        the judge, but the continuation's durable identity still fences the mutation. A user
        preemption owns the session and its own post-turn path, so it must not be double-armed.
        """
        if event is None or not isinstance(agent_result, dict) or not is_goal_continuation_event(event):
            return None
        if _human_preempted(agent_result):
            return None
        # Gateway shutdown/watchdog/transport interrupts are retryable; only a real user
        # preemption owns the session and is excluded above. Fence on the same route key the
        # post-turn evaluator and the failed-turn retry use, and on the evaluator's turn state.
        key = self._session_key_for_source(source)
        entry_key = getattr(session_entry, "session_key", "") or ""
        if invalidation_epoch is not None and self._session_invalidation_epoch(key) != invalidation_epoch:
            return None
        if getattr(self, "_user_stop_latched", lambda *_keys: False)(key, entry_key):
            return None
        # A queued human input is the owner of the next turn. Do not install a wait behind it;
        # the human turn's normal post-turn evaluation will either continue or park the goal.
        adapter = self._delivery_adapter_for(source)
        if key and adapter and self._queue_depth(key, adapter=adapter) > 0:
            return None
        instance = self._post_turn_goal_identity(event).get("goal_instance")
        turn_state = getattr(self, "_peek_session_state", lambda _key: None)(entry_key)
        turn_started_at = (event.metadata or {}).get("goal_continuation_created_at") or (
            turn_state.conversation.last_turn_started_at if turn_state else None)
        def _rearm():
            from hermes_cli.goals import GoalManager
            mgr = GoalManager(session_entry.session_id, default_max_turns=self._goal_max_turns_from_config(),
                              min_continuation_gap_seconds=self._goal_min_continuation_gap_from_config())
            return mgr.rearm_after_empty_continuation(
                expected_instance=instance, turn_started_at=turn_started_at,
                spend_retry=_retryable_failure(agent_result),
                unstarted_retry_count=_unstarted_goal_retry(event, agent_result),
            )
        return await self._run_in_executor_with_context(_rearm)

    async def _maybe_rearm_failed_goal_continuation(
        self, *, event: Any, successful: bool, retry_scheduled: bool, exhausted_synthetic: bool,
        agent_result: Any, source: Any, session_entry: Any, invalidation_epoch: Optional[int],
    ) -> None:
        """Re-arm only a failed continuation nothing else settles: a scheduled retry owns the
        next turn, and an exhausted retry pauses the goal instead."""
        if event is None or successful or retry_scheduled or exhausted_synthetic:
            return
        try:
            await self._rearm_failed_goal_continuation(
                event=event, agent_result=agent_result, source=source,
                session_entry=session_entry, invalidation_epoch=invalidation_epoch,
            )
        except Exception:
            logger.debug("failed goal continuation re-arm", exc_info=True)

    # health: allow CC -- retry exhaustion warning/pause must remain adjacent to post-turn settlement to preserve the one-retry contract.
    async def _run_post_turn_hooks(
        self, *, agent_result: Any, source: Any, is_internal: bool, event: Any = None,
        invalidation_epoch: Optional[int] = None, existing_session_only: bool = False,
    ) -> None:
        """Run goal and loop bookkeeping after an agent turn returns."""
        from gateway.session_authorities import active_authority
        from gateway.session_viewer_automation import viewer_driven
        from gateway.platforms.base_post_delivery import turn_run_generation
        if viewer_driven(active_authority(self), getattr(source, "chat_id", None)):
            return  # the classic CLI viewer judges and continues through ``session.automation``
        opening_event = event
        event = settlement_event(event)
        if event is not None and is_goal_continuation_event(event):
            # Delivery returns text or None. The FIFO's executor, not that display value,
            # knows whether the claim ran and who owns its next attempt.
            from gateway.session_results import execution_result
            captured = execution_result.get() or {}
            outcome = captured.get("terminal_result", captured.get("result"))
            if isinstance(outcome, dict):
                if outcome.get("pre_execution_runtime_refusal"):
                    return  # defer_claimed_refusal retains the same admission and budget
                agent_result = outcome
            elif not isinstance(agent_result, dict):
                agent_result = getattr(event, "_goal_turn_outcome", agent_result)
        final_text = self._final_text_for_post_turn_hooks(agent_result, opening_event)
        from hermes_cli.goal_turn_outcome import is_successful_goal_turn
        setup_ended = getattr(event, "_setup_ended", False) is True
        successful = not setup_ended and not self._turn_failed() and is_successful_goal_turn(
            agent_result, final_text, succeeded=getattr(opening_event, "_agent_turn_succeeded", None),
        )
        if not successful:
            final_text = ""
        preempted = _human_preempted(agent_result)
        retry_scheduled = False
        if not setup_ended and not successful and not preempted:
            try:
                retry_scheduled = await self._retry_failed_synthetic_event(
                    event, source, agent_result, invalidation_epoch=invalidation_epoch,
                )
            except Exception:
                # Recovery is best-effort and must never mask goal/loop settlement.
                logger.debug("failed internal turn recovery hook failed", exc_info=True)
        non_retryable = (event is not None and is_goal_continuation_event(event)
                         and _executed_failure(agent_result) and not _retryable_failure(agent_result))
        exhausted_synthetic = (
            not setup_ended and not successful and not preempted and not retry_scheduled and event is not None
            and (getattr(event, "internal", False) or is_goal_continuation_event(event))
            and _unstarted_goal_retry(event, agent_result) is None
            and (non_retryable or (getattr(event, "metadata", None) or {}).get("gateway_internal_retry_count", 0) >= 1)
        )
        if setup_ended:
            session_entry = event._ended_setup_entry
            if session_entry is None:
                # Adapter ticks have no durable queue watcher to release their claim.
                from types import SimpleNamespace
                sid = getattr(event, "_loop_session_id", None)
                if not (is_internal and sid and loop_tick_id(event)):
                    return
                session_entry = SimpleNamespace(session_id=sid)
        else:
            try:
                if existing_session_only:
                    # Settlement can precede a stop that suspends this route. Deferred
                    # auxiliary work must not reopen it by resolving a fresh session.
                    session_entry = await self.async_session_store.lookup_by_session_key(
                        self._session_key_for_source(source))
                    if session_entry is None:
                        return
                else:
                    session_entry = await self.async_session_store.get_or_create_session(
                        source, touch_activity=not is_internal,
                    )
            except Exception as exc:
                logger.debug("post-turn session resolution failed: %s", exc)
                return
            # A failed continuation never reaches the evaluator; re-arm only this stamped goal turn.
            await self._maybe_rearm_failed_goal_continuation(
                event=event, successful=successful, retry_scheduled=retry_scheduled,
                exhausted_synthetic=exhausted_synthetic, agent_result=agent_result, source=source,
                session_entry=session_entry, invalidation_epoch=invalidation_epoch,
            )
        if exhausted_synthetic:
            from gateway.platforms.event import turn_origin_for_event
            origin = turn_origin_for_event(event)
            reason = "non-retryable goal continuation failure" if non_retryable else "synthetic turn retry exhausted"
            logger.warning("%s: session=%s origin=%s", reason, getattr(session_entry, "session_id", "unknown"), origin)
            if is_goal_continuation_event(event) and (invalidation_epoch is None or invalidation_epoch ==
                    self._session_invalidation_epoch(self._session_key_for_source(source))):
                try:
                    await asyncio.to_thread(pause_failed_goal, session_entry.session_id, event.metadata, reason)
                except Exception:
                    logger.warning("could not pause goal after synthetic turn failure", exc_info=True)
        event = opening_event
        # Failed/interrupted turns stay out of /goal. Successful empty turns still carry
        # tool evidence; an in-flight /loop tick always needs release/rescheduling.
        # The terminal turn's identity: a queued chain carries its last turn's, not the head's.
        identity = getattr(event, "_post_turn_goal_identity", None)
        if not isinstance(identity, dict):
            identity = (self._post_turn_goal_identity(event) if event is not None
                        else {"user_turn": not is_internal, "goal_instance": None, "loop_tick": None})
        # The loop tick this turn (or chain) actually ran: the latest stamped loop wake in a queued
        # chain, else the head event's own. A turn that ran no loop wake owns no tick.
        loop_tick = getattr(event, "_post_turn_loop_tick", None) or identity.get("loop_tick")
        if not loop_tick and event is not None:
            loop_tick = self._post_turn_goal_identity(event).get("loop_tick")
        hooks = [("loop completion", self._post_turn_loop_completion,
                  {"loop_tick": tuple(loop_tick) if isinstance(loop_tick, (list, tuple)) else None,
                   "loop_identity": getattr(event, "_loop_completion_identity", None),
                   # The claim this turn was admitted as: it names the tick when no ``loop_tick`` stamp did.
                   "turn_id": loop_tick_id(event)})]
        if successful:
            # Any delivery into the session is fresh evidence and pierces a goal wait: process or
            # delegation results, watcher/cron/kanban wakes, plugin injections. Only the goal's own
            # pacing wakes (continuations, /loop ticks, heartbeats) stay on the quiet ladder. The
            # markers are gateway-set metadata, never derived from message text. A completion drained
            # behind a continuation head keeps its origin on the head event.
            metadata = getattr(event, "metadata", None) or {}
            from hermes_cli.session_controls import LOOP_WAKE_METADATA_KEY
            own_pacing_wake = is_internal and event is not None and (
                self._is_goal_continuation_event(event)
                or bool(metadata.get(LOOP_WAKE_METADATA_KEY))
                or bool(getattr(event, "_heartbeat_session_id", None))
                # Restart recovery re-runs an interrupted turn; it is not new outside evidence.
                or getattr(event, "_restart_note_expected", None) is not None
                or str(getattr(event, "_outbox_admission_id", "") or "").startswith("resume:")
            )
            origin_event = (

                    metadata.get("notification_origin") in {
                        "process_registry_synthetic", "delegation_result", "cron_delivery", "relay_delivery",
                    }
                    # A continuation may inherit the head event's notification metadata when a
                    # follow-up chain is drained. It is still only the continuation anchor unless
                    # the chain explicitly reports a different terminal event identity (the
                    # completion-drained-behind-continuation case).
                    and (
                        not self._is_goal_continuation_event(event)
                        or (
                            isinstance(getattr(event, "_post_turn_goal_identity", None), dict)
                            and identity.get("goal_instance") is None
                        )
                    )

            )
            # Kanban and other category-only notices are fresh results but not the evidence a
            # process, delegation, cron or relay wait is for, so a live explicit timed wait keeps them parked.
            notice_event = (
                not origin_event
                and is_internal
                and event is not None
                and not own_pacing_wake
                and metadata.get("notification_category") in {"result", "diagnostic"}
            )
            external_event = origin_event or notice_event
            if external_event and event is not None:
                # Trusted outside evidence pierces a long loop delay once. The durable mutation is
                # idempotent and refuses to move a tick that is already in flight, so duplicate
                # delivery notifications cannot create duplicate loop ticks.
                try:
                    from hermes_cli.loops import wake_loop_for_external_event
                    await self._run_in_executor_with_context(
                        wake_loop_for_external_event, str(session_entry.session_id)
                    )
                except Exception:
                    logger.debug("external event loop wake failed", exc_info=True)
            # A queued chain is judged once, on its terminal turn's response (identity above).
            goal_kwargs = {
                "user_initiated": bool(identity.get("user_turn")), "external_event": external_event,
                "notice_event": notice_event, "turn_received_at": identity.get("received_at", getattr(event, "_received_at", None)),
            }
            # A stamped continuation turn is judged only against the goal instance it served.
            instance = identity.get("goal_instance")
            if type(instance) in (int, float):
                goal_kwargs["goal_instance"] = instance
            if invalidation_epoch is not None:
                goal_kwargs["invalidation_epoch"] = invalidation_epoch
            if not _goal_suspended_while_private(session_entry):
                hooks.insert(0, ("goal continuation", self._post_turn_goal_continuation, goal_kwargs))
        for label, hook, hook_kwargs in hooks:
            if hook == self._post_turn_goal_continuation and invalidation_epoch is not None and (
                self._session_invalidation_epoch(self._session_key_for_source(source))
                != invalidation_epoch):
                continue  # a stop/reset supersedes the goal; the delivered loop tick still settles
            try:
                # Both hooks may defer a notice into this turn's post-delivery slot: each needs
                # the turn's generation or the chained bubble cleanup loses it.
                await hook(
                    session_entry=session_entry, source=source,
                           final_response=final_text if successful else "",
                           run_generation=turn_run_generation(event),
                    **hook_kwargs,)
            except Exception as exc:
                logger.debug("%s hook failed: %s", label, exc)
        await self._publish_local_control(source, only_if_present=True)

    async def _publish_local_control(self, source: Any, *, only_if_present: bool = False) -> None:
        """A local (Desktop/Ink) session's goal or loop state just moved here: repaint its viewers' cards,
        whose loop countdown runs off the snapshot's ``next_due_at``."""
        if getattr(source, "platform", None) != Platform.LOCAL:
            return
        from gateway.session_authorities import active_authority
        from gateway.session_control_actions import publish_async
        await publish_async(active_authority(self), source.chat_id, only_if_present=only_if_present)

    @staticmethod
    def _turn_failed() -> bool:
        """Whether the owner recorded this turn's result as failed (``session_ingress`` captures it
        around ``_handle_message``; turns outside an owner capture nothing)."""
        from gateway.session_results import execution_result
        captured = execution_result.get() or {}
        result = captured.get('terminal_result', captured.get('result'))
        return isinstance(result, dict) and bool(result.get('failed'))

    @staticmethod
    def _final_text_for_post_turn_hooks(agent_result, event=None) -> str:
        """Text for /goal and /loop after a gateway turn. Streamed turns return None from
        _handle_message_with_agent (already_sent); the delivered reply is stashed on the event."""
        # Explicit model output is authoritative even when empty. Delivery normalization can
        # manufacture notices that must never become goal/loop judgment evidence.
        model_text = getattr(event, "_agent_final_response", None)
        if isinstance(model_text, str):
            return model_text
        from hermes_cli.goal_turn_outcome import model_final_response
        if isinstance(agent_result, dict) and "final_response" in agent_result:
            return model_final_response(agent_result)
        # Older callers stash only the pre-marker-stripping delivery text.
        raw = getattr(event, "_raw_final_response", None)
        if isinstance(raw, str) and raw.strip():
            return raw
        text = ""
        if isinstance(agent_result, dict):
            text = str(agent_result.get("final_response") or "")
        elif isinstance(agent_result, str):
            text = agent_result
        if text.strip():
            return text
        streamed = getattr(event, "_streamed_final_response", None)
        return streamed if isinstance(streamed, str) and streamed.strip() else text

    async def _release_unsettled_loop_tick(self, event: Any, *, ran: bool) -> None:
        """Release a stamped loop claim when an admitted wake never reaches post-turn hooks.

        The scheduler has already marked the tick in flight before handing the event to the adapter.
        Admission can still return early, for example on the active-session cap or a lease timeout.
        Those paths must roll back exactly the wake they carried, and the DB write stays in the
        executor because SessionDB is not event-loop safe.
        """
        if ran or event is None or getattr(event, "_loop_tick_settled", False):
            return
        metadata = getattr(event, "metadata", None) or {}
        from hermes_cli.session_controls import LOOP_WAKE_METADATA_KEY
        if not metadata.get(LOOP_WAKE_METADATA_KEY) or metadata.get("loop_wakeup_command"):
            return
        session_id = metadata.get("loop_wakeup_session_id")
        instance = metadata.get("loop_wakeup_instance")
        fired = metadata.get("loop_wakeup_tick")
        if not isinstance(session_id, str) or not session_id or type(instance) not in (int, float) or type(fired) is not int:
            return
        from hermes_cli.loops import LoopManager
        manager = LoopManager(session_id=session_id)
        await self._run_in_executor_with_context(
            functools.partial(manager.abandon_tick, tick=(instance, fired))
        )
        event._loop_tick_settled = True

    async def _post_turn_loop_completion(
        self, *, session_entry: Any, source: Any, final_response: str,
        loop_tick: Optional[tuple] = None, loop_identity: Optional[tuple] = None,
        run_generation: int | None = None, turn_id: str | None = None,
    ) -> None:
        """Honor explicit completion from the observed loop, or settle an exact wake tick.

        A successful final marker from any turn may finish its captured loop definition.
        Other replies only settle the exact tick they answered: the stamped *loop_tick*, or the
        in-flight claim *turn_id* names (the turn the tick was admitted as). Older unstamped callers
        retain tick-only settlement and cannot stop a replacement loop by accident.
        """
        if loop_identity is not None and loop_tick is None:
            from gateway.loop_completion import complete_loop_response
            message = await self._run_in_executor_with_context(
                complete_loop_response, session_entry.session_id, loop_identity, final_response,
            )
            if message:
                if source is not None:
                    await self._defer_goal_status_notice_after_delivery(source, message, section="loops", stall=False)
                return
        def _load():
            from hermes_cli.loops import LoopManager
            return lambda sid: LoopManager(session_id=sid)

        mgr = await self._post_turn_manager(session_entry, "loop completion", "loops", _load)
        state = mgr.state if mgr is not None else None
        if state is None or not state.awaiting_response:
            return
        if loop_tick is None:
            claim = getattr(state, "queued_turn", "")
            if not (claim and turn_id == claim):
                # Another turn (the reply a tick waited behind): only the tick's own turn completes it.
                if not claim and state.last_fired_at < getattr(self, "_gateway_started_at", 0.0):
                    # Only legacy ticks lack an identity. A named admission can still be waiting
                    # behind this unrelated turn after recovery.
                    await self._run_in_executor_with_context(mgr.abandon_tick)
                return
        # The --until judge is a sync aux-LLM call — keep it off the event loop, but carry the
        # contextvars: a bare executor hop drops the profile HERMES_HOME override and secret scope,
        # so a served secondary's tick would be written into the DEFAULT profile's state.db.
        # A stamped wake completes only the tick it carried (a stop and re-set in between means a
        # newer tick is in flight that this response never answered).
        stamp = {} if loop_tick is None else {"tick": loop_tick}  # a claim-named turn carries no stamp
        decision = await self._run_in_executor_with_context(functools.partial(mgr.complete_tick, final_response or "", **stamp))
        msg = decision.get("message") or ""
        if msg and source is not None:
            # A tick-budget pause or an unachievable stop condition stalls the loop; a finish does not.
            stall = decision.get("status") == "paused" or (
                decision.get("status") == "active" and not decision.get("stopped"))
            await self._defer_goal_status_notice_after_delivery(source, msg, section="loops", stall=stall, run_generation=run_generation)

    async def _post_command_loop_completion(self, event: Any, source: Any) -> None:
        """Settle only a command dispatch that completed without falling through to model work."""
        identity = self._loop_wake_command_identity(event)
        if identity is None:
            return
        sid, tick = identity
        current = await self._loop_wake_current_entry(sid, source)
        if current is not None:
            await self._post_turn_loop_completion(
                session_entry=current, source=source, final_response="", loop_tick=tick,
            )

    async def _migrate_compressed_loop(self, sid: str, tip: str) -> None:
        """Retry a stranded parent's migration without orphan-clearing it on failure."""
        from hermes_cli.loops import migrate_loop_to_session

        migrated = await self._run_in_executor_with_context(
            migrate_loop_to_session, sid, tip, reason="compression",
        )
        if not migrated:
            logger.warning(
                "loop wakeup: compression migration failed for %s -> %s; leaving parent row",
                sid, tip,
            )

    async def _stale_resume_pending_marker(self, key: str, entry: Any) -> tuple:
        """Return ``(owned, stale_marker)`` for idle work that would wake *key*.

        Startup auto-resume owns a fresh restart marker. Once its bounded freshness window
        expires, it will no longer schedule this session; do not let that stale marker wedge
        otherwise eligible idle work forever. The snapshot lets the caller CAS-clear it so a
        successor that refreshed the marker wins rather than being stolen by the idle ticker.
        Legacy entries without last_resume_marked_at use updated_at, matching startup recovery.
        """
        if not getattr(entry, "resume_pending", False):
            return False, None
        from gateway.run import (
            _auto_continue_freshness_window, _is_fresh_gateway_interruption,
            _resume_pending_marker_timestamp,
        )

        marker = await self.async_session_store.get_resume_pending_marker(key)
        if marker is None:
            return True, None  # marker disappeared or the session was replaced; retry on the next scan
        marked_at = _resume_pending_marker_timestamp(entry, marker)
        if _is_fresh_gateway_interruption(marked_at, window_secs=_auto_continue_freshness_window()):
            return True, None  # restart auto-resume still owns this chat
        return False, marker

    async def _clear_stale_resume_pending(self, key: str, marker: Optional[tuple], sid: str, owner: str) -> bool:
        """CAS-clear a stale marker snapshot; False when it changed or the session disappeared."""
        if marker is None:
            return True
        if not await self.async_session_store.clear_resume_pending(key, expected_marker=marker):
            return False
        logger.info("%s: stale resume_pending cleared for session %s; idle ticker owns continuation", owner, sid)
        return True

    async def _release_dropped_queued_tick(self, sid: str, state: Any, now: float) -> bool:
        """A claimed tick whose admission left the authority's queue without running (cancelled with
        ``prompt.cancel``, refused) never reaches the post-turn hook: release its claim so the loop
        fires again. Only that claim: a loop set since then keeps its own. False when the tick names
        no claim or no authority serves the scope (the caller's ownerless-tick recovery decides); True
        once the authority's store accounts for it (inside its grace, still queued, or released here)."""
        turn_id = getattr(state, "queued_turn", "")
        if not turn_id:
            return False
        from gateway.session_authorities import active_authority, admission_owner
        from gateway.session_persistence import authority_persistence
        from hermes_cli.loops import LoopManager
        authority = active_authority(self)
        if authority is None or (store := authority_persistence(authority)) is None:
            return False
        if now - state.last_fired_at <= _QUEUED_TICK_GRACE_SECONDS:
            return True

        def release():
            # The conversation's admissions, across compression and a local /new reset.
            if any(claim_of_identity(row.request_id) == turn_id
                   for row in store.admissions.list(session_id=admission_owner(authority, sid))):
                return  # still queued or running
            mgr = LoopManager(session_id=sid)
            if mgr.owns_tick(turn_id):
                mgr.abandon_tick()  # compare-and-set: a loop stopped or replaced since keeps its row

        await self._run_in_executor_with_context(release)
        return True

    def _loop_route_source(self, route: dict, profile: Optional[str]) -> tuple[Any, Optional[str]]:
        """``(source, session_key)`` a gateway-owned loop's route resolves to (source None: unroutable)."""
        fields = {"platform": route.get("platform", ""), "chat_id": route.get("chat_id", ""),
                  **{k: route.get(k, "") for k in ("chat_type", "thread_id", "user_id", "user_name")}}
        source = self._build_process_event_source({"session_key": "", **fields})
        if source is None:
            return None, None
        if profile and not getattr(source, "profile", None):
            source.profile = profile  # session key + runtime scope of the injected turn
        session_key = None
        with suppress(Exception):
            session_key = self._session_key_for_source(source)
        if session_key:
            # The chat's persisted origin when the route has one, re-pinned by ``_restored_source``
            # like every other revival path, rather than the route snapshot alone.
            source = self._build_process_event_source({"session_key": session_key, **fields}) or source
        return source, session_key

    def _orphaned_loop_source(self, sid: str, profile: Optional[str]) -> tuple[Any, Optional[str]]:
        """``(source, session_key)`` of the open chat that owns ``sid``'s route-less loop, ``(None, None)`` while
        it is not the gateway's. The routing entry's own restored origin and key are returned as they are, never
        rebuilt from route fields: a key carries more than a route does (Slack's ``scope_id``, a Discord
        auto-thread's prospective thread, a profile namespace), and a rebuilt one names a different chat.

        The classic CLI saves its ``/loop`` without a route (``GatewayLoopManager.set``) and fires it from its own
        idle hook. Once that CLI is gone (a closed terminal, a reboot) nothing fired it again: every other viewer
        showed it "due — waiting for idle" for good. The chat the routing index maps ``sid`` to owns it then, as
        ``run_heartbeat_restore`` does for heartbeats; a viewer still driving it keeps it, and a session that has
        ended (the CLI quit) keeps its loop dormant rather than waking a closed conversation.
        """
        from gateway.session_authorities import active_authority
        from gateway.session_viewer_automation import viewer_driven
        from hermes_cli.goals.manager import _get_session_db
        from persistence.core.identity import SessionId

        store = getattr(self, "session_store", None)
        entry = store.lookup_by_session_id(sid) if store is not None else None
        if entry is None or entry.suspended:
            return None, None
        if (source := self._restored_source(entry)) is None:  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            return None, None
        row = (db := _get_session_db()) and db.sessions.get(SessionId(sid))
        if row is None or row.ended_at is not None or viewer_driven(active_authority(self), source.chat_id):
            return None, None
        if profile and not getattr(source, "profile", None):
            source.profile = profile  # the injected turn's runtime scope, as ``_loop_route_source`` pins it
        return source, entry.session_key

    async def _loop_wakeup_fire_one(  # health: allow CC -- ordered wake admission combines strict pins, busy gates, claim CAS, and adapter receipt.
        self, sid: str, state: Any, now: float, warned_no_route: set, profile: Optional[str] = None,
    ) -> None:
        """Inject one due /loop wakeup into its session, applying every deferral rule.

        A persisted started tick is never replayed. Existing ownership fences first prove that
        no live, admitted, queued or restart-recovering turn owns it, then recovery skips it and
        schedules the next tick without pausing the loop.
        """
        from hermes_cli.loops import LoopManager, goal_blocks_loop_tick, self_paced_floor_seconds
        from gateway.wake import automatic_route_available

        if not state.awaiting_response and now < state.next_due_at:
            return

        session_key = None

        def _log_deferral(reason):
            # Past the guard above the loop is due (or awaiting recovery), so a skip is a starvation.
            interval = state.interval_seconds or self_paced_floor_seconds()
            logged_at = self.__dict__.setdefault("_loop_deferral_logged_at", {})
            log_key = (session_key, sid, reason)
            if now - logged_at.get(log_key, float("-inf")) >= interval:
                logged_at[log_key] = now
                logger.info("loop wakeup: session %s deferred by %s", sid, reason)

        route = state.route or {}
        routed = bool(route.get("platform") and route.get("chat_id"))
        if routed:
            # Restoring the route's saved origin reads the session store: off the loop.
            source, session_key = await asyncio.to_thread(self._loop_route_source, route, route.get("profile") or profile)
        else:  # route-less: the classic CLI's, ours only once no viewer drives it and its chat is open
            source, session_key = await self._run_in_executor_with_context(  # ty: ignore[missing-attribute]  # GatewayRunner mixin
                self._orphaned_loop_source, sid, profile)
        if source is None:
            if routed:
                _log_deferral("no source")
            return  # unroutable, or a CLI / TUI-owned loop its own scheduler still drives
        if not session_key:
            _log_deferral("no session key")
            return
        platform_name = getattr(source.platform, "value", source.platform)
        adapter = None
        from gateway.run_loop_acceptance import interval_queue_owner
        queue_owner = await interval_queue_owner(self, sid, session_key, state)

        def _turn_owner_reason(include_marker: bool = True) -> Optional[str]:
            if queue_owner is not None:
                return None if queue_owner() else "turn owner: changed"
            if self._is_session_running(session_key) or session_key in self._running_agents:
                return "turn owner: running"
            if post_turn_bookkeeping_pending(self, session_key):
                return "turn owner: post-turn bookkeeping"  # the finished turn's deferred judge still owns the tick
            if session_key in getattr(adapter, "_active_sessions", {}):
                return "turn owner: adapter active"
            with suppress(Exception):
                if self._queue_depth(session_key, adapter=adapter) > 0:
                    return "turn owner: queued"
            if include_marker:
                with suppress(Exception):
                    entry = self.session_store._entries.get(session_key)
                    if entry is not None and getattr(entry, "resume_pending", False):
                        return "turn owner: resume marker"
            return None

        def _turn_owner_exists(include_marker: bool = True) -> bool:
            return _turn_owner_reason(include_marker) is not None

        def _defer_if_owned(include_marker: bool = True) -> bool:
            reason = _turn_owner_reason(include_marker)
            if reason is not None:
                _log_deferral(reason)
            return reason is not None

        # A claimed tick whose admission left the authority's queue without running is released once
        # no turn owns the chat (a turn running now settles it itself).
        if (state.awaiting_response and not _turn_owner_exists()
                and await self._release_dropped_queued_tick(sid, state, now)):
            return
        # The restored source's receiving bot (a shared bot routing into a profile with its own keeps
        # answering through the bot it arrived on), else the loop's own profile's adapter, fail closed,
        # else the Relay fronting the platform: ``_delivery_adapter_for``, as heartbeats resolve it.
        # ``self.adapters`` is the default profile's: a secondary's wakeup must never borrow it.
        adapter = self._delivery_adapter_for(source)
        if adapter is None:
            _log_deferral("no adapter")
            return
        if _defer_if_owned(include_marker=False):
            return
        # Preserve retired state before compression migration or orphan-tick recovery writes.
        if not await automatic_route_available(self, source, idle_backoff=True):
            return

        # The route may resolve to a different durable session after compression, /resume, a
        # topic rebind or /new. Only compression carries the loop; the others defer untouched.
        try:
            lookup = getattr(self.session_store, "lookup_by_session_key", None)
            current = (
                await self._run_in_executor_with_context(lookup, session_key)
                if lookup is not None else None
            )
        except Exception:
            logger.debug("loop wakeup: session ownership lookup failed", exc_info=True)
            _log_deferral("session lookup failed")
            return
        if current is not None and current.session_id != sid:
            # Compression deliberately carries conversation responsibility forward. /resume and
            # topic rebinds are reversible, so the loop waits until the route returns; explicit
            # /new retires it in the reset handler, never here.
            try:
                tip = await self._run_in_executor_with_context(
                    lambda: self.session_store._persistence_for_key(session_key).lineage.tip(sid)
                )
            except Exception:
                logger.debug("loop wakeup: compression lineage lookup failed", exc_info=True)
                _log_deferral("compression lookup failed")
                return
            if tip == current.session_id:
                await self._migrate_compressed_loop(sid, tip)
            else:
                _log_deferral("route moved")
            return

        entry = None
        with suppress(Exception):
            entry = self.session_store._entries.get(session_key)
        marker_owned, stale_marker = await self._stale_resume_pending_marker(session_key, entry)
        if marker_owned:
            _log_deferral("turn owner: resume marker")
            return
        if stale_marker is not None:
            if _defer_if_owned(include_marker=False):
                return
            if not await self._clear_stale_resume_pending(session_key, stale_marker, sid, "loop wakeup"):
                _log_deferral("turn owner: resume marker")
                return

        if state.awaiting_response:
            if _defer_if_owned():
                return
            outcome = await self._run_in_executor_with_context(
                lambda: LoopManager(session_id=sid).recover_tick(owns_turn=_turn_owner_exists)
            )
            if outcome:
                logger.warning("loop wakeup: %s for session %s; no external effect replayed", outcome, sid)
            return
        if now < state.next_due_at or _defer_if_owned():
            # The adapter routes pending clarification replies before admission. A wake must
            # never enter that path as a fabricated human answer while another turn owns it.
            return
        def _due_manager():
            from agent.estop import check_paused
            if check_paused("loop", logger):
                return None, False, 0
            mgr = LoopManager(session_id=sid)
            state = mgr.state
            if state is None or not mgr.is_due(now):
                return None, False, 0
            interval = state.interval_seconds or self_paced_floor_seconds()
            return mgr, goal_blocks_loop_tick(sid), interval

        mgr, goal_blocks, interval = await self._run_in_executor_with_context(_due_manager)
        if mgr is None:
            return
        # Preserve the full head start for short cadences without starving longer loops.
        # Live goal turns and continuations still win the turn-owner fences below, at any age.
        goal_grace = min(interval, _IDLE_GOAL_LOOP_GRACE_SECONDS)
        if goal_blocks and now - mgr.state.next_due_at < goal_grace:
            _log_deferral("active goal")
            return

        # Loop wakeups are injected as internal events, which bypass the inbound estop gate; without
        # this a `hermes pause` would still start agent turns. Not claiming the tick keeps it due.
        if _defer_if_owned():
            return
        # fire_tick()/complete_tick() are writes (BEGIN IMMEDIATE) taking the SessionDB writer lock; a slow
        # writer elsewhere holding it while the loop thread blocked froze the gateway until the watchdog
        # fired. The context-preserving executor keeps the profile HERMES_HOME override under multiplex.
        if _defer_if_owned():
            return
        reservation = self._reserve_background_turn(session_key)
        if reservation is None:
            _log_deferral("full background gate")
            return  # background turn limit reached: the tick stays unclaimed and due
        begin_generation = getattr(self, "_begin_session_run_generation", None)
        if queue_owner is None and callable(begin_generation):
            generation = begin_generation(session_key)
        else:
            current_generation = getattr(self, "_current_session_run_generation", None)
            generation = current_generation(session_key) if callable(current_generation) else 0
        is_run_current = getattr(self, "_is_session_run_current", None)
        if not callable(is_run_current):
            is_run_current = lambda _key, _generation: True
        try:
            wakeup = await self._run_in_executor_with_context(
                functools.partial(
                    mgr.fire_tick, generation, queued=queue_owner is not None,
                    can_claim=lambda: not _turn_owner_exists() and is_run_current(session_key, generation),
                )
            )
        except BaseException:
            self._release_background_turn(reservation)
            raise
        still_current = (queue_owner(claimed=True) if queue_owner is not None
                         else not _turn_owner_exists() and is_run_current(session_key, generation))
        if not wakeup or not still_current:
            self._release_background_turn(reservation)
            # A consumed claim is skipped by recovery after the current owner releases.
            return
        try:
            # The claim token fire_tick wrote (one compare-and-set write with the claim) names the tick's turn:
            # no other turn completes the tick, and a /loop stop or replace drops the claim and with it the turn.
            claim = getattr(mgr.state, "queued_turn", "") or None
            quiet = bool(getattr(mgr.state, "quiet", False))
            tick = (mgr.state.created_at, mgr.state.ticks_fired)
            is_command = wakeup.lstrip().startswith("/")
            event = self._synthetic_prompt_event(
                source, wakeup, internal=True, reply_expected=False, goal_continuation=False,
            )
            setattr(event, BACKGROUND_RESERVATION_ATTR, reservation)  # a claimed tick is never refused
            from hermes_cli.session_controls import loop_wake_metadata
            event.metadata.update({
                "gateway_session_key": session_key,
                "gateway_session_id": sid,
                "gateway_session_strict": True,
                # Keep the legacy fields for adapters and standalone hosts that still use the original
                # wake marker while the structured identity is carried alongside them.
                "hermes_loop_wakeup": True,
                "gateway_loop_tick": list(tick),
                **({"loop_queued": True} if queue_owner is not None else {}),
                **loop_wake_metadata(sid, mgr.state, command=is_command),
                # The claim names this tick's turn on the adapter path (an authority's admission identity carries it).
                **({LOOP_TICK_METADATA: claim} if claim else {}),
            })
            if claim:
                event._loop_session_id = sid
            if quiet:
                event._heartbeat_session_id = sid  # heartbeat's quiet delivery (no typing, chrome or notices)
            event._gateway_loop_execution_fence = (
                sid, tick, generation, mgr.state.control_generation,
            )
            # After a restart nothing warmed this chat's Relay egress yet: the reply would be declined.
            self._prime_revived_route(adapter, source)
        except BaseException:
            self._release_background_turn(reservation)
            raise
        try:
            logger.info(
                "loop wakeup #%s — injecting for %s chat=%s thread=%s",
                mgr.state.ticks_fired if mgr.state else "?",
                platform_name, source.chat_id, source.thread_id,
            )
            # The tick is already durably started before any adapter/turn preparation. Lightweight
            # native/plugin doubles without the adapter receipt surface retain the direct path.
            from gateway.session_automation import admit_route_wake
            def check_queue_owner():
                # Route capture and writer contention can both outlive a Stop.
                if queue_owner is not None and not queue_owner(claimed=True):
                    from persistence.core.errors import AuthorityRefusal
                    raise AuthorityRefusal("stale_generation")

            # Authority-backed routes commit to the canonical FIFO; slash commands and legacy
            # adapters retain the fork's strict admission-receipt path.
            if is_command or not await admit_route_wake(
                self, adapter, source, wakeup, "loop-tick", event=event, request_id=claim,
                heartbeat_session_id=sid if quiet else None,
                **({"check": check_queue_owner} if queue_owner is not None else {}),
            ):
                if queue_owner is not None:
                    return  # never run a classic turn beside the authority
                if not self._revived_sender_authorized(source, "loop", sid):
                    # An internal turn bypasses the inbound allowlist. Nothing ran: roll the tick back.
                    self._release_background_turn(reservation)
                    await self._run_in_executor_with_context(functools.partial(mgr.abandon_tick, tick=tick, rollback_started=True))
                    return
                from gateway.wake import admit_internal_event
                has_admission_receipt = "_message_handler" in getattr(adapter, "__dict__", {})
                if has_admission_receipt:
                    await admit_internal_event(adapter, event)
                else:
                    # Lightweight/plugin adapters predate the explicit admission-receipt surface, but
                    # they still need the same compression/control fence before handling a wake, and
                    # the same receipt rule as admit_internal_event: MessageEvent defaults the receipt
                    # to False, so a handler that never confirms admission is a refusal and the started
                    # tick is left for skip-only recovery.
                    from hermes_cli.session_controls import internal_wake_is_current
                    if not await self._run_in_executor_with_context(
                        functools.partial(internal_wake_is_current, event)
                    ):
                        raise RuntimeError("loop wake superseded before direct adapter admission")
                    await adapter.handle_message(event)
                    if getattr(event, "_gateway_accepted", False) is not True:
                        raise RuntimeError("loop wake not accepted by direct adapter")
                rebound_sid = (event.metadata or {}).get("loop_wakeup_session_id")
                if rebound_sid and rebound_sid != sid:
                    def _rebound_fence():
                        child = LoopManager(session_id=rebound_sid).state
                        if child is None or (child.created_at, child.ticks_fired) != tick:
                            return None
                        return int(getattr(child, "control_generation", 0) or 0)
                    rebound_control = await self._run_in_executor_with_context(_rebound_fence)
                    if rebound_control is None:
                        raise RuntimeError("loop wake continuation missing its started tick")
                    event._gateway_loop_execution_fence = (
                        rebound_sid, tick, generation, rebound_control,
                    )
                # Native adapters settle command-only ticks at the handled-command boundary;
                # rewriting commands retain their claim until the model-turn hooks run. Legacy
                # direct adapters have no dispatch lifecycle, so preserve their inline settlement.
                if ((not has_admission_receipt or getattr(event, "_gateway_inline_command_handled", False))
                        and is_command
                        and getattr(event, "_gateway_accepted", None) is True):
                    settled_sid = (event.metadata or {}).get("loop_wakeup_session_id", sid)
                    settled_mgr = mgr if settled_sid == sid else LoopManager(session_id=settled_sid)
                    await self._run_in_executor_with_context(
                        functools.partial(settled_mgr.complete_tick, "", tick=tick)
                    )
                    # The spawned command turn no longer owns a claim after inline settlement.
                    event.metadata[LOOP_TICK_METADATA] = ""
        except Exception as exc:
            logger.warning("loop wakeup injection failed for %s: %s", sid, exc)
            # Do not refund a started tick after delivery failure. Recovery skips it and schedules
            # the next due time; only a pre-start claim can use the conditional abandon path.
            with suppress(Exception):
                if getattr(mgr.state, "claim_phase", "") == "claimed":
                    await self._run_in_executor_with_context(
                        mgr.abandon_tick, tick=tick, owns_turn=_turn_owner_exists,
                    )
        finally:
            if queue_owner is not None:
                self._release_background_turn(reservation)
        # Viewers swap the countdown for "running now" (or re-anchor it after a slash tick settled).
        await self._publish_local_control(source)

    async def _goal_wakeup_fire_one(self, sid: str) -> None:
        """Resume one idle parked /goal whose wait barrier has lifted.

        The post-turn judge is the only other path that re-evaluates a barrier, and it needs a turn.
        A process killed by a gateway restart, a process started without notify_on_complete, or an
        elapsed timed wait produces no turn, so without this the goal stays parked until an
        unrelated message arrives. Managed admission acknowledges the exact wait atomically
        with its durable FIFO row; a refusal keeps it for a later scan."""
        from hermes_cli.goals import GoalManager
        from gateway.run_goal_wait import forget_goal_wait

        store = getattr(self, "session_store", None)
        entry = await self.async_session_store.lookup_by_session_id(sid) if store is not None else None
        if entry is None or getattr(entry, "origin", None) is None or getattr(entry, "suspended", False):
            forget_goal_wait(self, sid)
            return  # no live route (reset, compressed away, CLI/TUI-owned): nothing to wake here
        if _goal_suspended_while_private(entry):
            return  # the barrier clear is withheld while private, so waking would repeat every scan
        assert store is not None
        source = self._restored_source(entry)
        if source is None:
            return
        adapter = cast("GatewayRunner", self)._delivery_adapter_for(source)
        from gateway.session_authorities import active_authority
        from gateway.session_local import LocalSessionAdapter
        from gateway.session_viewer_automation import viewer_driven
        # A local chat has no message handler: its authority admits the wake into the durable FIFO.
        local_adapter = (adapter if isinstance(adapter, LocalSessionAdapter)
                         and active_authority(self) is not None else None)
        local = local_adapter is not None
        if adapter is None or not (getattr(adapter, "_message_handler", None) or local):
            return
        if local_adapter is not None and viewer_driven(local_adapter.authority, source.chat_id):
            return  # the classic CLI viewer judges and continues this goal itself
        key = entry.session_key
        if self._goal_wake_busy(key, adapter, source if local else None):
            return  # a turn (or restart auto-resume) is in flight; its post-turn judge owns the barrier
        if not self._background_turn_room():
            return  # background turn limit reached: keep the barrier for a later scan

        marker_owned, resume_marker = await self._stale_resume_pending_marker(key, entry)
        if marker_owned:
            return

        max_turns = self._goal_max_turns_from_config()
        min_gap = self._goal_min_continuation_gap_from_config()

        def _check():
            mgr = GoalManager(
                session_id=sid, default_max_turns=max_turns, min_continuation_gap_seconds=min_gap,
            )
            return mgr, mgr.lifted_barrier_prompt()

        mgr, prompt = await self._run_in_executor_with_context(_check)
        if not prompt:
            if not mgr.state or mgr.state.status != 'active' or not mgr.state.waiting_since:
                forget_goal_wait(self, sid)
            return
        from gateway.wake import automatic_route_available

        if not await automatic_route_available(self, source, idle_backoff=True):
            return
        # Recheck after every async eligibility probe. The existing background reservation
        # then fences /incognito through claim/admission without holding a reentrant route lock.
        if _goal_suspended_while_private(entry):
            return
        # A marker absent from the initial snapshot may be created while the barrier check runs.
        # The live SessionEntry is the generation fence for that narrow race: defer to the next
        # scan without clearing the fresh marker or admitting a continuation under stale fences.
        if resume_marker is None and getattr(entry, "resume_pending", False):
            return
        # The barrier check ran off-loop; a turn, adapter guard, or queued event may have appeared
        # while it was running. Re-check every admission fence before clearing or injecting.
        if local_adapter is not None and viewer_driven(local_adapter.authority, source.chat_id):
            return
        if self._goal_wake_busy(key, adapter, source if local else None):
            return
        from gateway.run_goal_wait import dispatch_goal_wait
        await dispatch_goal_wait(self, adapter, source, key, sid, mgr, prompt, resume_marker)

    def _goal_wake_busy(self, key, adapter, local_source=None) -> bool:
        """Whether a turn, adapter guard, queued event or (for a local chat) the owner's drain is live."""
        if (self._is_session_running(key) or key in getattr(adapter, "_active_sessions", {})
                or post_turn_bookkeeping_pending(self, key)
                or self._queue_depth(key, adapter=adapter) > 0):
            return True
        if local_source is None:
            return False
        authority = getattr(adapter, "authority", None)
        live = authority.sessions.get(local_source.chat_id) if authority is not None else None
        return live is not None and live.task is not None and not live.task.done()

    async def _loop_wakeup_watcher(self, interval: float = 5.0) -> None:
        """Fire due /loop wakeups and resume lifted /goal waits for idle gateway sessions: a coarse
        ticker scans persisted loops (SessionDB ``loop:*`` rows) and parked goals (``goal:*`` rows
        with a wait barrier) and injects each prompt via the synthetic-message path.
        Deferrals: session running a turn (FIFO would race the live turn); active non-parked /goal
        (goal owns the idle boundary); no routing metadata (one-time warning).

        One ticker owns both kinds of idle injection so a future generation fence (overlapping
        gateways) has a single admission owner to transfer.

        Multiplex: one gateway-wide task, so ``list_active_loops`` alone reads only the launch home's
        store — a ``/loop`` set from a secondary profile's chat would never fire. Every served
        profile's store is scanned under its own home context, and each admitted hit binds its
        full runtime scope against that profile's adapters."""
        from gateway.run import _async_profile_runtime_scope, _resolve_handoff_watch_scopes
        from gateway.run_idle_gates import profile_has_active_loop, profile_has_parked_goal
        await asyncio.sleep(5)  # let platforms finish connecting
        warned_no_route: set = set()

        def _scope(profile_home):
            # profile_home None = the launch profile's own store; once the process multiplexes it
            # binds its own scope instead of running on ambient env (see _scope_or_null).
            if profile_home is not None:
                return _async_profile_runtime_scope(profile_home)
            from tui_gateway.launch_profile_policy import async_launch_profile_scope_if_multiplexed
            return async_launch_profile_scope_if_multiplexed()

        def _has_idle_work(profile_home) -> bool:
            return profile_has_active_loop(profile_home) or profile_has_parked_goal(profile_home)

        async def _scan_one_store(profile_name: Optional[str], profile_home) -> None:
            from hermes_cli.goals import list_parked_goals
            from hermes_cli.loops import list_active_loops

            from hermes_constants import (
                get_routing_process_hermes_home, reset_hermes_home_override, set_hermes_home_override,
            )

            # Store discovery and admission need only the owning home, not secret hydration or
            # terminal preparation. The admitted adapter/turn binds the full runtime scope.
            home_token = set_hermes_home_override(profile_home or get_routing_process_hermes_home())
            try:
                await self._warm_goals_session_db("loop wakeup")
                active_loops = await self._run_in_executor_with_context(list_active_loops)
                now = time.time()
                for sid, state in active_loops:
                    try:
                        await self._loop_wakeup_fire_one(sid, state, now, warned_no_route, profile_name)
                    except Exception as exc:
                        logger.warning("loop wakeup failed for %s: %s", sid, exc, exc_info=True)
                parked_goals = await self._run_in_executor_with_context(list_parked_goals)
                parked_sids.update(sid for sid, _state in parked_goals)
            finally:
                reset_hermes_home_override(home_token)
            if parked_goals:
                async with _scope(profile_home):
                    for sid, _state in parked_goals:
                        try:
                            await self._goal_wakeup_fire_one(sid)
                        except Exception as exc:
                            logger.warning("goal wakeup failed for %s: %s", sid, exc)

        while self._running:
            parked_sids = set()
            try:
                # Multiplex resolution walks the filesystem off-loop; a stalled walk on the loop
                # trips the loop-liveness watchdog (exit 75).
                for profile_name, profile_home in await _resolve_handoff_watch_scopes(self):
                    # Idle gate (run_idle_gates): skip the scope entry when the profile's store holds
                    # no active loop or parked goal. The root scan (None) is unscoped and stays cheap.
                    if profile_home is not None and not await self._run_in_executor_with_context(
                            _has_idle_work, profile_home):
                        continue
                    await _scan_one_store(profile_name, profile_home)
                from gateway.run_goal_wait import prune_goal_wait_attempts
                prune_goal_wait_attempts(self, parked_sids)
            except Exception as exc:
                logger.debug("loop wakeup watcher error: %s", exc)
            await asyncio.sleep(interval)
