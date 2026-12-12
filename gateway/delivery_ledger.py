"""Durable delivery-obligation ledger for gateway final responses (rows in the launch home's store,
written through its coordination repository; owner pid + process-start liveness, bounded retention)
so a crash between finalize and platform ACK cannot lose a response silently. Checkpoints: record_obligation() 'pending' before
any send | mark_attempting() 'attempting' right before the await | mark_delivered() 'delivered'
only on SendResult.success | mark_failed() 'failed' on a definitive rejection. Crash semantics
(never silently resend an ambiguous send): pending = never started, redeliver plainly; attempting
= crashed mid-await, platform MAY have it, redeliver WITH a visible recovered marker; failed =
rejected once, restart is a retry boundary, also marked; delivered = prune. Attempts are capped
and stale rows expire, both -> 'abandoned' (kept briefly, then pruned). Each row carries the resume
owner of the turn it answers (session marker, turn id, supervisor check-in) back out of every claim.
Under incognito the rows live in process memory only. Everything is best-effort: ledger failures
must never block a send; callers wrap every call in try/except.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from datetime import datetime
from typing import Any, Optional

from gateway.dead_targets import classify_dead_error
from hermes_constants import get_process_hermes_home
from persistence.authority.coordination import (
    OBLIGATION_FLOOD_MARKER, OBLIGATION_MAX_ATTEMPTS, OBLIGATION_RECONNECTED_MARKER, OBLIGATION_STALE_AFTER_SECONDS,
    ClaimedObligation, ObligationResume, OwnerStamp, RetryDue,
)

logger = logging.getLogger(__name__)
_DB_LOCK = threading.Lock()

# Redelivery policy knobs (deliberately not config — the ledger is gated by
# ``gateway.delivery_ledger`` and these only matter in the rare recovery path).
MAX_ATTEMPTS = OBLIGATION_MAX_ATTEMPTS
STALE_AFTER_SECONDS = OBLIGATION_STALE_AFTER_SECONDS

# Visible prefixes for redeliveries that might duplicate an already-received message (crash mid-send /
# post-rejection retry) — honest at-least-once. The marker is intentionally neutral: it preserves the
# only user-relevant fact (the reply may already have arrived) without exposing transport lifecycle.
RECOVERED_MARKER = OBLIGATION_RECONNECTED_MARKER
# A runtime reconnect replay carries the same neutral hint; the name is kept for upstream callers.
RECONNECTED_MARKER = RECOVERED_MARKER
# A reply refused by flood control may have gone out as several requests (the adapter chunks long replies,
# and MarkdownV2 escaping alone can push a reply that fits one message into two), and the platform may have
# accepted the first chunk(s) before refusing the rest; the send result does not say which landed. The raw
# length of the stored text says nothing about that, so every flood redelivery carries a marker, and neither
# of the markers above tells the truth here (no restart, no reconnect): the rate limit gets its own.
FLOOD_MARKER = OBLIGATION_FLOOD_MARKER

# Errors whose send contract proves the platform never saw the request: retried as soon as the adapter
# is back, no backoff. Every other rejection is retried too (#91653: a 5xx or a transient parse error
# used to strand the reply in ``failed`` until the next restart), but only after a backoff that grows
# with the attempts already spent, so a platform-side outage is not hammered by the redelivery timer.
# A whole-chat death (blocked bot, deleted group, deactivated user) is never retried: the target is gone.
_RUNTIME_RETRYABLE_ERRORS = frozenset({"send_path_degraded", "relay routing metadata unavailable"})
# One tier per in-process retry; the last budgeted attempt is left to the boot sweep (retry_not_before).
_RETRY_BACKOFF_SECONDS = (30.0, 120.0)
# How long an in-flight ('attempting') row of this process holds later rows for its chat. A send
# cancelled mid-flight (/stop, /new) leaves its row 'attempting' with no finalize, so the hold must
# expire on its own rather than starve the chat's later replies.
ATTEMPT_ORDER_HOLD_SECONDS = 120.0
assert len(_RETRY_BACKOFF_SECONDS) == MAX_ATTEMPTS - 1

# A final send the platform refused with flood control is the other transient case: a 429 means the
# refused request was never accepted, and the platform said how long to wait. Adapters fail such sends
# closed as ``flood_control:<seconds>`` on purpose (#91969) so that this ledger owns the wait instead of
# the send coroutine sleeping through it. Before this the row simply sat in ``failed`` until the next
# restart's sweep, which then redelivered it hours late with the normal duplicate hint.
FLOOD_ERROR_PREFIX = "flood_control:"
FLOOD_RETRY_DEFAULT_SECONDS = 60.0
FLOOD_RETRY_CAP_SECONDS = 15 * 60.0
FLOOD_RETRY_SLACK_SECONDS = 2.0

# A short flood window is worth sitting out for user-visible notices and other non-latency-sensitive
# deliveries. Keep these thresholds shared with the cron live-lane fix (#290), rather than letting each
# producer invent a different retry budget.
SHORT_FLOOD_WAIT_BUDGET_SECONDS = 15.0
SHORT_FLOOD_WAIT_SLACK_SECONDS = 0.5

# A penalty this long is not a wait to sit out: the reply would land hours after it was useful, and
# a row parked on that deadline keeps waking the redelivery timer until the staleness sweep drops it
# with no explanation. Such a row is abandoned immediately and visibly instead, so the operator sees
# one bounded failure naming the delay rather than silence. Note this bounds AUTOMATIC redelivery
# only; the ledger row is still recorded and the content is still recoverable.
FLOOD_ABSURD_WAIT_SECONDS = 6 * 60 * 60

# The canonical prefix above is what the adapters produce for a flood they decide not to sleep. It is
# not the only shape that reaches this ledger. PTB raises ``RetryAfter``, whose own text reads
# "Flood control exceeded. Retry in 185 seconds", and that text is what lands in ``last_error``
# whenever a send fails on a path that has not been normalized, or was written by an older build
# before it was. Such a row has to be recognised too: unrecognised, it is treated as an ordinary
# failure, so no redelivery timer is armed for it and a boot sweep claims it immediately instead of
# adopting it until its deadline, spending the one attempt inside the penalty that caused it.
# Matching requires the "flood control" wording as well as the delay, so an unrelated error that
# merely suggests retrying is never mistaken for a flood.
_RAW_FLOOD_RE = re.compile(r"flood control exceeded.*?retry in\s+(\d+(?:\.\d+)?)", re.IGNORECASE)


def _raw_flood_wait(text: str) -> Optional[float]:
    """Seconds asked for by a flood error still carrying the platform's own wording, else ``None``."""
    match = _RAW_FLOOD_RE.search(text or "")
    if not match:
        return None
    try:
        return float(match.group(1))
    except (TypeError, ValueError):
        return None


def is_reconnect_only(error: Any) -> bool:
    """True for a row that only an adapter reconnect may retry (no timer, no backoff)."""
    return str(error or "").strip().lower() in _RUNTIME_RETRYABLE_ERRORS


def is_flood_error(error: Any) -> bool:
    """True for a flood refusal: the adapters' fail-closed ``flood_control:<seconds>`` result, or a
    row still carrying the platform's own flood wording (see ``_RAW_FLOOD_RE``)."""
    text = str(error or "").strip().lower()
    return text.startswith(FLOOD_ERROR_PREFIX) or _raw_flood_wait(text) is not None


def flood_wait_seconds(error: Any, default: float = FLOOD_RETRY_DEFAULT_SECONDS) -> float:
    """The wait the platform asked for, read from ``flood_control:<seconds>``; ``default`` when unreadable."""
    text = str(error or "").strip().lower()
    wait = default
    if text.startswith(FLOOD_ERROR_PREFIX):
        try:
            wait = float(text[len(FLOOD_ERROR_PREFIX):].strip())
        except ValueError:
            wait = default
    else:
        # A row still carrying the platform's own flood wording states its delay just as precisely,
        # and the deadline must use it rather than the generic default.
        raw = _raw_flood_wait(text)
        if raw is not None:
            wait = raw
    return wait if wait > 0 else default


def short_flood_wait(error: Any, already_waited: float = 0.0) -> Optional[float]:
    """Return a bounded wait before retrying a short flood refusal, or ``None`` to stop.

    The cumulative budget and slack are shared by the cron live lane and gateway status notices.
    """
    if not is_flood_error(error):
        return None
    wait = flood_wait_seconds(error, default=0.0)
    if wait <= 0:
        return None
    wait += SHORT_FLOOD_WAIT_SLACK_SECONDS
    if already_waited + wait > SHORT_FLOOD_WAIT_BUDGET_SECONDS:
        return None
    return wait


def flood_retry_delay(seconds: Any) -> float:
    """How long a redelivery timer sleeps for a wait of ``seconds``: capped so a huge or bogus value cannot
    park the timer for hours (the row's own deadline, not the timer, decides eligibility when it fires),
    plus a little slack so the timer lands after the deadline rather than on it."""
    try:
        wait = float(seconds)
    except (TypeError, ValueError):
        wait = FLOOD_RETRY_DEFAULT_SECONDS
    return min(max(wait, 0.0), FLOOD_RETRY_CAP_SECONDS) + FLOOD_RETRY_SLACK_SECONDS


def flood_wait_is_absurd(last_error: Any) -> bool:
    """True when a flood row asks for a delay too long to sit out (see FLOOD_ABSURD_WAIT_SECONDS)."""
    return is_flood_error(last_error) and flood_wait_seconds(last_error) > FLOOD_ABSURD_WAIT_SECONDS


def _failed_stamp(updated_at: Any) -> float:
    try:
        return float(updated_at or 0.0)
    except (TypeError, ValueError):
        return 0.0


def flood_not_before(updated_at: Any, last_error: Any) -> float:
    """Earliest moment a flood-refused row may be resent: the refusal's timestamp (``mark_failed`` sets
    ``updated_at``) plus the platform's wait. Enforced by the sweeps so neither an early timer nor a
    reconnect sweep spends a redelivery attempt inside the penalty window."""
    return _failed_stamp(updated_at) + flood_wait_seconds(last_error)


def retry_not_before(updated_at: Any, last_error: Any, attempts: Any) -> Optional[float]:
    """Earliest moment a failed row may be resent, or ``None`` for a row the runtime must leave alone:
    a flood refusal keeps the platform's own wait, an allowlisted reconnect error is due at once, a
    whole-chat death is final, and any other rejection backs off by the attempts already spent — but
    never spends the LAST budgeted attempt. An unclassified outage can outlast any timer, and a row
    the timer abandoned would be lost for good; leaving one attempt keeps it recoverable by the boot
    sweep after a restart, which is a real recovery signal."""
    if is_flood_error(last_error):
        if flood_wait_is_absurd(last_error):
            return None
        return flood_not_before(updated_at, last_error)
    text = str(last_error or "").strip().lower()
    if is_reconnect_only(text):
        return _failed_stamp(updated_at)
    if classify_dead_error(text):
        return None
    spent = int(attempts or 0)
    if spent >= MAX_ATTEMPTS - 1:
        return None
    return _failed_stamp(updated_at) + _RETRY_BACKOFF_SECONDS[spent]


def _db_path():
    # Launch home, not get_hermes_home(): a multiplexed gateway records a served profile's replies
    # under that profile's home override, but the boot sweep reads from the launch context, so both
    # must open the one shared store (adapter_profile tells the bots apart). No get_hermes_home()
    # fallback for an unset HERMES_HOME: a default gateway run in the foreground has none.
    return get_process_hermes_home() / "state.db"


def _scope():
    """The launch home's profile scope: the store every gateway process of this home shares."""
    from persistence_assembly import profile_scope
    return profile_scope(home=_db_path().parent)


def _store():
    """A handle on the ledger's store through the launch home's registered writer; the caller closes it."""
    from persistence_assembly import open_persistence
    return open_persistence(_scope())


def _initialize_schema(conn: sqlite3.Connection) -> None:
    """The ledger's table step on a raw ``state.db`` connection (session recovery and the schema rehearsal create
    the table outside a store): the store's own obligations DDL."""
    from persistence.sqlite.gateway._delivery_ledger import _ensure_obligations_table
    _ensure_obligations_table(conn)


def _private_obligations(conn: sqlite3.Connection):
    """The obligation verbs on an incognito ledger: a shared in-memory SQLite database kept alive by this process,
    so an incognito reply is never written to the launch home's store."""
    from persistence.sqlite.gateway._delivery_ledger import DeliveryObligationVerbs

    class _PrivateObligations(DeliveryObligationVerbs):
        def _ledger_setup(self, step, *, strict_startup=False) -> None:
            step(conn)

        def _ledger_write(self, fn, *, strict_startup=False):
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(conn)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            return result

        def _ledger_read(self, read, *, strict_startup=False):
            return read(conn)

    return _PrivateObligations()


@contextlib.contextmanager
def _ledger() -> Iterator[Any]:
    """The obligation verbs for this call: the launch home's coordination repository, or under incognito the
    process-memory ledger."""
    from agent.incognito import is_incognito
    if is_incognito():
        from gateway.incognito import ram_connect
        with contextlib.closing(ram_connect("delivery:" + str(_db_path()), _initialize_schema)) as conn:
            yield _private_obligations(conn)
        return
    with _store() as store:
        yield store.coordination


def _start_time(pid: int) -> Optional[int]:
    try:
        from gateway.status import get_process_start_time  # lazy: tests monkeypatch gateway.status
        return get_process_start_time(pid)
    except Exception:
        return None


def _owner_stamp() -> tuple[int, Optional[int]]:
    pid = os.getpid()
    return pid, _start_time(pid)


def _owner_alive(pid: Any, started_at: Any) -> bool:
    """True when the recorded owning process still exists (pid + start time)."""
    if not pid:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    current_start = _start_time(pid)
    if current_start is None:
        # Start time unreadable: alive iff the pid exists. Route through the cross-platform probe — on Windows
        # ``os.kill(pid, 0)`` is NOT a no-op (bpo-14484: it maps to ``GenerateConsoleCtrlEvent(0, pid)`` and could
        # Ctrl+C the gateway's own console group). ``_pid_exists`` keeps EPERM-means-alive (pid owned by another user).
        try:
            from gateway.status import _pid_exists
        except Exception:
            if os.name == "nt":
                return False  # never fall back to a raw sig-0 probe on Windows
            try:
                os.kill(pid, 0)  # windows-footgun: ok — POSIX-only fallback branch
                return True
            except OSError as exc:  # incl. ProcessLookupError; EPERM means the pid exists
                return isinstance(exc, PermissionError)
        try:
            return bool(_pid_exists(pid))
        except Exception:
            return False
    try:
        from gateway.status import start_time_fingerprints_match
        return started_at is None or start_time_fingerprints_match(started_at, current_start)
    except (TypeError, ValueError):
        return True


def compute_obligation_id(session_key: str, message_ref: str, content: str) -> str:
    """Stable id: same turn + same content re-records idempotently, while distinct threads/topics on one
    chat never collide (session_key carries platform/chat/thread; ``message_ref`` = inbound message id)."""
    return hashlib.sha256(f"{session_key}|{message_ref}|{content}".encode("utf-8", "replace")).hexdigest()[:24]


def _resume_marker_from_row(resume: ObligationResume) -> Optional[tuple]:
    """Decode an optional persisted session marker without changing legacy rows."""
    if not resume.marker_token:
        return None
    marked_at = resume.marker_marked_at
    try:
        parsed = None if marked_at is None else datetime.fromisoformat(str(marked_at))
    except (TypeError, ValueError):
        parsed = None
    return (resume.marker_session_id, str(resume.marker_token), parsed)


def _resume(marker: Optional[tuple], turn_id: Optional[str], supervisor_checkin: bool) -> ObligationResume:
    """The stored form of a resume owner: the marker snapshot ``(session_id, token, marked_at)`` as text."""
    session_id, token, marked_at = tuple(marker[:3]) if marker else (None, None, None)
    return ObligationResume(
        marker_session_id=session_id, marker_token=token,
        marker_marked_at=marked_at.isoformat() if isinstance(marked_at, datetime) else marked_at,
        turn_id=turn_id, supervisor_checkin=bool(supervisor_checkin))


def record_obligation(*, obligation_id: str, session_key: str, platform: str, chat_id: str,
                      thread_id: Optional[str], content: str, adapter_profile: Optional[str] = None,
                      resume_marker: Optional[tuple] = None,
                      resume_turn_id: Optional[str] = None,
                      supervisor_checkin: bool = False,
                      routing_metadata: Optional[dict] = None) -> None:
    """Record a final response as owed to the platform (state='pending'); the store prunes old rows
    in the same write."""
    pid, started = _owner_stamp()
    with _DB_LOCK, _ledger() as ledger:
        ledger.record_delivery_obligation(
            obligation_id=obligation_id, session_key=session_key, platform=platform, chat_id=chat_id,
            thread_id=thread_id, content=content, adapter_profile=adapter_profile,
            owner=OwnerStamp(pid=pid, started_at=started),
            resume=_resume(resume_marker, resume_turn_id, supervisor_checkin),
            routing_metadata=json.dumps(_routing_snapshot(routing_metadata)))


def record_crash_left_reply(*, obligation_id: str, session_key: str, platform: str, chat_id: str,
                            thread_id: Optional[str], content: str, since: float,
                            adapter_profile: Optional[str] = None,
                            resume_turn_id: Optional[str] = None, part: bool = False,
                            boundary: bool = False) -> None:
    """Adopt a reply a killed process persisted but never ledgered. Unowned, so this boot's sweep
    claims it, and 'attempting', because a streamed reply may already be on screen: it is
    redelivered once, with the recovered marker. A Hermes-authored turn boundary (``boundary``: an
    interrupted or failed turn's notice) is never streamed, so it is owed 'pending' and goes out
    plainly, not as a possible duplicate. A no-op when the same reply was already ledgered since
    *since* (the turn start), and idempotent across boots that die before their sweep. A ``part``
    (a copy part the caller already found missing) is keyed by its per-part id only, since another
    part may share its body."""
    with _DB_LOCK, _ledger() as ledger:
        ledger.record_crash_left_reply(
            obligation_id=obligation_id, session_key=session_key, platform=platform, chat_id=chat_id,
            thread_id=thread_id, content=content, since=since, adapter_profile=adapter_profile,
            resume=_resume(None, resume_turn_id, False), part=part, boundary=boundary)


def recorded_contents_since(session_key: str, since: float) -> dict[str, int]:
    """How many obligations with each content were recorded for *session_key* since *since*, any
    state. A count, not a set: two copy parts with the same body are two distinct messages."""
    with _DB_LOCK, _ledger() as ledger:
        contents = ledger.list_obligation_contents_since(session_key=session_key, since=since)
    counts: dict[str, int] = {}
    for content in contents:
        counts[content] = counts.get(content, 0) + 1
    return counts


def mark_attempting(obligation_id: str) -> None:
    with _DB_LOCK, _ledger() as ledger:
        ledger.mark_obligation_attempting(obligation_id=obligation_id)


def mark_delivered(obligation_id: str, result: Any = None) -> None:
    """Settle a delivered row; a send that fell back from its thread to the chat root is noted on the row."""
    raw = getattr(result, "raw_response", None)
    fallback = isinstance(raw, dict) and raw.get("thread_fallback")
    with _DB_LOCK, _ledger() as ledger:
        ledger.mark_obligation_delivered(obligation_id=obligation_id,
                                         error="thread_fallback_root" if fallback else "")


def abandon_obligation(obligation_id: str, reason: str) -> None:
    """Retire output that its owning policy no longer permits, without claiming a send ACK."""
    with _DB_LOCK, _ledger() as ledger:
        ledger.mark_obligation_abandoned(obligation_id=obligation_id, error=reason)


def mark_failed(obligation_id: str, error: str = "") -> None:
    if flood_wait_is_absurd(error):
        # No timer ever sweeps a row with no retry deadline (pending_retries skips it), so a multi-hour
        # penalty must be abandoned here, visibly, rather than left 'failed' until the staleness sweep.
        logger.warning(
            "Delivery %s abandoned: flood penalty of %.0fs exceeds the automatic redelivery bound",
            obligation_id, flood_wait_seconds(error))
        abandon_obligation(obligation_id, error)
        return
    with _DB_LOCK, _ledger() as ledger:
        ledger.mark_obligation_failed(obligation_id=obligation_id, error=error)


def release_runtime_claim(obligation_id: str, error: str = "") -> bool:
    """Return an unsent runtime claim to ``failed`` without spending an attempt.

    Runtime recovery claims before clearing ``resume_pending`` so two reconnect paths cannot send the
    same row; if the flag cannot be cleared no send was attempted and the claim must not consume the
    redelivery budget. Fail-closed to the exact current process instance and ``attempting`` state."""
    pid, started = _owner_stamp()
    if started is None:
        return False
    with _DB_LOCK, _ledger() as ledger:
        return ledger.release_runtime_obligation_claim(
            obligation_id=obligation_id, error=error, owner=OwnerStamp(pid=pid, started_at=started))


def _routing_snapshot(metadata: Optional[dict]) -> dict[str, str]:
    """Persist only the routing discriminators, never arbitrary outbound metadata."""
    return {key: value for key in ("scope_id", "user_id", "profile")
            if isinstance(value := (metadata or {}).get(key), str) and value.strip()}


def _decode_routing_snapshot(raw: Optional[str]) -> dict[str, str]:
    try:
        value = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return {}
    return _routing_snapshot(value) if isinstance(value, dict) else {}


def _claimed_dict(row: ClaimedObligation) -> dict[str, Any]:
    """Claimed-row dict handed back for redelivery. A marked row names its own cause: ``flood`` (a reply
    the rate limit refused, possibly after accepting part of it) gets FLOOD_MARKER at boot or at runtime;
    other ambiguous runtime redeliveries get the neutral duplicate hint, and a boot-recovered crash keeps
    the runner's default (no ``marker`` key). ``last_error`` is the row's pre-claim error, carried so a
    runtime claim that is released unsent goes back to ``failed`` with the same error and keeps its retry
    eligibility. An adopted flood row carries ``adopted`` and its ``not_before``. Every row carries its
    resume owner: ``resume_marker``, ``resume_turn_id`` and ``supervisor_checkin``."""
    head = {"obligation_id": row.obligation_id, "session_key": row.session_key, "platform": row.platform,
            "chat_id": row.chat_id, "thread_id": row.thread_id, "content": row.content}
    resume = {"resume_marker": _resume_marker_from_row(row.resume), "resume_turn_id": row.resume.turn_id,
              "supervisor_checkin": row.resume.supervisor_checkin}
    if row.adopted:
        return {**head, "profile": row.profile, "attempts": row.attempts, "adopted": True,
                "not_before": row.not_before, "last_error": row.last_error, **resume}
    return {**head, "needs_marker": row.needs_marker, **({"marker": row.marker} if row.marker else {}),
            "profile": row.profile, **({"runtime_recovery": True} if row.runtime_recovery else {}),
            **({"last_error": row.last_error} if row.last_error else {}), "attempts": row.attempts,
            "routing_metadata": _decode_routing_snapshot(row.routing_metadata), **resume}


def sweep_recoverable(now: Optional[float] = None, *, deliverable_platforms: Optional[set] = None,
                      deliverable_targets: Optional[set] = None) -> list[dict[str, Any]]:
    """Claim undelivered rows owned by dead processes, in the order they were recorded; return them
    for redelivery.

    Claiming atomically re-stamps the owner to THIS process, moves the row to 'attempting' and increments
    ``attempts`` (the UPDATE is guarded on the previous owner stamp, so a second gateway racing the same
    sweep cannot double-claim).
    Rows over the attempts cap or stale cutoff become 'abandoned'. ``deliverable_platforms`` restricts
    claiming to platforms the caller can send on this boot: ``attempts`` is the redelivery budget and
    must only be spent on a real send, else a platform that failed to connect burns one attempt per boot
    and hits the cap having never been sent once (the stale cutoff still bounds untouched rows).
    ``deliverable_targets`` further scopes multiplexed gateways by exact ``(platform, adapter_profile)``
    so one connected bot cannot spend another disconnected bot's retry budget.

    A flood-refused row still inside its wait is adopted (owner re-stamped, no attempt spent) and
    returned flagged ``adopted`` with its ``not_before``: the caller clears its session's resume flag
    like any other claimed row, since the answer is in the ledger, but must not send it; the flood
    timer does once the wait has passed. A legacy row without ``adapter_profile`` is normalised to
    ``'default'`` on claim or adoption (the caller only accepts such rows when it is not multiplexed),
    because the runtime sweep matches profiles exactly and could otherwise never claim it."""
    now, (pid, started) = now if now is not None else time.time(), _owner_stamp()
    with _DB_LOCK, _ledger() as ledger:
        # Owners are probed between the owner read and the sweep's write; an owner left out counts as live.
        dead = frozenset(owner for owner in ledger.list_obligation_owners()
                         if not _owner_alive(owner.pid, owner.started_at))
        claimed = ledger.sweep_recoverable_obligations(
            now=now,
            deliverable_platforms=None if deliverable_platforms is None else frozenset(deliverable_platforms),
            deliverable_targets=None if deliverable_targets is None else frozenset(deliverable_targets),
            owner=OwnerStamp(pid=pid, started_at=started), dead_owners=dead)
    return [_claimed_dict(row) for row in claimed]


def sweep_failed_for_runtime(platform: str, now: Optional[float] = None, *,
                             profile: Optional[str] = None,
                             relay_reconnected: bool = False) -> list[dict[str, Any]]:
    """Claim this process's failed rows that are due for another send, for one adapter.

    ``profile`` scopes multiplexed gateways to the bot identity that owned the failed send (``None`` =
    primary/default adapter); unowned rows and rows owned by another process are left for the
    startup/dead-owner sweep. Startup recovery ignores rows owned by a live gateway, so a response
    rejected with ``send_path_degraded`` would stay stranded when only the adapter reconnects; this closes
    that gap without weakening ownership: only rows stamped to this exact process instance, only rows
    past their ``retry_not_before`` deadline, same attempts/staleness bounds, every update guarded by the
    prior owner stamp and ``failed`` state. Claimed rows always carry a marker (the failed send's ack is not safe to
    infer): the neutral one, or the rate-limit one for a flood-refused row.

    Messages to one chat leave in the order they were recorded: a row waits while an earlier row of this
    process for its chat is in flight (for at most ``ATTEMPT_ORDER_HOLD_SECONDS``) or will retry soon. A
    row parked for boot recovery, abandoned, or owned elsewhere never holds a chat, so the wait is always
    bounded by one backoff. A row whose flood penalty is too long to sit out is abandoned, visibly."""
    now, (pid, started) = now if now is not None else time.time(), _owner_stamp()
    if started is None:  # PID alone cannot distinguish this process from a stale row left after PID
        return []        # reuse; runtime replay is optional, so fail closed (startup recovery remains).
    owner = OwnerStamp(pid=pid, started_at=started)
    with _DB_LOCK, _ledger() as ledger:
        # Deadlines are computed between the candidate read and the claim, which takes a row only while
        # it is as the read saw it; a row with no deadline is left alone and never holds its chat.
        candidates = ledger.list_runtime_retry_candidates(platform, profile=profile, owner=owner)
        due = []
        for row in candidates:
            if relay_reconnected and row.last_error == "relay transport not connected":
                not_before = now  # the handshake cleared the refusal before the frame was sent
            else:
                not_before = retry_not_before(row.updated_at, row.last_error, row.attempts)
            if not_before is not None:
                due.append(RetryDue(obligation_id=row.obligation_id, updated_at=row.updated_at,
                                    last_error=row.last_error, attempts=row.attempts, not_before=not_before))
        # Bounded failure, stated once: a multi-hour penalty is not a wait to sit out, and leaving the row
        # to churn the timer until the staleness sweep would hide it.
        absurd = [row for row in candidates if flood_wait_is_absurd(row.last_error)]
        for row in absurd:
            logger.warning(
                "Delivery %s abandoned: flood penalty of %.0fs exceeds the automatic redelivery bound",
                row.obligation_id, flood_wait_seconds(row.last_error))
        claimed = ledger.sweep_failed_obligations_for_runtime(
            platform, now=now, profile=profile, owner=owner, due=due, abandon=absurd,
            hold_attempting_seconds=ATTEMPT_ORDER_HOLD_SECONDS)
    return [_claimed_dict(row) for row in claimed]


def pending_resume_sessions() -> set[str]:
    """Sessions whose turn already has a saved reply that is not delivered yet.

    Auto-resume must leave these alone: resuming would generate a second answer while recovery
    still owes the first. Covers in-flight claims and flood waits as well as failed rows.
    Read-only and non-blocking, for the synchronous resume pass: it never creates the database
    and never waits on a writer. A failure is uncertainty, so callers defer the resume.
    It reads on its own connection and does not take ``_DB_LOCK``: that lock only serializes this
    process's writes, and an unrelated reply being recorded on another thread must not cancel the
    whole resume pass.
    """
    from persistence_assembly import open_persistence_reader, store_exists

    scope = _scope()
    if not store_exists(scope):
        return set()
    with open_persistence_reader(scope.profile_dir, patience_s=0.0) as reader:
        return set(reader.coordination.list_pending_obligation_sessions())


def pending_retries(now: Optional[float] = None) -> list[dict[str, Any]]:
    """This process's failed rows that still await redelivery, one entry per adapter identity with the
    earliest deadline (``not_before``). The runner arms one redelivery timer per entry, so a row adopted
    at boot, skipped because its wait had not passed, or rejected again is never stranded. Rows past the
    attempts cap or stale cutoff are left for the sweeps to abandon."""
    now, (pid, started) = now if now is not None else time.time(), _owner_stamp()
    if started is None:
        return []
    with _DB_LOCK, _ledger() as ledger:
        rows = ledger.list_owned_failed_obligations(owner=OwnerStamp(pid=pid, started_at=started))
    earliest: dict[tuple, float] = {}
    for row in rows:
        # Reconnect-only rows (a claim released because the adapter was gone) are re-claimed by the
        # reconnect sweep; a timer would claim and release them every tick until the adapter is back.
        if is_reconnect_only(row.last_error):
            continue
        due = retry_not_before(row.updated_at, row.last_error, row.attempts)
        if due is None or row.attempts >= MAX_ATTEMPTS or (now - row.created_at) > STALE_AFTER_SECONDS:
            continue
        key = (row.platform, row.adapter_profile or "default")
        if key not in earliest or due < earliest[key]:
            earliest[key] = due
    return [{"platform": platform, "profile": profile, "not_before": due}
            for (platform, profile), due in sorted(earliest.items())]


def ledger_enabled(config: Optional[dict[str, Any]] = None) -> bool:
    """Read the ``gateway.delivery_ledger`` config gate (default on)."""
    try:
        if config is None:
            from hermes_cli.config import load_config
            config = load_config()
        value = (config.get("gateway") or {}).get("delivery_ledger", True)
        return value.strip().lower() not in {"false", "0", "no", "off"} if isinstance(value, str) else bool(value)
    except Exception:
        return True
