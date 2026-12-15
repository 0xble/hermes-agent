"""Kanban notifier: claim terminal task events per subscription and deliver them.

``GatewayKanbanWatchersMixin._kanban_notifier_watcher`` owns the loop and
the GC cadence; the per-tick claim (``_notifier_collect``) and the
per-subscription delivery (``_KanbanNotification``) live here.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from dataclasses import dataclass, replace as dataclass_replace
import sqlite3
from functools import partial
from pathlib import Path
import weakref
from typing import Any, Callable, Optional

from agent.i18n import t

from gateway.kanban_watchers_common import _list_boards, _to_thread_process_service, logger
from gateway.wake import session_owned_by_profile


def _kbc():
    from hermes_cli import kanban_db_connect
    return kanban_db_connect


def _kbn():
    from hermes_cli import kanban_db_notify
    return kanban_db_notify


def _pin_first():
    """Machine-flow board resolution: env pins outrank the enumerated slug.

    The slug here came from ``list_boards()``, not from a user — on a box whose
    env pins ``HERMES_KANBAN_DB`` every board must resolve to the pinned file
    or the notifier reads per-slug DBs nobody writes (see
    ``kanban_db.pin_first_board_resolution``)."""
    from hermes_cli import kanban_db
    return kanban_db.pin_first_board_resolution()

# "status" covers dashboard drag-drop and `_set_status_direct()`.
# ``review_requested`` wakes the origin like a block but is not one;
# the task is not archived so later review cycles keep notifying.
# ``scheduled`` is claimed so the cursor moves past parks, but only a park carrying a verified
# ``result`` is delivered (see ``reportable_event``); a plain park is retry bookkeeping.
TERMINAL_KINDS = ("completed", "blocked", "gave_up", "crashed", "timed_out", "status", "archived", "unblocked", "block_loop_detected", "review_requested", "changes_requested", "scheduled")
# Kinds that hand a decision back to the origin, which must take a turn.
# status/archived/unblocked are bookkeeping.
_WAKE_KINDS = ("completed", "gave_up", "crashed", "timed_out", "blocked", "review_requested", "changes_requested", "block_loop_detected", "scheduled")


def reportable_event(ev) -> bool:
    """A park reaches the owner only with a verified result; every other claimed kind keeps its rule."""
    return ev.kind != "scheduled" or bool((ev.payload or {}).get("result"))


def _same_result(a: Optional[str], b: Optional[str]) -> bool:
    """Whitespace-insensitive equality; an absent side never matches."""
    return bool(a) and bool(b) and " ".join(str(a).split()) == " ".join(str(b).split())


def _delivered_result(conn: Any, sub: dict) -> Optional[str]:
    """The pending-review result this subscription was last sent (``None`` when none).

    Scoped to the destination: a topic that subscribed after another topic got the result has
    ``last_result_event_id = 0`` and is treated as never having received it.
    """
    event_id = int(sub.get("last_result_event_id") or 0)
    if not event_id:
        return None
    row = conn.execute(
        "SELECT json_extract(payload, '$.result') FROM task_events WHERE id = ? AND task_id = ?",
        (event_id, sub["task_id"]),
    ).fetchone()
    return row[0] if row and row[0] else None


# Mutually exclusive card states a claim can report; only the newest one is current.
_STATUS_KINDS = ("scheduled", "completed", "review_requested")
_HANDOFF_KINDS = ("completed", "review_requested")


@dataclass(frozen=True)
class _Status:
    """The newest status of a claim and what the statuses it superseded still owe the topic."""
    events: list
    # Newest result park a later handoff superseded; its result rides beside that handoff.
    carried: Any = None
    # ``(event_id, paths)`` staged by superseded handoffs; they ride the surviving handoff's ping.
    artifacts: tuple = ()


def _latest_status(events: list) -> _Status:
    """Keep only the newest status event of a claim, chosen in event order before any duplicate
    result is suppressed, so a catch-up never reports both "done" and "not done" or a handoff the
    card has since left.

    Plain parks (no ``result``) count as status here, since the card is parked again, but are
    never reported themselves: a newest plain park reports the newest earlier result park, if
    any, and otherwise nothing."""
    status = [ev for ev in events if ev.kind in _STATUS_KINDS]
    if not status:
        return _Status(events)
    newest, older = status[-1], status[:-1]
    superseded = {id(ev) for ev in older}
    parks = [ev for ev in older if ev.kind == "scheduled" and reportable_event(ev)]
    handoff = newest.kind in _HANDOFF_KINDS
    carried = parks[-1] if parks and handoff else None
    if not reportable_event(newest):
        # Parked again with nothing new: the newest earlier result park stands in for it.
        superseded.add(id(newest))
        if parks:
            superseded.discard(id(parks[-1]))
    # Files staged by superseded handoffs ride the surviving handoff; a newest park sends none.
    artifacts = tuple(
        (ev.id, tuple(paths)) for ev in older
        if handoff and ev.kind in _HANDOFF_KINDS and (paths := (ev.payload or {}).get("artifacts"))
    )
    return _Status([ev for ev in events if id(ev) not in superseded], carried, artifacts)


def _shown_result(events: list, shown_id: int) -> Optional[str]:
    """The result an earlier, already-sent status ping of this same claim put in front of the topic.

    A rewound claim (refused wake) restarts at the same cursor, so its earlier attempt saw a prefix
    of these events and pinged that prefix's newest status: a result park, or a handoff carrying
    the park it superseded. ``last_shown_event_id`` records which one actually went out.
    """
    prefix = [ev for ev in events if ev.id <= shown_id]
    if not any(ev.kind in _STATUS_KINDS for ev in prefix):
        return None
    status = _latest_status(prefix)
    shown = next((ev for ev in reversed(status.events) if ev.kind in _STATUS_KINDS), None)
    park = shown if shown is not None and shown.kind == "scheduled" else status.carried
    return (park.payload or {}).get("result") if park is not None else None


def _drop_delivered(status: _Status, delivered: Optional[str]) -> _Status:
    """Silence a newest park, or a carried one, whose result this destination already has."""
    def result(ev):
        return (ev.payload or {}).get("result")
    events = [ev for ev in status.events
              if not (ev.kind == "scheduled" and _same_result(result(ev), delivered))]
    carried = status.carried if status.carried and not _same_result(result(status.carried), delivered) else None
    return dataclass_replace(status, events=events, carried=carried)


def diagnostic_event(ev) -> bool:
    """Infrastructure attention is distinct from an explicit owner decision."""
    if ev.kind in {"crashed", "timed_out", "gave_up"}:
        return True
    if ev.kind in {"blocked", "block_loop_detected"}:
        return (ev.payload or {}).get("kind") != "needs_input"
    return ev.kind == "status" and (ev.payload or {}).get("status") in {"blocked", "triage"}
# Consecutive send failures (adapter raised OR reported SendResult(success=False))
# before a sub is dropped as a dead chat. 12 ≈ 60s at the 5s cadence: a transient
# API outage must not permanently unsubscribe a live review-gate channel.
# Subscriptions are removed only when the task reaches the irreversible archived status. ``done`` is
# reversible in review/controller flows, so removing its subscription would silence a later reopen. We used
# to also unsub on any terminal event kind (gave_up / crashed / timed_out / blocked), but that silently
# dropped the user out of the loop whenever the dispatcher respawned the task: a worker that crashes, gets
# reclaimed, runs again, and crashes a second time would only notify on the first crash because the
# subscription was deleted after the first event. Same shape as the reblock-after-unblock cycle that PR
# #22941 fixed for `blocked`. Keeping the subscription alive until the task is archived lets the cursor
# (advanced atomically by claim_unseen_events_for_sub) handle dedup, and any retry-loop event reaches the
# user. Per-subscription send-failure counter. Adapter.send raising means the chat is dead (deleted, bot
# kicked, etc.) — after N consecutive send failures the sub is dropped so we don't spin against a dead chat
# every 5 seconds forever. A genuinely dead chat still drops, just ~60s later — a fine trade for an
# unattended gate where a false drop means silent work pileup.
MAX_SEND_FAILURES = 12

_LOCAL_PATH_RE = re.compile(r"(?<![\w:/])(?:/(?:Users|home|private|tmp|var|etc|workspace)/[^\s,;]+|" r"[A-Za-z]:\\[^\s,;]+)")


def _safe_review_reason(value: Any, limit: int = 160) -> str:
    """Return a mobile-friendly review reason safe for external delivery."""
    from agent.redact import redact_sensitive_text

    reason = redact_sensitive_text("" if value is None else str(value), force=True, redact_url_credentials=True)
    reason = " ".join(_LOCAL_PATH_RE.sub("[local path]", reason).split())
    if len(reason) > limit:
        reason = reason[: limit - 1].rstrip() + "…"
    return reason


def _wake_scope_id(adapter: Any, sub: dict) -> Optional[str]:
    """Return the tenant scope (Slack workspace) a subscription's wake keys to.

    ``build_session_key()`` includes ``scope_id`` on multi-tenant platforms,
    so the wake must carry the same scope as inbound messages. Persisted
    ``delivery_metadata`` wins (it records the creating scope); the adapter's
    live chat → scope map only covers rows without metadata. ``None`` means
    unscoped, matching an unscoped platform's key.
    """
    delivery_meta = sub.get("delivery_metadata")
    if isinstance(delivery_meta, dict):
        for key in ("scope_id", "guild_id", "slack_team_id", "team_id"):
            value = delivery_meta.get(key)
            if value:
                return str(value)
    resolver = getattr(adapter, "scope_id_for_chat", None)
    if not callable(resolver):
        return None
    try:
        resolved = resolver(str(sub.get("chat_id") or ""))
    except Exception as exc:
        # An adapter-side lookup failure yields no scope, never an error.
        logger.debug("kanban notifier: scope lookup failed for chat %s: %s", sub.get("chat_id"), exc, exc_info=True)
        return None
    return str(resolved) if resolved else None


_ANCHORLESS_WARNED: set[tuple] = set()

# Chat types whose ``chat_id`` is the thread's own id, not the conversation it lives in: only those
# rows need a recorded ``parent_chat_id`` to be placed under a channel-level route.
_THREAD_CHAT_TYPES = frozenset({"thread", "forum", "forum_post", "forum-post", "topic"})


def _chat_type_of(sub: dict, metadata: dict) -> str:
    """The subscription's chat type, normalized; ``""`` when the row records none."""
    return str(sub.get("chat_type") or metadata.get("chat_type") or "").strip().lower()


def _warn_anchorless_thread_sub_once(sub: dict, platform: str) -> None:
    """A thread-shaped subscription without ``parent_chat_id`` cannot match a channel-level
    ``profile_routes`` entry, so the fail-closed route gate skips it on every tick. Say so ONCE per
    row at WARNING — a subscription that can never deliver was invisible below DEBUG (#110919)."""
    metadata = sub.get("delivery_metadata") or {}
    thread_like = bool(sub.get("thread_id")) or _chat_type_of(sub, metadata) in _THREAD_CHAT_TYPES
    if not thread_like or metadata.get("parent_chat_id"):
        return
    key = (sub.get("task_id"), platform, sub.get("chat_id"), sub.get("thread_id") or "")
    if key in _ANCHORLESS_WARNED:
        return
    _ANCHORLESS_WARNED.add(key)
    logger.warning(
        "kanban notifier: subscription for %s on %s thread %s has no parent_chat_id anchor and matched no "
        "profile route; it will not be delivered. Re-subscribe with `hermes kanban notify-subscribe ... "
        "--parent-chat-id <channel id> [--guild-id <guild id>]`.",
        sub.get("task_id"), platform, sub.get("chat_id"),
    )


_UNROUTABLE_WARNED: set[tuple] = set()


def _warn_unroutable_sub_once(sub: dict, platform: Any, message: str, *extra_args: Any) -> None:
    """A routed subscription the credential gate fail-closes is a permanent dead-end: delivery
    rewinds every tick with only a DEBUG line. Say so ONCE per row at WARNING, mirroring
    ``_warn_anchorless_thread_sub_once`` (#115460)."""
    key = (sub.get("task_id"), platform, sub.get("chat_id"), sub.get("thread_id") or "")
    if key in _UNROUTABLE_WARNED:
        return
    _UNROUTABLE_WARNED.add(key)
    logger.warning(message, sub.get("task_id"), getattr(platform, "value", platform),
                   sub.get("chat_id"), *extra_args)


def _platform_names(mapping: Any) -> set[str]:
    """Lower-cased platform names of an adapters mapping (Platform enums or strings)."""
    return {getattr(platform, "value", str(platform)).lower() for platform in mapping}


def _adapter_for_subscription(runner: Any, platform: Any, sub: dict, owner_profile: Optional[str]) -> Any:
    """Resolve a durable route without turning a missing secondary bot into primary authority."""
    adapter = runner._authorization_adapter(platform, owner_profile)
    config = getattr(runner, "config", None)
    if not getattr(config, "multiplex_profiles", False):
        return adapter
    primary = runner.adapters.get(platform)
    if adapter is not None and adapter is not primary:
        return adapter
    profile = owner_profile or getattr(runner, "_kanban_notifier_profile", None)
    primary_profile = getattr(runner, "_primary_profile_name", None) or runner._active_profile_name()
    profile = profile or primary_profile
    # A profile holding its OWN adapter for this platform is an independent credential boundary —
    # ``_authorization_adapter`` already answered for it, so the primary never stands in. Adapters
    # on OTHER platforms do not gate this one: the primary bot is the only credential serving the
    # pinned chat, for inbound turns and for these notifications alike (#115460).
    own_adapters = (getattr(runner, "_profile_adapters", {}) or {}).get(profile) or {}
    if getattr(platform, "value", str(platform)).lower() in _platform_names(own_adapters):
        return None
    metadata = sub.get("delivery_metadata") or {}
    guild = metadata.get("scope_id") or metadata.get("guild_id")
    parent = metadata.get("parent_chat_id")
    chat, thread = sub.get("chat_id"), sub.get("thread_id") or None
    user_id = sub.get("user_id") or None
    chat_type = _chat_type_of(sub, metadata)
    thread_like = bool(thread) or chat_type in _THREAD_CHAT_TYPES
    # The anchor a channel route may stand in for. Only a KNOWN non-thread ``chat_type`` proves
    # ``chat`` is the conversation a thread lives in: a DM or a channel carries its own parent, so
    # only a route that really names that chat may claim it — standing the ROUTE's chat in instead
    # let any channel route on the platform match itself and refuse a DM thread the default profile
    # owns (#151520). Known means supplied by the subscriber (``add_notify_sub`` copies it into the
    # metadata): the row column defaults to 'dm' when none was given, so a CLI Discord thread row
    # storing the thread's own id in ``chat_id`` would read as hosted. Such a row, and an untyped
    # legacy one, has no knowable parent and the ordered gate keeps its historical assumption: an
    # earlier channel route is never skipped (#110919).
    stated_type = str(metadata.get("chat_type") or "").strip().lower()
    hosted_parent = chat if thread_like and stated_type and stated_type not in _THREAD_CHAT_TYPES else None
    # Preserve canonical route order, including equal-specificity ties. An older
    # row missing an anchor must not skip a potentially winning route. Reuse the
    # route's matcher (including platform-specific identity aliases), not a second
    # hand-maintained equality implementation.
    for route in getattr(config, "profile_routes", None) or []:
        if route.matches(platform.value, guild_id=guild, chat_id=chat,
                         thread_id=thread, parent_chat_id=parent, user_id=user_id):
            if route.profile != profile:
                _warn_unroutable_sub_once(
                    sub, platform,
                    "kanban notifier: subscription for %s on %s chat %s is stamped with profile %s but a "
                    "profile_routes entry pins that chat to profile %s; it will not be delivered. "
                    "Re-subscribe with `hermes kanban notify-subscribe ... --notifier-profile %s`.",
                    profile, route.profile, route.profile)
                return None
            from gateway.run import _multiplex_profile_homes
            served = {name for name, _home in _multiplex_profile_homes(config)}
            return primary if profile in served else None
        if route.matches(platform.value, guild_id=guild or route.guild_id, chat_id=chat,
                         thread_id=thread,
                         parent_chat_id=parent or hosted_parent or (route.chat_id if thread_like else None),
                         user_id=user_id or route.user_id):
            return None
    # A stateless (api_server) subscription carries a RAW session id, not a routable chat, so no
    # profile_routes entry can anchor it — and a platform-wide api_server route would deny the
    # default profile's own api_server destinations. The shared listener mirrors /p/<profile>/ for
    # every served profile, so the owner's own session store is the proof: authorize exactly the
    # session that lives in the served profile's state.db, never the platform. The default profile
    # keeps the historical fallthrough below (no store read).
    if profile != primary_profile and getattr(platform, "value", platform) == "api_server" \
            and session_owned_by_profile(config, profile, chat):
        return primary
    return primary if profile == primary_profile else None


# --- Collection (runs in a worker thread) ---


class _Collector:
    """One tick's claim state: which profiles/platforms this gateway serves and the GC gate."""

    def __init__(self, runner: Any, kb: Any, *, notifier_profile: Optional[str], gc_due: bool, gc_retention_days: int) -> None:
        self.runner = runner
        self.kb = kb
        self.notifier_profile = notifier_profile
        self.gc_due = gc_due
        self.gc_retention_days = gc_retention_days
        self.deliveries: list[dict] = []
        self.include_unowned = runner._owns_kanban_dispatcher_lock()
        self.profile_adapters = getattr(runner, "_profile_adapters", {})
        self.notifier_profiles: set[str] = set()
        if notifier_profile is not None:
            self.notifier_profiles.add(notifier_profile)
        self.notifier_profiles.update(str(p).strip() for p in self.profile_adapters if str(p).strip())
        config = getattr(runner, "config", None)
        if getattr(config, "multiplex_profiles", False):
            self.notifier_profiles.update(
                route.profile for route in config.profile_routes
                if route.enabled and route.platform in _platform_names(runner.adapters)
            )
        # Include every platform any secondary profile has live. This is only a
        # coarse pre-filter; exact destination authorization runs before claim
        # and again at delivery, rewinding if the route or adapter changed.
        self.active_platforms = _platform_names(runner.adapters).union(
            *(_platform_names(m) for m in self.profile_adapters.values()))

    def collect(self) -> list[dict]:
        if not self.active_platforms:
            logger.debug("kanban notifier: no connected adapters; skipping tick")
            return self.deliveries
        # Poll each resolved DB path once: several slugs can map to one DB when
        # HERMES_KANBAN_DB pins the board path. The whole tick resolves pin-first:
        # on a dispatcher-pinned box each enumerated slug must map to the pinned
        # DB, never to that slug's own (empty) physical file.
        kb = self.kb
        with _pin_first(), contextlib.ExitStack() as connections:
            seen_db_paths: set[str] = set()
            boards = []
            cards: dict[tuple, list[tuple[int, int]]] = {}
            for board_meta in _list_boards(kb):
                slug = board_meta.get("slug") or kb.DEFAULT_BOARD
                db_path = board_meta.get("db_path")
                try:
                    resolved_db_path = str(Path(db_path).expanduser().resolve()) if db_path else str(kb.kanban_db_path(slug).resolve())
                except Exception:
                    resolved_db_path = f"slug:{slug}"
                if resolved_db_path in seen_db_paths:
                    logger.debug("kanban notifier: skipping duplicate board slug %s for DB %s", slug, resolved_db_path)
                    continue
                seen_db_paths.add(resolved_db_path)
                board = self._open_board(slug, connections)
                if board is not None:
                    conn, subs = board
                    boards.append((slug, conn, subs))
                    _add_pending_wake_spans(conn, subs, cards)
            # A topic can subscribe to multiple boards. Finish the read pass
            # before advancing any cursor, regardless of board order.
            settling = _settling_topics(cards)
            for slug, conn, subs in boards:
                self._claim_board(slug, conn, subs, settling)
        return self.deliveries

    def _board_has_subs(self, slug: str) -> bool:
        """Cheap read-only probe before the writable connect() (schema init, WAL
        sidecars, checkpoints); a probe failure falls back to the writable open."""
        try:
            count = _kbn().count_notify_subs(
                board=slug, notifier_profiles=self.notifier_profiles, include_unowned=self.include_unowned)
        except Exception as exc:
            logger.debug("kanban notifier: read-only subscription probe failed "
                         "for board %s (%s); falling back to writable open", slug, exc)
            return True
        if count == 0:
            logger.debug("kanban notifier: board %s has no subscriptions owned by %s; skipping open",
                         slug, sorted(self.notifier_profiles))
        return count != 0

    def _gc_stale_subs(self, conn: Any, slug: str) -> None:
        """Best-effort stale-sub sweep: a failed sweep never blocks delivery; the next hourly gate retries."""
        try:
            _purged = _kbn().purge_stale_done_notify_subs(conn, max_age_days=self.gc_retention_days)
            if _purged:
                logger.info("kanban notifier: purged %d stale done/blocked-task subscription(s) on board %s (retention %dd)",
                            _purged, slug, self.gc_retention_days)
        except Exception as _gc_exc:
            logger.debug("kanban notifier: stale-sub GC failed for board %s: %s", slug, _gc_exc)

    def _claim_for_sub(self, conn: Any, slug: str, sub: dict) -> Optional[dict]:
        """Claim one subscription's unseen events; None when skipped or nothing new."""
        owner_profile = sub.get("notifier_profile") or None
        platform = (sub.get("platform") or "").lower()
        if platform not in self.active_platforms:
            logger.debug("kanban notifier: subscription for %s on %s skipped; adapter not connected",
                         sub.get("task_id"), platform or "<missing>")
            return None
        from gateway.config import Platform
        if _adapter_for_subscription(self.runner, Platform(platform), sub, owner_profile or self.notifier_profile) is None:
            _warn_anchorless_thread_sub_once(sub, platform)
            return None
        old_cursor, cursor, events = _kbn().claim_unseen_events_for_sub(
            conn, task_id=sub["task_id"], platform=sub["platform"], chat_id=sub["chat_id"],
            thread_id=sub.get("thread_id") or "", kinds=TERMINAL_KINDS,
        )
        # A proven infrastructure loss is retried under its cooldown, not a worker crash. The
        # cursor already moved past it, so dropping it here keeps it off the ticket's alert path
        # while the run keeps its outcome and metadata for audit.
        events = [ev for ev in events
                  if not (ev.kind == "crashed" and (ev.payload or {}).get("infrastructure") is True)]
        result_events = [ev for ev in events if ev.kind == "scheduled" and reportable_event(ev)]
        delivered = _delivered_result(conn, sub) if events else None
        shown = _shown_result(events, int(sub.get("last_shown_event_id") or 0))
        status = _drop_delivered(_latest_status(events), delivered)
        events, carried = status.events, status.carried
        # Plain parks were status evidence only; they never reach the topic.
        events = [ev for ev in events if reportable_event(ev)]
        if not events:
            return None
        # The result this claim newly brings to the topic, if any.
        new_result = next((ev for ev in events if ev.kind == "scheduled"), None) or carried
        task = self.kb.get_task(conn, sub["task_id"])
        logger.debug("kanban notifier: claimed %d event(s) for %s on board %s cursor %s→%s",
                     len(events), sub["task_id"], slug, old_cursor, cursor)
        owner = _kbn().ask_owner_key(conn, sub["task_id"])
        asker = owner is None or owner == (sub["platform"], sub["chat_id"], sub.get("thread_id") or "")
        # The newest result this claim delivers, else the one this destination already has: a later
        # handoff repeating it is not news.
        sent = (new_result.payload or {}).get("result") if new_result else delivered
        return {"sub": sub, "old_cursor": old_cursor, "cursor": cursor, "events": events, "task": task, "board": slug,
                "summaries": _run_summaries(self.kb, conn, events), "asker": asker,
                "reported_result": None if new_result else delivered, "sent_result": sent,
                "carried_result": (carried.payload or {}).get("result") if carried else None,
                "carried_event_id": carried.id if carried else None,
                "carried_artifacts": status.artifacts,
                "shown_result": shown,
                "result_event_id": result_events[-1].id if result_events else None}

    def _open_board(self, slug: str, connections: contextlib.ExitStack) -> Optional[tuple]:
        """Open one subscribed board for the read and claim passes of this tick."""
        if not self._board_has_subs(slug):
            return None
        try:
            conn = _kbc().connect(board=slug)
        except Exception:  # health: allow BLE001 -- connect includes migrations; isolate the board and log the traceback
            logger.exception("kanban notifier: cannot open board %s", slug)
            return None
        connections.callback(conn.close)
        if self.gc_due:
            self._gc_stale_subs(conn, slug)
        # connect() already runs the migration once per process.
        subs = _kbn().list_notify_subs(conn, notifier_profiles=self.notifier_profiles, include_unowned=self.include_unowned)
        return conn, subs

    def _claim_board(self, slug: str, conn: Any, subs: list, settling: set[tuple]) -> None:
        for sub in subs:
            if _wake_topic(sub) in settling:
                continue
            try:
                claimed = self._claim_for_sub(conn, slug, sub)
                if claimed is not None:
                    self.deliveries.append(claimed)
            except Exception:  # health: allow BLE001 -- isolate the subscription and log the traceback
                # One bad subscription must not block the rest of the tick.
                logger.exception("kanban notifier: subscription for %s on board %s failed", sub.get("task_id"), slug)


# Hold fresh wakes until the topic quiets down, including the first notice: a poll can
# land before the rest of a burst. The oldest notice caps the hold during a steady stream.
WAKE_QUIET_SECONDS = 8
WAKE_MAX_HOLD_SECONDS = 30


def _wake_topic(sub: dict) -> Optional[tuple]:
    """The owner topic a wake-capable subscription wakes, or None for a notify-only one."""
    if (sub.get("delivery_mode") or "notify") not in ("notify+wake", "wake"):
        return None
    return ((sub.get("platform") or "").lower(), str(sub.get("chat_id") or ""), str(sub.get("thread_id") or ""),
            sub.get("notifier_profile") or "")


def _add_pending_wake_spans(conn: Any, subs: list, cards: dict[tuple, list[tuple[int, int]]]) -> None:
    """Add one board's unseen wake spans to the tick's topic-wide snapshot."""
    topics = {_sub_key(sub): topic for sub in subs if (topic := _wake_topic(sub)) is not None}
    if not topics:
        return
    try:
        spans = _kbn().pending_event_spans(conn, kinds=_WAKE_KINDS)
    except sqlite3.Error as exc:
        logger.debug("kanban notifier: burst probe failed (%s); delivering without the quiet window", exc)
        return
    for key, span in spans.items():
        if key in topics:
            cards.setdefault(topics[key], []).append(span)


def _settling_topics(cards: dict[tuple, list[tuple[int, int]]]) -> set[tuple]:
    """Topics whose burst of wake notices is still arriving, so their claims wait one more tick."""
    now = time.time()
    settling = set()
    for topic, found in cards.items():
        oldest, newest = min(s[0] for s in found), max(s[1] for s in found)
        if now - newest < WAKE_QUIET_SECONDS and now - oldest < WAKE_MAX_HOLD_SECONDS:
            settling.add(topic)
    if settling:
        logger.debug("kanban notifier: holding %d topic(s) for a settling burst", len(settling))
    return settling


def _sub_key(sub: dict) -> tuple:
    return (sub["task_id"], sub["platform"], sub["chat_id"], sub.get("thread_id") or "")


def _notifier_collect(runner: Any, kb: Any, *, notifier_profile: Optional[str], gc_due: bool, gc_retention_days: int) -> list[dict]:
    """Claim unseen terminal events for every owned subscription on every board.

    Each gateway polls only subscriptions owned by profiles whose adapters it
    hosts; legacy rows without a profile stamp are visible only to the process
    holding the singleton dispatcher lock.
    """
    return _Collector(
        runner, kb, notifier_profile=notifier_profile, gc_due=gc_due, gc_retention_days=gc_retention_days,
    ).collect()


def _run_summaries(kb: Any, conn: Any, events: list) -> dict:
    """``{run_id: full summary}`` for the claimed handoff events, read while the board is open.
    Best-effort: a failed read leaves the wake with the event's first-line summary."""
    try:
        runs = [kb.get_run(conn, ev.run_id) for ev in events
                if ev.kind in ("completed", "review_requested") and ev.run_id is not None]
    except sqlite3.Error as exc:
        logger.debug("kanban notifier: run summaries unavailable (%s); waking with the event summary", exc)
        return {}
    return {run.id: run.summary for run in runs if run is not None and run.summary}


# --- Per-event message formatting: kind -> (msg, wake_handoff, wake_review_detail) ---
# ``None`` for handoff / review_detail leaves the accumulated wake value untouched.


def _payload(ev: Any, key: str) -> Any:
    """Shared "payload present and truthy" read."""
    return ev.payload.get(key) if ev.payload and ev.payload.get(key) else None


def _clip(ev: Any, key: str, msg_key: str, limit: int) -> str:
    """Catalog message ``msg_key`` (``{value}`` placeholder) rendered with the truncated payload
    value, or ``""`` when absent."""
    value = _payload(ev, key)
    return t(msg_key, value=str(value)[:limit]) if value else ""


_NL = "\n{}"


def _first_line(text: str, limit: int) -> str:
    lines = text.strip().splitlines()
    return lines[0][:limit] if lines else text[:limit]


# Longest handoff a single-card wake carries. Comfortably inside the API server's self-post body
# cap, so the wake (whose guidance precedes the handoff) always arrives whole; the rest is on the
# board. Batched wakes use the lower total cap below because every card's handoff shares one body.
WAKE_HANDOFF_LIMIT = 16_000
# api_server normalizes self-post text at 64 KiB. Leave room for provider/request framing so a
# successful non-push self-post cannot silently truncate a later card before its cursor advances.
WAKE_BATCH_TEXT_LIMIT = 60_000


def _full_handoff(ev, n, fallback: str) -> str:
    """The woken session's handoff: the run's full summary (``_run_summaries``), else *fallback*,
    capped at ``WAKE_HANDOFF_LIMIT`` with a pointer to the board for the rest.

    The event payload keeps only the summary's first line (400 chars) so board events and the
    dashboard stream stay small; the chat ping shows a preview. A first-line wake sent the
    creator back to the board for the result it was woken for.
    """
    text = n.summaries.get(ev.run_id) or fallback
    if len(text) <= WAKE_HANDOFF_LIMIT:
        return text
    return text[:WAKE_HANDOFF_LIMIT] + "\n" + t(
        "gateway.kanban.wake.handoff_truncated", limit=WAKE_HANDOFF_LIMIT, task_id=n.task_id)


def _repeats_sent_result(ev, n, summary: str) -> bool:
    """True when a handoff only repeats the pending-review result this destination was sent.

    Compares the full run summary when available, else the event's first line against the
    result's first line, so the passive ping keeps its status line but not a duplicate preview.
    """
    sent = n.d.get("sent_result")
    if not sent:
        return False
    full = n.summaries.get(ev.run_id)
    if full:
        return _same_result(full, sent)
    return _same_result(_first_line(summary, 400), _first_line(str(sent), 400))


def _cap_handoff(text: str, n) -> str:
    if len(text) <= WAKE_HANDOFF_LIMIT:
        return text
    return text[:WAKE_HANDOFF_LIMIT] + "\n" + t(
        "gateway.kanban.wake.handoff_truncated", limit=WAKE_HANDOFF_LIMIT, task_id=n.task_id)


def _carry_result(n, handoff: str, wake_handoff: Optional[str]) -> tuple:
    """Put a result park superseded in the same claim (``_latest_status``) ahead of the handoff
    that replaced it: in the ping preview, and whole (every line, proof included) in the wake.

    A park this topic was already pinged for (its wake then failed and the claim was rewound) keeps
    the whole result for the pending wake but adds nothing to the newer ping."""
    carried = n.d.get("carried_result")
    if not carried:
        return handoff, wake_handoff
    carried = str(carried)
    if wake_handoff and not _same_result(wake_handoff, carried):
        wake_handoff = _cap_handoff(f"{carried}\n\n{wake_handoff}", n)
    else:
        wake_handoff = _cap_handoff(carried, n)
    if _already_shown(n, n.d.get("carried_event_id")) or _same_result(carried, n.d.get("shown_result")):
        return handoff, wake_handoff
    return f"\n{carried[:200]}{handoff}", wake_handoff


def _already_shown(n, event_id: Optional[int]) -> bool:
    """True when a status ping at or after ``event_id`` went out and so carried its content.

    Only status pings move ``last_shown_event_id``; an unrelated ping (a crash, a block) between
    a superseded event and its surviving handoff proves nothing about that content."""
    return bool(event_id) and event_id <= int(n.sub.get("last_shown_event_id") or 0)


def _fmt_completed(ev, n) -> tuple:
    # Prefer the run summary from the event payload; fall back to task.result for legacy rows.
    wake_handoff = preview = None
    payload_summary = _payload(ev, "summary")
    if payload_summary:
        preview = _first_line(str(payload_summary), 200)
        wake_handoff = _full_handoff(ev, n, str(payload_summary))
    elif n.task and n.task.result:
        preview, wake_handoff = _first_line(n.task.result, 160), _full_handoff(ev, n, n.task.result)
    if preview is not None and _repeats_sent_result(ev, n, str(payload_summary or n.task.result)):
        preview = None
    handoff = f"\n{preview}" if preview is not None else ""
    handoff, wake_handoff = _carry_result(n, handoff, wake_handoff)
    return t("gateway.kanban.ping.completed", head=n.head, title=n.title, handoff=handoff), wake_handoff, None


def _fmt_review_requested(ev, n) -> tuple:
    # Implementation done; task moved to the review lane. Carry the handoff
    # into the wake turn like ``completed`` so the reviewer needn't re-read the board.
    handoff = ""
    wake_handoff = None
    summary = _payload(ev, "summary")
    if summary:
        summary = str(summary)
        if not _repeats_sent_result(ev, n, summary):
            handoff = f"\n{summary[:200]}"
        wake_handoff = _full_handoff(ev, n, summary)
    handoff, wake_handoff = _carry_result(n, handoff, wake_handoff)
    return t("gateway.kanban.ping.review_requested", head=n.head, title=n.title, handoff=handoff), wake_handoff, None


def _fmt_scheduled(ev, n) -> tuple:
    # Only reached for a park carrying a verified result (``reportable_event``). The park's
    # ``reason`` is worker continuation context and is never shown.
    result = str(_payload(ev, "result"))
    msg = t("gateway.kanban.ping.scheduled_result", head=n.head, title=n.title, handoff=f"\n{result[:200]}")
    return msg, _full_handoff(ev, n, result), None


def _fmt_changes_requested(ev, n) -> tuple:
    payload = ev.payload or {}
    reason = _safe_review_reason(payload.get("reason"))
    reviewer = _safe_review_reason(payload.get("reviewer"), 48)
    implementer = _safe_review_reason(payload.get("implementer"), 48)
    reason_text = reason or t("gateway.kanban.ping.changes_default_reason")
    provenance = t("gateway.kanban.ping.reviewer_suffix", reviewer=reviewer) if reviewer else ""
    if implementer:
        provenance += t("gateway.kanban.ping.implementer_suffix", implementer=implementer)
    msg = t("gateway.kanban.ping.changes_requested",
            board_tag=n.board_tag, task_id=n.task_id, reason=reason_text, provenance=provenance)
    return msg, None, reason_text


def _fmt_block_loop_detected(ev, n) -> tuple:
    """Re-blocked for the same cause past the limit and routed to `triage`.

    It emits no blocked/status event, so ping loudly here. A repeated-block
    circuit breaker establishes that orchestration attention is needed; it
    does NOT establish that a human decision or owner input exists. Use
    neutral orchestration wording unless the block was typed as a genuine
    owner-input request (`needs_input`, the only kind that carries a concrete
    question for the owner).
    """
    kind = _payload(ev, "kind")
    decision = kind == "needs_input"
    msg = t(
        "gateway.kanban.ping.triage", head=n.head,
        why=t("gateway.kanban.ping.triage_decision" if decision else "gateway.kanban.ping.triage_attention"),
        recurrences=_clip(ev, "recurrences", "gateway.kanban.ping.triage_recurrences", 200),
        reason=_clip(ev, "reason", "gateway.kanban.ping.reason_suffix", 160),
    )
    return msg, None, None


def _fmt_gave_up(ev, n) -> tuple:
    # The dispatcher auto-blocked the task after ``failures`` consecutive non-success attempts
    # (spawn failure, crash, or timeout alike): it is now Blocked and waiting for a human.
    failures = _payload(ev, "failures")
    count = (t("gateway.kanban.ping.failed_n_times", count=int(failures)) if failures
             else t("gateway.kanban.ping.kept_failing"))
    last = _clip(ev, "error", "gateway.kanban.ping.last_error", 160)
    return t("gateway.kanban.ping.gave_up", head=n.head, count=count, last=last, task_id=n.task_id), None, None


def _fmt_timed_out(ev, n) -> tuple:
    limit = int(_payload(ev, "limit_seconds") or 0)
    minutes = max(1, round(limit / 60)) if limit else 0
    span = t("gateway.kanban.ping.limit_minutes", minutes=minutes) if minutes else t("gateway.kanban.ping.limit_generic")
    return t("gateway.kanban.ping.timed_out", head=n.head, span=span), None, None


# archived / unblocked are claimed (so the cursor advances past them) but
# intentionally silent (no formatter), and excluded from _WAKE_KINDS so they
# never wake the creator.
_EVENT_FORMATTERS: dict[str, Callable[[Any, _KanbanNotification], tuple]] = {
    "completed": _fmt_completed,
    "blocked": lambda ev, n: (
        t("gateway.kanban.ping.blocked", head=n.head, reason=_clip(ev, "reason", "gateway.kanban.ping.reason_suffix", 160)),
        None, None,
    ),
    "gave_up": _fmt_gave_up,
    "crashed": lambda ev, n: (t("gateway.kanban.ping.crashed", head=n.head), None, None),
    "timed_out": _fmt_timed_out,
    "status": lambda ev, n: (t("gateway.kanban.ping.status", head=n.head, status=_payload(ev, "status") or ""), None, None),
    "review_requested": _fmt_review_requested,
    "scheduled": _fmt_scheduled,
    "changes_requested": _fmt_changes_requested,
    "block_loop_detected": _fmt_block_loop_detected,
}


# --- Delivery of one claimed batch (one subscription, N events) ---


class _KanbanNotification:
    """Deliver one subscription's claimed events, then settle the cursor.

    Both legs of notify+wake must succeed before settling. Sent pings have a
    separate durable checkpoint so wake retries do not resend them. Admission
    is at-least-once queueing, not an execution or final-response receipt.
    """

    def __init__(self, runner: Any, d: dict, *, platform_cls: Any, sub_fail_counts: dict) -> None:
        self.runner = runner
        self.d = d
        self.platform_cls = platform_cls
        self.sub_fail_counts = sub_fail_counts
        self.sub = sub = d["sub"]
        self.task = task = d["task"]
        self.summaries = d.get("summaries") or {}
        self.board_slug = d.get("board")
        self.platform_str = (sub["platform"] or "").lower()
        self.task_id = sub["task_id"]
        self.sub_profile = sub.get("notifier_profile") or ""
        self.title = (task.title if task else sub["task_id"])[:120]
        self.board_tag = t("gateway.kanban.ping.board_tag", board=self.board_slug) if self.board_slug else ""
        # Attribute the ping to the worker that did the work.
        tag = t("gateway.kanban.ping.assignee_tag", assignee=task.assignee) if task and task.assignee else ""
        self.head = t("gateway.kanban.ping.head", board_tag=self.board_tag, assignee_tag=tag, task_id=self.task_id)
        # The wake self-post path needs the key even when every event was skipped.
        self.sub_key = (sub["task_id"], sub["platform"], sub["chat_id"], sub.get("thread_id") or "")
        mode = sub.get("delivery_mode") or "notify"
        self.wake_agent = mode in ("notify+wake", "wake")
        self.send_passive = mode != "wake"
        # Worker handoff carried into the synthetic wake turn so the woken
        # creator doesn't re-decompose work already on the board.
        self.wake_handoff = self.wake_review_detail = self.session_key = self.synth = ""
        self.plat: Any = None
        self.adapter: Any = None
        self.is_push_adapter = True
        self.wake_kinds: set = set()

    # -- cursor / subscription ops (blocking, run in a fresh-context thread) --

    async def rewind(self) -> None:
        await _to_thread_process_service(
            self.runner._kanban_rewind, self.sub, self.d["cursor"], self.d.get("old_cursor", 0), self.board_slug,
        )

    async def advance(self) -> None:
        await _to_thread_process_service(
            self.runner._kanban_advance, self.sub, self.d["cursor"], self.board_slug, self.d.get("result_event_id"))

    async def unsub(self) -> None:
        await _to_thread_process_service(self.runner._kanban_unsub, self.sub, self.board_slug)

    def clear_failures(self) -> None:
        self.sub_fail_counts.pop(self.sub_key, None)

    async def delivery_failed(self, fmt: str, prefix: tuple, drop_fmt: str, exc: Exception, exc_info: bool) -> None:
        """Bump the failure counter; drop the sub past the limit, else rewind the claim so the next tick retries."""
        fails = self.sub_fail_counts.get(self.sub_key, 0) + 1
        self.sub_fail_counts[self.sub_key] = fails
        logger.warning(fmt, *prefix, fails, MAX_SEND_FAILURES, exc, exc_info=exc_info)
        if fails >= MAX_SEND_FAILURES:
            logger.warning(drop_fmt, self.task_id, self.platform_str, fails)
            await self.unsub()
            self.clear_failures()
        else:
            await self.rewind()

    async def _wake_failed(self, fmt: str, exc: Exception) -> None:
        drop_fmt = "kanban notifier: dropping subscription %s on %s after %d consecutive wake failures"
        await self.delivery_failed(fmt, (self.task_id,), drop_fmt, exc, True)

    # -- formatting --

    def format_event(self, ev: Any) -> Optional[str]:
        """Render one event; accumulates wake handoff/review detail. None → silent kind."""
        formatter = _EVENT_FORMATTERS.get(ev.kind)
        if formatter is None:
            return None
        msg, handoff, review_detail = formatter(ev, self)
        if handoff is not None:
            self.wake_handoff = handoff
        if review_detail is not None:
            self.wake_review_detail = review_detail
        return msg

    def build_wake_text(self) -> None:
        """Set ``wake_kinds`` / ``session_key`` / ``synth`` / ``wake_part`` for the wake paths."""
        task, sub = self.task, self.sub
        self.wake_part = None
        self.wake_kinds = {ev.kind for ev in self.d["events"] if ev.kind in _WAKE_KINDS} if self.wake_agent else set()
        self.wake_diagnostic = all(diagnostic_event(ev) for ev in self.d["events"] if ev.kind in self.wake_kinds)
        if not self.wake_kinds:
            return
        if self.is_push_adapter:
            self.session_key = getattr(task, "session_id", None) or ""
        else:
            # Non-push wakes target sub["chat_id"] (the raw session id the
            # subscriber registered). task.session_id may be a WORKER session
            # for child tasks; use it only for legacy rows.
            self.session_key = sub["chat_id"] or getattr(task, "session_id", None) or ""
        # i18n keys: gateway.kanban.wake.<kind> for each _WAKE_KINDS entry.
        _parts = [t(f"gateway.kanban.wake.{k}") for k in _WAKE_KINDS if k in self.wake_kinds]
        _status = t("gateway.kanban.wake.status_joiner").join(_parts) or t("gateway.kanban.wake.status_default")
        body = t(
            "gateway.kanban.wake.message",
            task_id=sub["task_id"], status=_status, title=self.title,
            assignee=task.assignee if task else "", board=self.board_slug,
        )
        if self.wake_review_detail:
            body += "\n" + t("gateway.kanban.wake.review_detail", reason=self.wake_review_detail)
        carried = self.d.get("carried_result")
        if carried and self.wake_kinds & {"completed", "review_requested"} and not (
                self.send_passive and self.is_push_adapter):
            # Only when no ping carried it here; the whole result is in the handoff below.
            body += "\n" + t("gateway.kanban.wake.result_unsent", result=_first_line(str(carried), 300))
        reported = self.d.get("reported_result")
        if reported and self.wake_kinds & {"completed", "review_requested"}:
            # This topic already got the card's result while work was pending; only news is news.
            body += "\n" + t("gateway.kanban.wake.result_already_reported", result=_first_line(reported, 300))
        self.wake_part = _WakePart(
            task_id=sub["task_id"], body=body, handoff=self.wake_handoff or "",
            quiet=(sub.get("delivery_mode") or "") == "wake",
            diagnostic=self.wake_diagnostic, kinds=frozenset(self.wake_kinds),
            asker=bool(self.d.get("asker", True)),
        )
        self.synth = _render_wake([self.wake_part])

    async def wake_target(self) -> tuple:
        """Use the same key as route admission, not the subscription's sender fields."""
        if not self.is_push_adapter:
            return ("session", id(self.adapter), self.session_key, self._served_wake_profile())
        source = self._push_wake_source()
        async with self._owner_scope():
            key = await asyncio.to_thread(self.runner._session_key_for_source, source)
        self.batch_source = source
        return ("route", id(self.adapter), self.sub_profile, source.scope_id, source.parent_chat_id, key)

    def _log_woke(self, parts: Optional[list] = None) -> None:
        parts = parts or ([self.wake_part] if getattr(self, "wake_part", None) else [])
        kinds = set().union(*(p.kinds for p in parts)) if parts else self.wake_kinds
        if len(parts) <= 1:
            logger.info("kanban notifier: woke agent for %s on %s/%s profile=%s events=%s",
                        self.task_id, self.platform_str, self.sub["chat_id"], self.sub_profile or "default", kinds)
            return
        logger.info("kanban notifier: woke agent once for %d cards (%s) on %s/%s thread=%s profile=%s events=%s",
                    len(parts), ", ".join(p.task_id for p in parts), self.platform_str, self.sub["chat_id"],
                    self.sub.get("thread_id") or "-", self.sub_profile or "default", kinds)

    def _served_wake_profile(self) -> Optional[str]:
        """The subscription's profile when THIS gateway is a multiplexer serving it, else ``None``.

        ``None`` keeps the historical path: a standalone ``hermes -p <name>`` gateway owns its own
        listener and key, so its api_server wakes keep using the HTTP self-post.
        """
        if not self.sub_profile:
            return None
        if not getattr(getattr(self.runner, "config", None), "multiplex_profiles", False):
            return None
        return self.sub_profile

    def _owner_scope(self):
        """Runtime scope of the subscription's profile under multiplex, else a no-op context."""
        runner = self.runner
        served_profile = self._served_wake_profile()
        if not served_profile:
            return contextlib.nullcontext()
        from gateway.run import _async_profile_runtime_scope
        from gateway.session import SessionSource
        source = SessionSource(platform=self.plat, chat_id=self.sub["chat_id"], profile=served_profile)
        return _async_profile_runtime_scope(runner._resolve_profile_home_for_source(source))

    def _push_wake_source(self):
        from gateway.session import SessionSource
        sub = self.sub
        # Rebuild the creator's real session scope from the persisted chat_type:
        # build_session_key() keys DMs differently from group/thread, so a
        # hardcoded "group" mis-routed DM/thread creators into a fresh session.
        # Legacy rows may carry chat_type in delivery_metadata; last resort is
        # "group". A mismatch only degrades to a fresh session.
        # Legacy rows written before the column existed may still carry chat_type in delivery_metadata
        # (#60600 rows) — fall back to that, then to "group" (the historical default that suits the
        # dashboard/group flows). handle_message() get_or_create_session's the target, so a mismatch only
        # ever degrades to a fresh session, never an exception.
        _delivery_meta = sub.get("delivery_metadata") or {}
        _chat_type = str(sub.get("chat_type") or _delivery_meta.get("chat_type") or "").strip()
        _source = SessionSource(
            platform=self.plat, chat_id=sub["chat_id"], chat_type=_chat_type or "group",
            thread_id=sub.get("thread_id") or None, user_id=sub.get("user_id"), user_id_alt=sub.get("user_id_alt"),
            profile=self.sub_profile or None, scope_id=_wake_scope_id(self.adapter, sub),
            parent_chat_id=_delivery_meta.get("parent_chat_id"),
        )
        _source._transport_adapter_ref = weakref.ref(self.adapter)
        return _source

    async def wake(self, parts: Optional[list] = None) -> None:
        """Wake the creator session once for ``parts`` (default: this card's own wake), raising on
        failure: push adapters get a full SessionSource, non-push a raw self-post."""
        from gateway.wake import deliver_wake
        if parts is not None:
            self.wake_diagnostic = all(p.diagnostic for p in parts)
        if not self.is_push_adapter:
            # A served profile's raw-session wake runs in THAT profile's scope, in-process: the
            # shared listener's /p/<profile>/ self-post would need the profile's own
            # API_SERVER_KEY, which a route-only profile legitimately does not have, and an
            # unprefixed self-post would resume the session in the DEFAULT profile's store.
            async with self._owner_scope():
                await deliver_wake(self.adapter, text=self.synth, session_id=self.session_key,
                                   profile=self._served_wake_profile(),
                                   notification_category="diagnostic" if self.wake_diagnostic else "result")
            self._log_woke(parts)
            return
        _source = getattr(self, "batch_source", None) or self._push_wake_source()
        from gateway.run import _async_profile_runtime_scope
        if self.sub_profile and getattr(getattr(self.runner, "config", None), "multiplex_profiles", False):
            from hermes_cli.profiles import profile_exists
            if not profile_exists(self.sub_profile):
                raise RuntimeError(f"Kanban wake profile {self.sub_profile!r} no longer exists")
        async with _async_profile_runtime_scope(self.runner._resolve_profile_home_for_source(_source)):
            await deliver_wake(self.adapter, text=self.synth, session_id=self.session_key, source=_source,
                               notification_category="diagnostic" if self.wake_diagnostic else "result",
                               display_text=self.synth.partition("\n")[0])
        self._log_woke(parts)

    async def _send_event(self, ev: Any, msg: str) -> bool:
        """Send one text ping; raises on adapter exception or SendResult(success=False)."""
        from gateway.warning_notifications import present_notification
        sub, adapter = self.sub, self.adapter
        delivery_metadata = sub.get("delivery_metadata")
        metadata: dict[str, Any] = dict(delivery_metadata) if isinstance(delivery_metadata, dict) else {}
        if sub.get("thread_id") and not metadata.get("thread_id"):
            metadata["thread_id"] = sub["thread_id"]
        _send_res = None
        async def send_ping():
            nonlocal _send_res
            _send_res = await adapter.send(sub["chat_id"], msg, metadata=metadata)
        if not await present_notification(send_ping, platform=self.platform_str, diagnostic=diagnostic_event(ev)):
            return False
        # SendResult(success=False) without an exception is a FAILED delivery
        # (else the event is lost); None / non-SendResult keeps the
        # "no exception == delivered" contract.
        if getattr(_send_res, "success", True) is False:
            raise RuntimeError(f"adapter send() reported failure: {getattr(_send_res, 'error', None) or 'unknown error'}")
        logger.debug("kanban notifier: delivered %s event for %s to %s/%s on board %s",
                     ev.kind, self.task_id, self.platform_str, sub["chat_id"], self.board_slug)
        # Upload artifact paths from the handoff payload / legacy result as
        # native files. Both handoff kinds stage files for exactly this: a
        # review-bound card's files exist precisely so the human sees them at
        # handoff time. Retry exposure matches ``completed`` (the sub cursor is
        # rewound only when a send failed).
        if ev.kind in ("completed", "review_requested"):
            payload = getattr(ev, "payload", None)
            # Files staged by handoffs this claim superseded (``_latest_status``) ride the surviving
            # one, unless their own ping already went out and uploaded them.
            inherited = [p for event_id, paths in self.d.get("carried_artifacts") or ()
                         if not _already_shown(self, event_id) for p in paths]
            if inherited:
                payload = dict(payload or {})
                payload["artifacts"] = [*inherited, *(payload.get("artifacts") or [])]
            try:
                await self.runner._deliver_kanban_artifacts(
                    adapter=adapter, chat_id=sub["chat_id"], metadata=metadata,
                    event_payload=payload, task=self.task,
                )
            except Exception as art_exc:
                logger.debug("kanban notifier: artifact delivery for %s failed: %s", self.task_id, art_exc)
        return True

    async def _send_pings(self) -> bool:
        """Send every text ping; False when a send failed (claim already rewound/dropped)."""
        for ev in self.d["events"]:
            msg = self.format_event(ev)
            if msg is None:
                continue
            # Non-push adapters (api_server) always report SendResult(success=False)
            # from send(); treating that as failure would drop the sub forever and
            # make the wake path unreachable. Skip the doomed send; the self-post
            # IS the delivery and resolves the failure counter.
            if not self.is_push_adapter and self.wake_agent:
                logger.debug(
                    "kanban notifier: adapter %s has no push channel; skipping text ping for %s, relying "
                    "on wake self-post instead", self.platform_str, self.task_id,
                )
                continue
            if not self.send_passive:
                # Wake-only: the wake path is the sole delivery and resolves the counter.
                continue
            if ev.id <= self.sub.get("last_ping_event_id", 0):
                continue
            status_ping = ev.kind in _STATUS_KINDS
            # An earlier attempt of this claim already showed this exact result (its wake was then
            # refused); the wake still carries it, but the topic is not sent it twice.
            repeat = ev.kind == "scheduled" and _same_result(_payload(ev, "result"), self.d.get("shown_result"))
            try:
                if not repeat and await self._send_event(ev, msg) is False:
                    continue
                await _to_thread_process_service(partial(
                    self.runner._kanban_sub_op, self.board_slug, "record_notify_ping", self.sub,
                    event_id=ev.id, shown=status_ping,
                ))
                self.clear_failures()
            except Exception as exc:
                await self.delivery_failed(
                    "kanban notifier: send failed for %s on %s (attempt %d/%d): %s", (self.task_id, self.platform_str),
                    "kanban notifier: dropping subscription %s on %s after %d consecutive send failures", exc, False,
                )
                return False
        return True

    async def prepare(self) -> bool:
        """Send the text pings and render this card's wake parts (``wake_parts``).

        False when the claim is already settled here (advanced, rewound or dropped), so there is
        nothing left to wake or advance.
        """
        self.wake_parts = []
        try:
            self.plat = self.platform_cls(self.platform_str)
        except ValueError:
            await self.advance()
            return False
        # Recheck the exact route after claiming: config/adapters can change between ticks. The
        # recheck reads the served profile's session store for a stateless destination, so it runs
        # off the event loop (the claim path already collects in a worker thread).
        adapter = await asyncio.to_thread(
            _adapter_for_subscription, self.runner, self.plat, self.sub, self.sub_profile or None)
        if adapter is None:
            logger.debug("kanban notifier: adapter %s disconnected before delivery for %s; rewinding claim",
                         self.platform_str, self.task_id)
            await self.rewind()
            return False
        self.adapter = adapter
        from gateway.wake import adapter_supports_push
        self.is_push_adapter = adapter_supports_push(adapter)

        # Pings, artifact uploads (media policy) and the wake text (display.language) all read the
        # SUBSCRIBER profile's config; the notifier thread itself runs in the launch profile's scope.
        from gateway.profile_routing import ProfileRouteRejected
        try:
            owner_scope = self._owner_scope()
        except ProfileRouteRejected as exc:
            # Never ping/wake under the launch profile. A parked profile may be served again; a
            # deleted one counts as a failure so its subscription is eventually dropped.
            from hermes_cli.profiles import profile_exists
            if profile_exists(self.sub_profile):
                await self.rewind()
            else:
                await self.delivery_failed(
                    "kanban notifier: profile of %s on %s is not served (attempt %d/%d): %s",
                    (self.task_id, self.platform_str),
                    "kanban notifier: dropping subscription %s on %s after %d refusals", exc, False)
            return False
        async with owner_scope:
            if not await self._send_pings():
                return False
            # All text pings delivered (or skipped for non-push / wake-only).
            original_events = self.d["events"]
            from gateway.warning_notifications import warning_notifications_enabled
            self.split_categories = split = not warning_notifications_enabled(self.platform_str)
            wake_groups = ([original_events] if not split else [
                [ev for ev in original_events if diagnostic_event(ev)],
                [ev for ev in original_events if not diagnostic_event(ev)],
            ])
            for events in wake_groups:
                if not events:
                    continue
                self.d = {**self.d, "events": events}
                self.wake_handoff = self.wake_review_detail = ""
                for ev in events:
                    self.format_event(ev)
                self.build_wake_text()
                if self.wake_part is not None:
                    self.wake_parts.append(self.wake_part)
            self.d = {**self.d, "events": original_events}
        return True

    async def settle(self, outcome: Optional[BaseException]) -> None:
        """Settle the claim after its wakes: advance on success, rewind or count a failure otherwise."""
        from gateway.wake import WakeNotAccepted
        is_push = self.is_push_adapter
        if isinstance(outcome, WakeNotAccepted):
            # Startup / full queue is not a dead destination. Keep the durable
            # subscription alive regardless of how long admission takes.
            await self.rewind()
            return
        if outcome is not None:
            await self._wake_failed(
                "kanban notifier: wake-only delivery failed for %s (attempt %d/%d): %s" if is_push
                else "kanban notifier: wake self-post failed for %s (attempt %d/%d): %s",
                outcome,
            )
            return
        if self.wake_parts:
            self.clear_failures()
        # Delivery complete: advance the cursor (the dedup mechanism).
        await self.advance()
        if not is_push:
            self.clear_failures()
        # Unsubscribe only on archive; ``done`` is reversible.
        if self.task and self.task.status == "archived":
            await self.unsub()

    async def deliver(self) -> None:
        await deliver_notifications([self])


@dataclass(frozen=True)
class _WakePart:
    """One card's share of a wake turn."""
    task_id: str
    body: str
    handoff: str
    quiet: bool
    diagnostic: bool
    kinds: frozenset
    # Only the ticket's ask owner (see ``ask_owner_key``) may put a question to the user.
    asker: bool = True


def _render_wake_once(parts: list) -> str:
    """Render a wake without applying the batched self-post size limit."""
    guidance = t("gateway.kanban.wake.guidance")
    any_asker = any(p.asker for p in parts)
    if not any_asker:
        guidance += " " + t("gateway.kanban.wake.not_asker_guidance")
    elif all(p.quiet for p in parts):
        # Wake-only: the user saw no status line, so the agent decides what they see.
        guidance += " " + t("gateway.kanban.wake.quiet_guidance")
    if len(parts) == 1:
        part = parts[0]
        text = part.body + "\n\n" + guidance
        if part.handoff:
            text += "\n\n" + t("gateway.kanban.wake.handoff", summary=part.handoff)
        return text
    cards = []
    for part in parts:
        card = part.body
        if any_asker and not part.asker:
            card += "\n" + t("gateway.kanban.wake.not_asker_card")
        if part.handoff:
            card += "\n" + t("gateway.kanban.wake.handoff", summary=part.handoff)
        cards.append(card)
    header = t("gateway.kanban.wake.batch_header", count=len(parts),
               task_ids=", ".join(p.task_id for p in parts))
    return header + "\n\n" + guidance + "\n\n" + "\n\n---\n\n".join(cards)


def _trim_wake_handoffs(parts: list, limit: int) -> list:
    """Keep every card's status while fitting each handoff under *limit* characters."""
    trimmed = []
    for part in parts:
        handoff = part.handoff
        if len(handoff) > limit:
            marker = t("gateway.kanban.wake.handoff_truncated", limit=limit, task_id=part.task_id)
            handoff = (handoff[:limit - len(marker) - 1] + "\n" + marker) if limit > len(marker) else ""
        trimmed.append(dataclass_replace(part, handoff=handoff))
    return trimmed


def _render_wake(parts: list) -> str:
    """Render one wake turn, bounding batched text before a non-push self-post can cut it.

    The API server normalizes self-post text at 64 KiB. A successful request therefore cannot be
    treated as proof that a large batch arrived whole. Keep the card bodies and IDs intact, and
    shorten only long handoffs until the complete batch fits the notifier's safety margin.
    """
    text = _render_wake_once(parts)
    if len(parts) <= 1 or len(text) <= WAKE_BATCH_TEXT_LIMIT:
        return text
    low, high = 0, WAKE_HANDOFF_LIMIT
    best = _trim_wake_handoffs(parts, 0)
    if len(_render_wake_once(best)) > WAKE_BATCH_TEXT_LIMIT:
        # Even without handoffs, review details can fill the budget. Keep all
        # IDs and status lines, and let the receiving agent read the cards.
        best = [dataclass_replace(p, body=p.body.split("\n", 1)[0]) for p in best]
        return _render_wake_once(best)
    while low <= high:
        mid = (low + high) // 2
        candidate_parts = _trim_wake_handoffs(parts, mid)
        candidate = _render_wake_once(candidate_parts)
        if len(candidate) <= WAKE_BATCH_TEXT_LIMIT:
            best = candidate_parts
            low = mid + 1
        else:
            high = mid - 1
    return _render_wake_once(best)


def _render_wake_batches(members: list, *, push: bool):
    parts = [part for _, part in members]
    text = _render_wake(parts)
    if not push and len(parts) > 1 and len(text) > WAKE_BATCH_TEXT_LIMIT:
        # The compact card list itself doesn't fit. Prefer the fewest turns we
        # can reasonably send over silently cutting cards at the transport.
        middle = len(members) // 2
        yield from _render_wake_batches(members[:middle], push=push)
        yield from _render_wake_batches(members[middle:], push=push)
    else:
        yield members, parts, text


async def deliver_notifications(notifications: list) -> None:
    """Deliver one tick's claimed cards: the pings per card, then ONE wake per destination.

    A burst of status notices for one topic (a lock storm crashing many cards) used to run one
    agent turn per card, each queued ahead of the person's next message. Cards whose wakes land
    on the same target in the same tick now share one turn that lists every card; a card whose
    platform splits diagnostics from results keeps that split. Each card's cursor still settles on
    its own: a failed shared wake rewinds (or counts a failure for) every card in it.
    """
    ready = []
    for n in notifications:
        try:
            if await n.prepare():
                ready.append(n)
        except Exception as exc:  # health: allow BLE001 -- per-card isolation; logged with traceback below
            # One bad card must not strand the rest of the tick; it retries under the failure cap.
            logger.exception("kanban notifier: preparing %s failed", n.task_id)
            with contextlib.suppress(Exception):
                await n._wake_failed("kanban notifier: delivery failed for %s (attempt %d/%d): %s", exc)
    groups: dict[tuple, list] = {}
    outcomes: dict[int, Optional[BaseException]] = {}
    for n in ready:
        if not n.wake_parts:
            continue
        try:
            target = await n.wake_target()
        except Exception as exc:  # health: allow BLE001 -- settled like a wake delivery failure
            outcomes[id(n)] = exc
            continue
        for part in n.wake_parts:
            category = part.diagnostic if n.split_categories else None
            groups.setdefault((target, category), []).append((n, part))
    for members in groups.values():
        lead = members[0][0]
        try:
            # The text reads the subscriber profile's display.language, like the pings.
            async with lead._owner_scope():
                batches = list(_render_wake_batches(members, push=lead.is_push_adapter))
        except Exception as exc:  # health: allow BLE001 -- handed to settle(), which logs and retries each card
            for n, _ in members:
                outcomes.setdefault(id(n), exc)
            continue
        for batch, parts, text in batches:
            lead = batch[0][0]
            try:
                lead.synth = text
                await lead.wake(parts)
            except Exception as exc:  # health: allow BLE001 -- failed batch members retry in settle()
                for n, _ in batch:
                    outcomes.setdefault(id(n), exc)
    for n in ready:
        try:
            await n.settle(outcomes.get(id(n)))
        except Exception:  # health: allow BLE001 -- per-card isolation; logged with traceback
            logger.exception("kanban notifier: settling %s failed", n.task_id)
