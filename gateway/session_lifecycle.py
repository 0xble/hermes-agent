"""SessionStore explicit suspension, crash-recovery markers, pruning and shared clock/id helpers."""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone, UTC
from typing import TYPE_CHECKING, Any, Optional

from gateway.session_persistence import _apply_to_held_row, _held_row_entry
from persistence.conversation.sessions import parse_model_config
from session_rules.session_ids import new_session_id

if TYPE_CHECKING:
    from gateway.session import SessionEntry, SessionSource

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.session")


def _now() -> datetime:
    """Return the current local time."""
    return datetime.now()


def _local_naive(stamp: datetime) -> datetime:
    """Match the store clock when reading or receiving an attended activity stamp."""
    return datetime.fromtimestamp(stamp.timestamp()) if stamp.tzinfo is not None else stamp


def _new_session_id(now: datetime) -> str:
    return new_session_id(now, hex_len=8)


def _local_iso(stamp: datetime) -> str:
    """Preserve the repeated local hour, which an offset-free ISO string loses."""
    return (stamp.astimezone() if stamp.fold else stamp).isoformat()


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _parse_iso(value) -> Optional[datetime]:
    """``datetime.fromisoformat`` that returns None for empty/malformed input."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


# Auto-continue freshness window (1 hour) after the ``resume_pending`` mark; ``gateway/run.py``
# bridges config.yaml ``agent.gateway_auto_continue_freshness`` into the env var at startup.
_AUTO_CONTINUE_FRESHNESS_SECS_DEFAULT = 60 * 60


# Set on a delegate subagent's row a user explicitly switched a chat onto (``/resume <child> --all``,
# handoff). ``_delegate_from`` stays: it is lineage (compression continuations, the running worker's
# publish check), not a routing flag; this marker alone tells the route guard the user chose the row.
CHAT_ADOPTED_MARKER = "_chat_adopted"


def is_delegate_child_row(row: dict) -> bool:
    """A subagent's row no chat owns: never a chat's route or topic-binding target, and an explicit switch
    onto one adopts it. Marked by ``_delegate_from``, or created by a subagent (``created_source`` survives
    the peer stamp that relabels ``source``). A ``chat_owned`` row stays routable (peer recovery's
    ``_DELEGATE_CHILD_EXCLUSION_SQL`` applies the same rule, except to a ``false`` / ``null`` marker)."""
    config = parse_model_config(row.get("model_config"))
    return (bool(config.get("_delegate_from")) or row.get("created_source") == "subagent") and not chat_owned(config)


def chat_owned(config: dict) -> bool:
    """A /new continuation, or a row the user switched a chat onto: the chat's own conversation."""
    return "_reset_from" in config or bool(config.get(CHAT_ADOPTED_MARKER))


def auto_continue_freshness_window() -> float:
    """Resume-scheduler freshness window; stale automation never discards the transcript."""
    raw = os.environ.get("HERMES_AUTO_CONTINUE_FRESHNESS")
    try:
        return float(raw) if raw else float(_AUTO_CONTINUE_FRESHNESS_SECS_DEFAULT)
    except (TypeError, ValueError):
        return float(_AUTO_CONTINUE_FRESHNESS_SECS_DEFAULT)


class SessionLifecycleMixin:
    """SessionStore explicit boundaries and crash-recovery markers."""

    if TYPE_CHECKING:
        _lock: Any
        _entries: dict[str, Any]
        _rows_pending: set[str]
        def _lazy(self, name: str, factory: Any) -> Any: ...
        def _ensure_loaded(self) -> None: ...
        def _ensure_loaded_locked(self) -> None: ...
        def _save(self) -> None: ...
        def _save_entry(self, session_key: str, *, entry_data: Optional[dict[str, Any]] = None, lock_held: bool = False, revision: Optional[int] = None) -> bool: ...
        def _persist_entry_candidate(self, session_key: str, prepare_locked: Any, publish_locked: Any) -> bool: ...
        def _routing_data_locked(self) -> dict[str, Any]: ...
        def _routing_save_locked(self, *replaced: str) -> tuple[dict[str, Any], int]: ...
        def _next_full_snapshot_generation_locked(self) -> int: ...
        def _persist_routing_data(self, data: dict[str, Any], generation: int) -> bool: ...
        def _drop_routes_locked(self, keys: list[str]) -> None: ...
        def _has_active_processes_safe(self, session_key: str, *, context: str) -> bool: ...

    def _is_session_ended_in_db(self, session_id: str, session_key: Optional[str] = None) -> bool:
        """True iff state.db says the session is gone: ended (non-null end_reason), hard-deleted
        (no row in a readable owning DB), or a delegate subagent's row (never a chat's route). No DB or a DB error -> False (same failure mode as
        ``_prune_stale_sessions_locked``). Lets routing self-heal a session finalized or deleted
        while the gateway stays alive. Store resolved from the owning profile.

        Used by ``get_or_create_session`` to self-heal at routing time: ``_prune_stale_sessions_locked``
        only runs at startup, so a session ended in the DB while the gateway stays alive (any path that
        finalizes the row without clearing sessions.json) would otherwise be reused as a live routing key
        and silently swallow every subsequent message until the next restart (#54878 — the live-gateway
        variant of #52804/FM9). A hard delete is the same shape one step further: the row is GONE, not
        merely ended, and reusing the route makes run_agent's INSERT OR IGNORE resurrect the deleted
        session with its old id (#42422) — so a missing row is treated exactly like an ended one. DB
        errors are non-fatal — never block routing on a failed lookup.
        The store is resolved from the row's owning profile rather than the ambient scope: an unscoped
        background writer keeps its own copy of the same session, and comparing against that copy reports a
        live session as ended (#66887).

        Pass *session_key* when the owning key is known but the id may have left the routing index:
        after the self-heal re-homes the key, the id has no owner and would resolve to the launch
        store, which never holds a routed profile's rows (#118862).
        """
        with self._lock:
            if session_id in self._rows_pending:
                # A route transition published this id and has not inserted/reopened its row yet
                # (a /new racing a turn that resolves the route as it finishes): healing it here
                # would hand the route back to the conversation the user just left.
                return False
        answered, row = self._owned_row(session_id, session_key)
        if not answered:
            return False
        # A delegate subagent's row is never a chat's conversation: a route left naming one (written while
        # the subagent captured the thread, #138210) is stale, so recovery hands the chat back to its owner.
        return row is None or row.end_reason is not None or is_delegate_child_row(row.as_session_row())

    def _is_delegate_child_in_db(self, session_id: str, session_key: Optional[str] = None) -> bool:
        """True when *session_id*'s row exists and is a subagent's row no chat owns (``is_delegate_child_row``).
        No DB, a DB error or a missing row -> False."""
        answered, row = self._owned_row(session_id, session_key)
        return answered and row is not None and is_delegate_child_row(row.as_session_row())

    def _owned_row(self, session_id: str, session_key: Optional[str]):
        """``(True, row)`` once the owning profile's store answered (``row`` None = hard-deleted), else
        ``(False, None)`` (no store, no id, or a DB error)."""
        store = self._persistence_for_key(session_key) if session_key else self._persistence_for_session_id(session_id)
        if not store or not session_id:
            return False, None
        try:
            return True, store.sessions.get(session_id)
        except Exception:  # never block routing on a failed lookup
            logger.debug("Route row lookup failed for %s", session_id, exc_info=True)
            return False, None

    def _local_receipt_target(self, entry: Optional[SessionEntry]) -> Optional[str]:
        """The physical target the authority's receipt names for *entry*'s local route, else None
        (not a local route, no receipt, or the receipt belongs to another route).

        Such a route moves only through the authority (compression and reset advance the receipt
        and the route in one transaction), and its first admitted turn reopens a stamped row
        (``reopen_local_session``). A row stamped ended (a viewer's ``ws_orphan_reap``) is
        therefore never a stale route: dropping it minted a replacement id the authority refuses
        (``admission_conflict``) and stranded the conversation (#140642)."""
        origin = getattr(entry, "origin", None)
        if origin is None or getattr(origin, "platform", None) is None or origin.platform.value != "local":
            return None
        store = self._persistence_for_key(entry.session_key)
        if store is None:
            return None
        from persistence.core.errors import STORE_FAILURES, AuthorityRefusal
        try:
            receipt = store.bindings.receipt(str(origin.chat_id))
            if receipt.route != entry.session_key:
                return None
            return str(receipt.entry["session_id"]) or None
        except (AuthorityRefusal, *STORE_FAILURES, KeyError, TypeError, AttributeError):
            return None

    def _api_bound(self, entry: Optional[SessionEntry]) -> bool:
        """*entry*'s API route is the one its binding receipt names (``bind_api_session``). Like a
        local receipt route it moves only through the authority, and its next admitted turn reopens a
        stamped row (``reopen_api_session``): replacing it forked the caller's conversation onto a
        minted id every later run on it refused (``admission_conflict``)."""
        origin = getattr(entry, "origin", None)
        if origin is None or getattr(origin, "platform", None) is None or origin.platform.value != "api_server":
            return False
        store = self._persistence_for_key(entry.session_key)
        if store is None:
            return False
        from persistence.core.errors import STORE_FAILURES
        try:
            binding = store.bindings.api_binding(str(origin.chat_id))
            return binding is not None and binding.entry["session_key"] == entry.session_key
        except (*STORE_FAILURES, ValueError, KeyError, TypeError):
            return False

    def _route_reset_reason(self, entry: SessionEntry) -> Optional[str]:
        """Only explicit suspension replaces a routed conversation; time never does."""
        return "suspended" if entry.suspended else None

    def _update_entry(self, session_key: str, mutate, *, metadata_only: bool = False) -> bool:
        """Apply ``mutate(entry)`` under ``_lock`` and full-save outside ``_lock``; False when the
        entry is missing or *mutate* returned False (nothing to persist)."""
        if metadata_only:
            return self._update_entry_metadata(session_key, mutate)
        self._ensure_loaded()
        with self._lock:
            entry = self._entries.get(session_key)
            if entry is None or mutate(entry) is False:
                return False
            needs_reconcile = (
                not getattr(self, "_routing_db_loaded", False)
                and getattr(self, "_routing_fallback_baseline", None) is not None
            )
            data = None if needs_reconcile else self._routing_data_locked()
            generation = 0 if needs_reconcile else self._next_full_snapshot_generation_locked()
        if needs_reconcile:
            # Reconcile recovered state.db off-lock before a full-index write so DB-only routes
            # are never erased if state.db recovered after startup fallback.
            self._ensure_loaded()
            with self._lock:
                data = self._routing_data_locked()
                generation = self._next_full_snapshot_generation_locked()
        assert data is not None
        self._persist_routing_data(data, generation)
        return True

    def _update_entry_metadata(self, session_key: str, mutate) -> bool:
        """``_update_entry`` that saves only the key's current row after releasing ``_lock``, as
        ``update_session`` does; that row save leaves the sessions.json mirror as it was, while its
        full-rewrite fallback (no state.db, failed upsert) can refresh it. A failed save raises. If a
        reset replaced the entry before the save, the replacement's row is saved; if the key is
        gone, nothing is."""
        self._ensure_loaded()
        with self._lock:
            entry = self._entries.get(session_key)
            if entry is None or mutate(entry) is False:
                return False
        self._save_entry(session_key)
        return True

    def _update_all_entries_locked(self, mutate) -> int:
        """Apply ``mutate(entry) -> bool`` to every entry under ``_lock``; save once if any
        returned True. Returns the count that did."""
        with self._lock:
            self._ensure_loaded_locked()
            changed = sum(1 for entry in self._entries.values() if mutate(entry))
            held = getattr(self, "_unparsed_routes", None) or {}
            for key, data in list(held.items()):  # a held row gets the verdict now, on disk too
                updated = _apply_to_held_row(data, mutate)
                if updated is not None:
                    held[key], changed = updated, changed + 1
            if changed:
                self._save()
        return changed

    def suspend_session(self, session_key: str) -> bool:
        """Mark a session suspended so it auto-resets on next access (/stop). True if it existed.

        Used by ``/stop`` to prevent stuck sessions from being resumed after a gateway restart (#7536).
        """
        return self._update_entry(session_key, lambda e: setattr(e, "suspended", True))

    def _persist_turn_marker(
        self, session_key: str, token: Optional[str], started_at: Optional[datetime],
        *, human: bool = True, person_input: Optional[bool] = None, expected_token: Optional[str] = None,
    ) -> bool:
        """Persist the active-turn pair outside ``_lock`` BEFORE publishing it in memory."""
        def _prepare(entry: SessionEntry):
            if expected_token is not None and entry.active_turn_token != expected_token:
                return ("abort", None, None)
            candidate = entry.to_dict()
            candidate["active_turn_token"] = token
            candidate["active_turn_started_at"] = _iso(started_at)
            candidate["active_turn_human"] = bool(human)
            candidate["active_turn_person_input"] = person_input
            if token:
                from gateway.config import is_zero_cut_handover_enabled
                if is_zero_cut_handover_enabled(getattr(self, "config", None)):
                    from gateway.gateway_slot import effective_gateway_slot
                    candidate["active_turn_owner_pid"] = os.getpid()
                    candidate["active_turn_owner_slot"] = effective_gateway_slot(getattr(self, "config", None))
            else:
                candidate.pop("active_turn_owner_pid", None)
                candidate.pop("active_turn_owner_slot", None)
            touched = _now() if started_at is not None else None
            if touched is not None:
                # Keeps the legacy 120s startup heuristic working for an older binary during a
                # rolling downgrade/upgrade window.
                candidate["updated_at"] = _local_iso(touched)
            return ("write", candidate, (touched, candidate.get("active_turn_owner_pid"), candidate.get("active_turn_owner_slot")))

        def _publish(current: SessionEntry, marker) -> bool:
            touched, owner_pid, owner_slot = marker
            if expected_token is not None and current.active_turn_token != expected_token:
                return False
            current.active_turn_token = token
            current.active_turn_started_at = started_at
            current.active_turn_human = bool(human)
            current.active_turn_person_input = person_input
            current.active_turn_owner_pid = owner_pid
            current.active_turn_owner_slot = owner_slot
            if touched is not None:
                current.updated_at = touched
            return True

        return self._persist_entry_candidate(session_key, _prepare, _publish)

    def mark_turn_active(self, session_key: str, *, human: bool = True, person_input: Optional[bool] = None) -> Optional[str]:
        """Persist exact ownership of the running agent turn; returns the opaque token for
        :meth:`clear_turn_active`. Re-marking replaces the previous token so a stale asynchronous
        unwind cannot clear a newer turn."""
        token = uuid.uuid4().hex
        # Aware UTC, unlike the local wall clock elsewhere: the next process compares it with
        # epoch transcript timestamps and may run in another zone (DST, container vs unit TZ).
        return token if self._persist_turn_marker(session_key, token, datetime.now(UTC), human=human, person_input=person_input) else None

    def clear_turn_active(self, session_key: str, token: str) -> bool:
        """Compare-and-swap clear an active-turn marker; ``False`` when the entry disappeared or a
        newer turn owns it."""
        return self._persist_turn_marker(session_key, None, None, expected_token=token)

    def update_turn_person_input(self, session_key: str, token: Optional[str], person_input: bool) -> bool:
        """Re-judge who can resend the turn *token* owns (an in-band hand-off, a person's steer),
        leaving its ownership, start time and attended-progress flag as they were."""
        def _resume_marked(entry: SessionEntry) -> bool:
            # A shutdown pre-marked this same turn for resume before draining; crash recovery keeps
            # that marker's verdict, so it follows the re-judgement too.
            return bool(entry.resume_pending and entry.resume_turn_id == token)

        def _prepare(entry: SessionEntry):
            if not token or entry.active_turn_token != token:
                return ("abort", None, None)
            resume = _resume_marked(entry)
            if entry.active_turn_person_input is person_input and (
                    not resume or entry.resume_person_input is person_input):
                return ("noop", None, None)
            candidate = entry.to_dict()
            candidate["active_turn_person_input"] = person_input
            if resume:
                candidate["resume_person_input"] = person_input
            return ("write", candidate, None)

        def _publish(current: SessionEntry, _state) -> bool:
            if current.active_turn_token != token:
                return False
            if _resume_marked(current):
                current.resume_person_input = person_input
            current.active_turn_person_input = person_input
            return True

        return self._persist_entry_candidate(session_key, _prepare, _publish)

    def record_progress_card(self, session_key: str, chat_id: str, message_id: str) -> bool:
        """Durably note a temporary progress card as sent, owned by this process."""
        card = {"chat_id": str(chat_id), "message_id": str(message_id), "pid": os.getpid()}
        return self._replace_progress_cards(session_key, lambda cards: cards + [card])

    def forget_progress_cards(self, session_key: str, chat_id: str, message_ids) -> bool:
        """Drop the record of cards whose cleanup has run (or that a failed run keeps on purpose)."""
        gone = {(str(chat_id), str(mid)) for mid in message_ids}
        return self._replace_progress_cards(
            session_key, lambda cards: [c for c in cards if (c["chat_id"], c["message_id"]) not in gone])

    def settle_swept_progress_cards(self, session_key: str, chat_id: str, outcome: dict, max_attempts: int) -> bool:
        """Apply one boot delete attempt (``{message_id: deleted}``): drop the deleted cards and count
        a failed attempt on the rest, dropping a card once ``max_attempts`` deletes have failed. A
        flood refusal reports every id as not deleted, so a single failure is no reason to forget."""
        def change(cards):
            kept = []
            for card in cards:
                done = outcome.get(card["message_id"]) if card["chat_id"] == str(chat_id) else None
                if done is None:
                    kept.append(card)
                elif not done and (attempts := int(card.get("attempts") or 0) + 1) < max_attempts:
                    kept.append({**card, "attempts": attempts})
            return kept
        return self._replace_progress_cards(session_key, change)

    def _replace_progress_cards(self, session_key: str, change) -> bool:
        """Persist ``change(cards)`` before publishing it, through the single-entry fast save."""
        def prepare(entry):
            cards = change(list(entry.progress_cards))
            if cards == entry.progress_cards:
                return ("abort", None, None)
            return ("write", {**entry.to_dict(), "progress_cards": cards}, cards)

        def publish(entry, cards):
            entry.progress_cards = cards
            return True

        return self._persist_entry_candidate(session_key, prepare, publish)

    def orphan_progress_cards(self) -> list[tuple[str, SessionSource, str, list[str]]]:
        """``(session_key, origin, chat_id, message_ids)`` for recorded cards whose owning process
        is gone. A live owner (this process, or a zero-cut predecessor still finishing its turns)
        still holds the cleanup callback, so its cards are left to it."""
        from gateway.status import _pid_exists
        self._ensure_loaded()
        with self._lock:
            recorded = [(key, e.origin, list(e.progress_cards)) for key, e in self._entries.items()
                        if e.progress_cards and e.origin is not None]
        live: dict = {}
        orphans: dict = {}
        for key, origin, cards in recorded:
            for card in cards:
                pid = card.get("pid")
                if isinstance(pid, int) and pid > 0:
                    if pid not in live:
                        live[pid] = _pid_exists(pid)
                    if live[pid]:
                        continue
                orphans.setdefault((key, card["chat_id"]), (origin, []))[1].append(card["message_id"])
        return [(key, origin, chat_id, mids) for (key, chat_id), (origin, mids) in orphans.items()]

    def recover_interrupted_turns(self, max_age_seconds: int = 60 * 60) -> int:
        """Promote crash-left turn markers into ``resume_pending`` (unclean startup only).
        Old/invalid markers are cleared without resuming; suspended sessions are never re-armed.
        Returns the number of newly promoted sessions."""
        now, epoch_now = _now(), time.time()
        promoted = 0

        def _promote(entry: SessionEntry) -> bool:
            nonlocal promoted
            if not entry.active_turn_token:
                return False
            started_at = entry.active_turn_started_at
            # Epoch arithmetic: a pre-upgrade naive marker reads as local time, an aware one exactly.
            marker_is_stale = started_at is None or (
                max_age_seconds > 0 and epoch_now - started_at.timestamp() > max_age_seconds
            )
            if not marker_is_stale and not entry.suspended:
                if entry.resume_pending:
                    # A drain-timeout marker is more specific when it belongs to this same turn.
                    # An auto-resumed successor owns a new active token, so it needs its own
                    # append-only interruption marker while the predecessor's note remains intact.
                    same_turn = (
                        entry.resume_turn_id is None
                        or entry.resume_turn_id == entry.active_turn_token
                    )
                    if same_turn:
                        if entry.last_resume_marked_at is None:
                            entry.last_resume_marked_at = now
                    else:
                        entry.resume_reason = "restart_interrupted"
                        entry.resume_marker_token = uuid.uuid4().hex
                        entry.resume_predecessor_turn_id = entry.resume_turn_id
                        entry.resume_turn_id = entry.active_turn_token
                        entry.resume_human = bool(entry.active_turn_human)
                        entry.resume_person_input = entry.active_turn_person_input
                        entry.restart_note_reconcile_attempts = 0
                        entry.last_resume_marked_at = now
                        promoted += 1
                else:
                    entry.resume_pending = True
                    entry.resume_reason = "restart_interrupted"
                    entry.resume_marker_token = uuid.uuid4().hex
                    entry.resume_predecessor_turn_id = None
                    entry.resume_turn_id = entry.active_turn_token
                    entry.resume_human = bool(entry.active_turn_human)
                    entry.resume_person_input = entry.active_turn_person_input
                    # Notes are append-only: a newly discovered interruption gets a new marker
                    # and never reuses, clears, or replaces a predecessor's visible note.
                    entry.restart_note_reconcile_attempts = 0
                    entry.last_resume_marked_at = now  # freshness starts at discovery
                    promoted += 1
            entry.active_turn_token = None
            entry.active_turn_started_at = None
            entry.active_turn_person_input = None
            entry.active_turn_owner_pid = None
            entry.active_turn_owner_slot = None
            return True

        self._update_all_entries_locked(_promote)
        return promoted

    def discard_active_turn_markers(self) -> int:
        """Clear orphan turn markers after a verified clean shutdown."""
        def _discard(entry: SessionEntry) -> bool:
            if not entry.active_turn_token and entry.active_turn_started_at is None:
                return False
            entry.active_turn_token = None
            entry.active_turn_started_at = None
            entry.active_turn_person_input = None
            entry.active_turn_owner_pid = None
            entry.active_turn_owner_slot = None
            return True
        return self._update_all_entries_locked(_discard)

    def mark_resume_pending(
        self, session_key: str, reason: str = "restart_timeout", *,
        turn_id: Optional[str] = None, human: bool = True,
    ) -> bool:
        """Mark a session resumable after an interruption; True for an eligible entry,
        even when its exact same-turn marker was already durable."""
        return bool(self.mark_resume_pending_many([(session_key, turn_id, human)], reason))

    def mark_resume_pending_many(
        self, markers: list[tuple[str, Optional[str], bool] | tuple[str, Optional[str], bool, bool]],
        reason: str = "restart_timeout",
    ) -> list[str]:
        """Durably mark ``(key, turn_id, human[, person_input])`` requests with one off-lock full save.

        Return every eligible key, including unchanged same-turn markers: interruption
        notes are owed independently of whether this pass needed to write. Tokenless
        legacy marks still get a fresh marker, preserving their conditional-clear CAS.
        The existing full-save path captures one generation and preserves routing-home
        ownership, stale-writer ordering, and the state.db + sessions.json contract.
        """
        if not markers:
            return []
        self._ensure_loaded()
        # A concurrent same-turn re-mark must not report a no-op before the first save settles.
        with self._lock:
            marker_lock = self._lazy("_resume_marker_lock", threading.Lock)
        with marker_lock:
            return self._persist_resume_markers(markers, reason)

    def _persist_resume_markers(self, markers, reason) -> list[str]:
        fields = ("resume_pending", "resume_reason", "resume_human", "resume_person_input", "resume_marker_token",
                  "resume_turn_id", "resume_predecessor_turn_id", "last_resume_marked_at")
        marked, previous = [], []
        try:
            with self._lock:
                for marker in markers:
                    session_key, turn_id, human = marker[:3]
                    entry = self._entries.get(session_key)
                    if entry is None or entry.suspended:
                        continue  # never override an explicit suspension (hard forced-wipe)
                    marked.append(session_key)
                    human = bool(human)
                    same_turn = bool(turn_id and entry.resume_pending and entry.resume_turn_id == turn_id)
                    previous_resume_turn_id = entry.resume_turn_id if entry.resume_pending else None
                    person_input = marker[3] if len(marker) == 4 else None
                    if (same_turn and entry.resume_reason == reason and entry.resume_human == human
                            and entry.resume_person_input == person_input):
                        continue
                    before = tuple(getattr(entry, key) for key in fields)
                    entry.resume_pending = True
                    entry.resume_reason = reason
                    entry.resume_human = human
                    entry.resume_person_input = person_input
                    if not same_turn:
                        entry.resume_marker_token = uuid.uuid4().hex
                        entry.resume_predecessor_turn_id = previous_resume_turn_id
                        entry.resume_turn_id = turn_id
                        # A successor owns a new note; predecessor records stay durable and visible.
                        entry.last_resume_marked_at = _now()
                    previous.append((entry, before, tuple(getattr(entry, key) for key in fields)))
                if not previous:
                    return marked
                snapshot = self._routing_save_locked()
            self._persist_routing_data(*snapshot)
        except Exception:
            # Roll back only our marker. A clear or route change while the save ran wins.
            with self._lock:
                for entry, before, written in reversed(previous):
                    if (self._entries.get(entry.session_key) is entry
                            and tuple(getattr(entry, key) for key in fields) == written):
                        for key, value in zip(fields, before):
                            setattr(entry, key, value)
            raise
        return marked

    def get_resume_pending_marker(self, session_key: str) -> Optional[tuple]:
        """Snapshot the current marker before an interrupt can yield to a successor."""
        with self._lock:
            entry = self._entry_locked(session_key)
            if entry is None or not entry.resume_pending:
                return None
            return (entry.session_id, entry.resume_marker_token, entry.last_resume_marked_at)

    def _note_records_locked(self, entry: SessionEntry) -> list[dict]:
        """Return append-only note records, migrating the pre-policy single-note fields."""
        records = getattr(entry, "restart_notes", None)
        if not isinstance(records, list):
            records = []
            entry.restart_notes = records
        if not records and entry.restart_note_message_id and entry.restart_note_marker_token:
            records.append({
                "session_id": entry.session_id,
                "marker_token": entry.restart_note_marker_token,
                "turn_id": entry.restart_note_turn_id,
                "marked_at": entry.restart_note_marked_at or entry.last_resume_marked_at,
                "message_id": entry.restart_note_message_id,
            })
        return records

    @staticmethod
    def _note_tuple(entry: SessionEntry, record: dict) -> tuple:
        return (
            entry.session_id,
            record.get("marker_token"),
            record.get("marked_at"),
            record.get("message_id"),
        )

    def _sync_legacy_note_fields(self, entry: SessionEntry) -> None:
        """Keep old single-note attributes as a read-compatible view of the newest record."""
        records = self._note_records_locked(entry)
        if not records:
            entry.restart_note_message_id = None
            entry.restart_note_marker_token = None
            entry.restart_note_turn_id = None
            entry.restart_note_marked_at = None
            return
        latest = records[-1]
        entry.restart_note_message_id = latest.get("message_id")
        entry.restart_note_marker_token = latest.get("marker_token")
        entry.restart_note_turn_id = latest.get("turn_id")
        entry.restart_note_marked_at = latest.get("marked_at")

    def _find_note_record_locked(self, entry: SessionEntry, marker: Optional[tuple]) -> Optional[dict]:
        records = self._note_records_locked(entry)
        if marker is None:
            return records[-1] if records else None
        for record in reversed(records):
            if self._note_tuple(entry, record)[:3] == tuple(marker[:3]):
                return record
        return None

    def claim_restart_note(
        self, session_key: str, *, expected_marker: Optional[tuple] = None,
        reclaim_pending: bool = False,
    ) -> bool:
        """Atomically reserve one note send for an interruption marker.

        A missing record is claimed as ``pending:<token>``.  A pending claim may be
        reclaimed only when ``reclaim_pending`` is true, because no send has started
        yet.  ``sending:<token>`` and real message ids are terminal: the transport may
        have seen the request, so neither may be reclaimed or sent again.
        """
        def _apply(entry: SessionEntry):
            if not entry.resume_pending:
                return False
            current = (entry.session_id, entry.resume_marker_token, entry.last_resume_marked_at)
            marker = expected_marker or current
            if marker != current:
                return False
            record = self._find_note_record_locked(entry, marker)
            if record is not None:
                message_id = str(record.get("message_id") or "")
                if message_id.startswith("sending:"):
                    logger.warning(
                        "Not reclaiming interrupted-turn note for %s: send is already in progress or ambiguous",
                        session_key,
                    )
                    return False
                if message_id and not (reclaim_pending and message_id.startswith("pending:")):
                    return False
            records = self._note_records_locked(entry)
            if record is None:
                record = {
                    "session_id": entry.session_id,
                    "marker_token": marker[1],
                    "turn_id": entry.resume_turn_id,
                    "marked_at": marker[2],
                    "message_id": f"pending:{entry.resume_marker_token or uuid.uuid4().hex}",
                }
                records.append(record)
            else:
                record["message_id"] = f"pending:{entry.resume_marker_token or uuid.uuid4().hex}"
            self._sync_legacy_note_fields(entry)
            return True
        return self._update_entry(session_key, _apply)

    def mark_restart_note_sending(
        self, session_key: str, *, expected_marker: Optional[tuple] = None,
    ) -> bool:
        """Atomically mark a claimed note as having entered the ambiguous send phase."""
        def _apply(entry: SessionEntry):
            marker = expected_marker or (
                entry.session_id, entry.resume_marker_token, entry.last_resume_marked_at,
            )
            record = self._find_note_record_locked(entry, marker)
            if record is None or not str(record.get("message_id", "")).startswith("pending:"):
                return False
            token = str(record["message_id"])[len("pending:"):]
            record["message_id"] = f"sending:{token}"
            self._sync_legacy_note_fields(entry)
            return True
        return self._update_entry(session_key, _apply)

    def release_restart_note_claim(self, session_key: str, *, expected_marker: Optional[tuple] = None) -> bool:
        """Release only an unposted pending claim; visible note records are never removed."""
        def _apply(entry: SessionEntry):
            marker = expected_marker or (
                entry.session_id, entry.resume_marker_token, entry.last_resume_marked_at,
            )
            record = self._find_note_record_locked(entry, marker)
            if record is None or not str(record.get("message_id", "")).startswith("pending:"):
                return False
            self._note_records_locked(entry).remove(record)
            # Clear the legacy compatibility view before syncing. Otherwise an empty record list
            # re-migrates the just-released pending claim as a legacy record.
            entry.restart_note_message_id = None
            entry.restart_note_marker_token = None
            entry.restart_note_turn_id = None
            entry.restart_note_marked_at = None
            self._sync_legacy_note_fields(entry)
            return True
        return self._update_entry(session_key, _apply)

    def release_restart_note_after_failed_send(
        self, session_key: str, *, expected_marker: Optional[tuple] = None,
    ) -> bool:
        """Release a send marker after the adapter explicitly reports a failed send."""
        def _apply(entry: SessionEntry):
            marker = expected_marker or (
                entry.session_id, entry.resume_marker_token, entry.last_resume_marked_at,
            )
            record = self._find_note_record_locked(entry, marker)
            if record is None or not str(record.get("message_id", "")).startswith("sending:"):
                return False
            self._note_records_locked(entry).remove(record)
            entry.restart_note_message_id = None
            entry.restart_note_marker_token = None
            entry.restart_note_turn_id = None
            entry.restart_note_marked_at = None
            self._sync_legacy_note_fields(entry)
            return True
        return self._update_entry(session_key, _apply)

    def set_restart_note_message_id(
        self, session_key: str, message_id: str, *, expected_marker: Optional[tuple] = None,
    ) -> bool:
        """Persist a visible note id for its marker, even if a successor is now current."""
        def _apply(entry: SessionEntry):
            marker = expected_marker
            if marker is None and entry.resume_pending:
                marker = (entry.session_id, entry.resume_marker_token, entry.last_resume_marked_at)
            record = self._find_note_record_locked(entry, marker)
            records = self._note_records_locked(entry)
            if record is None:
                if marker is None or not marker[1]:
                    return False
                record = {
                    "session_id": entry.session_id,
                    "marker_token": marker[1],
                    "turn_id": entry.resume_turn_id,
                    "marked_at": marker[2],
                    "message_id": None,
                }
                records.append(record)
            existing = record.get("message_id")
            if existing and not (
                str(existing).startswith("pending:") or str(existing).startswith("sending:")
            ):
                return False
            record["message_id"] = str(message_id)
            self._sync_legacy_note_fields(entry)
            return True
        return self._update_entry(session_key, _apply)

    def get_restart_note(self, session_key: str) -> Optional[tuple]:
        """Return the current marker's note, or the newest durable note after it resumes."""
        with self._lock:
            entry = self._entry_locked(session_key)
            if entry is None:
                return None
            marker = (
                entry.session_id, entry.resume_marker_token, entry.last_resume_marked_at,
            ) if entry.resume_pending else None
            record = self._find_note_record_locked(entry, marker)
            if record is None:
                return None
            return self._note_tuple(entry, record)

    def claim_restart_note_reconciliation(self, *args, **kwargs) -> bool:
        """Compatibility no-op: S2 notes are append-only and are never reconciled."""
        return False

    def release_restart_note_reconciliation(self, *args, **kwargs) -> bool:
        """Compatibility no-op: S2 notes are append-only and are never reconciled."""
        return False

    def clear_restart_note(self, *args, **kwargs) -> bool:
        """Compatibility no-op: visible S2 notes are never deleted or cleared."""
        return False

    def record_restart_note_reconcile_failure(self, *args, **kwargs) -> bool:
        """Compatibility no-op: a failed answer never removes the interruption note."""
        return False

    def clear_resume_pending(
        self, session_key: str, *, expected_marker: Optional[tuple] = None,
        expected_turn_id: Optional[str] = None,
    ) -> bool:
        """Clear the resume-pending flag after a successful resumed turn; True if cleared.

        A shutdown drain may re-mark the same turn with a fresh marker after the turn
        started. ``expected_turn_id`` permits that owner to clear its replacement
        marker while still refusing a marker belonging to a later turn.
        """
        def _matches(entry: SessionEntry):
            if not entry.resume_pending:
                return False
            current = (entry.session_id, entry.resume_marker_token, entry.last_resume_marked_at)
            if expected_marker is not None and expected_marker != current:
                if expected_turn_id is None or entry.resume_turn_id != expected_turn_id:
                    return False
            # A normal turn may have no snapshot marker, but it still carries its own active-turn
            # token. Never let it clear a newer interruption marker that names a different turn.
            # Legacy markers with no owner token remain clearable: they predate the ownership CAS
            # and are not eligible for an S2 note, so retaining them would strand a stale resume.
            if (
                expected_marker is None
                and expected_turn_id is not None
                and entry.resume_turn_id is not None
                and entry.resume_turn_id != expected_turn_id
            ):
                return False
            return True

        cleared = dict(resume_pending=False, resume_reason=None, resume_marker_token=None,
                       resume_turn_id=None, resume_predecessor_turn_id=None, resume_human=True, resume_person_input=None,
                       last_resume_marked_at=None)

        def _prepare(entry: SessionEntry):
            if not _matches(entry):
                return "abort", None, None
            return "write", {**(entry.to_dict() or {}), **cleared}, None

        def _publish(entry: SessionEntry, _state: Any) -> bool:
            if not _matches(entry):
                return False
            for field, value in cleared.items():
                setattr(entry, field, value)
            return True

        return self._persist_entry_candidate(session_key, _prepare, _publish)

    def prune_old_entries(self, max_age_days: int) -> int:
        """Drop routing entries idle (by ``updated_at``) for more than max_age_days; suspended
        entries and entries with active background processes are kept. Only the key -> session_id
        mapping is dropped (the transcript stays). ``max_age_days <= 0`` disables. Returns count."""
        if max_age_days is None or max_age_days <= 0:
            return 0
        cutoff = _now() - timedelta(days=max_age_days)
        def _idle(key: str, entry: SessionEntry) -> bool:
            # The callback is keyed by session_key, NOT session_id.
            return (not entry.suspended and entry.updated_at < cutoff
                    and not self._has_active_processes_safe(key, context="prune"))

        with self._lock:
            self._ensure_loaded_locked()
            held = getattr(self, "_unparsed_routes", None) or {}
            removed_keys = [key for key, entry in list(self._entries.items()) if _idle(entry.session_key, entry)]
            # A held route (platform not registered yet) expires on the same clock, or it outlives every peer.
            removed_keys += [key for key, data in held.items()
                             if key not in self._entries and _idle(key, _held_row_entry(data))]
            self._drop_routes_locked(removed_keys)
            if removed_keys:
                self._save()
        if removed_keys:
            logger.info("SessionStore pruned %d entries older than %d days",
                        len(removed_keys), max_age_days)
        return len(removed_keys)
