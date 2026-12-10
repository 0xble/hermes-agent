"""Adaptive admission for background model calls (AIMD, no fixed ceiling).

Kanban workers, cron runs, subagents and batch evals take a host-wide permit before each provider
attempt. A permit belongs to a quota domain: the route (provider, endpoint, model), and for an
account rate limit also the account (provider, endpoint). A domain with no record is unlimited.

- **Cut sharply.** A congestion signal halves the domain's limit (floor ``MIN_LIMIT``). The
  signals are the retry budget's server classes (``retry_budget.BUDGET_REASONS``: 429, 503,
  overload, timeout, 5xx) from any turn, attended ones included, and a background attempt whose
  time to first byte spikes past its domain's average. A domain is cut once per congestion
  epoch: a failure from an attempt that started before the last cut describes the old limit.
- **Grow slowly.** After the cut, ``limit`` successive background successes add 1, but only
  while the domain is in use (in-flight at least half the limit), as in Netflix
  concurrency-limits ``AIMDLimit``. Nothing caps the growth, and a domain with no congestion for
  ``IDLE_RESET_S`` after its last cut drops its limit and is unlimited again.
- **Throttle locally.** A background attempt over its limit waits at admission instead of
  being sent into the wall (Google SRE adaptive throttling). The first attempt of a fresh
  Kanban run is rejected instead after ``REQUEUE_AFTER_S``: its turn ends as a ``rate_limit``
  failure, which the dispatcher requeues without counting a failure.

Attended and live turns (CLI, TUI, desktop, messaging chats, side questions, any turn the user
steered) never wait and take no permit. Their failures still cut, since they hit the same quota.

State lives under the Hermes root next to the retry budget, so every profile and process on the
host shares it. Domains are stored as digests, so the shared file never names a profile's model or
endpoint; only the owning process's logs carry the readable route. Permits held by dead processes or older than ``PERMIT_STALE_S`` are pruned. State
errors fail open: the attempt is admitted and a warning is logged.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional, TypeGuard

from agent.error_classifier import FailoverReason
from agent.retry_budget import BUDGET_REASONS, endpoint_key
from hermes_constants import get_default_hermes_root

logger = logging.getLogger(__name__)

BACKOFF_RATIO = 0.5
MIN_LIMIT = 1
IDLE_RESET_S = 1800.0
PERMIT_STALE_S = 1800.0
# A first byte this many times slower than the domain's average, and at least this slow, is congestion.
LATENCY_SPIKE_RATIO = 3.0
LATENCY_SPIKE_FLOOR_S = 20.0
LATENCY_EWMA_ALPHA = 0.2
POLL_S = 2.0
REQUEUE_AFTER_S = 60.0
# Longest a background attempt waits on one full route before moving to a later chain entry.
ADMISSION_WAIT_CAP_S = 60.0
_FAILOVER_HISTORY = 8
_ACTIVITY_EVERY_S = 30.0
WAIT_ACTIVITY = "waiting for background admission"
"""Activity text of an admission wait. A Kanban worker's heartbeat carries it as its note, so a
run cut by its runtime cap while waiting here settles as infrastructure time, not a failure."""
# ``admit_background_attempt`` moved the turn to a later chain entry; the request restarts there.
FAILED_OVER = object()

# Platforms whose turns no person reads as they run. Kanban workers are found by ownership.
_BACKGROUND_PLATFORMS = frozenset({"cron", "subagent", "batch"})
# Only an account rate limit is evidence against every model on the account.
_ACCOUNT_REASONS = frozenset({FailoverReason.rate_limit})


def _state_path() -> Path:
    return get_default_hermes_root() / "state" / "background_admission.json"


def is_background_turn(agent: Any) -> bool:
    """True for turns no user is steering: the proxy's background class (autonomous provenances,
    subagents, background-review forks) plus Kanban workers, side agents and background platforms."""
    from agent.proxy_request_class import turn_request_class
    if getattr(agent, "_turn_user_intervened", False) or getattr(agent, "_turn_origin", None) == "side_question":
        return False
    if turn_request_class(agent) == "background":
        return True
    from agent.delegation_context import owned_kanban_task
    platform = str(getattr(agent, "platform", "") or "").strip().lower()
    return (
        bool(owned_kanban_task())
        or platform in _BACKGROUND_PLATFORMS
        or getattr(agent, "side_agent", False) is True
    )


def _route_parts(agent: Any) -> tuple[str, str, str]:
    """``(provider, endpoint, model)`` the agent is calling now; the endpoint never carries credentials."""
    from agent.shared_primary_cooldown import live_route_from_agent
    provider, _base_url, model = live_route_from_agent(agent)
    return provider, endpoint_key(agent), model


def _domain_key(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode("utf-8")).hexdigest()[:32]


def _route_domains(agent: Any) -> tuple[str, str]:
    """``(route, account)`` on-disk keys for the route the agent is calling now."""
    provider, endpoint, model = _route_parts(agent)
    return _domain_key(provider, endpoint, model), _domain_key(provider, endpoint)


def _route_labels(agent: Any) -> tuple[str, str]:
    """Readable names for ``_route_domains``, for this process's logs only."""
    provider, endpoint, model = _route_parts(agent)
    return f"{provider}/{model} at {endpoint}", f"{provider} account at {endpoint}"


@contextmanager
def _locked_state() -> Iterator[dict[str, Any]]:
    """Read-modify-write ``{"domains": ..., "permits": ...}`` under an exclusive cross-process lock."""
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(".background_admission.lock").open("a+", encoding="utf-8") as lock_file:
        try:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            unlock = lambda: fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except ImportError:  # pragma: no cover - Windows-only branch
            import msvcrt
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(" ")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
            unlock = lambda: (lock_file.seek(0), msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1))  # type: ignore[attr-defined]
        try:
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                raw = {}
            except ValueError:
                logger.warning("Background admission state at %s is unreadable; every domain starts unlimited", path)
                raw = {}
            state = raw if isinstance(raw, dict) else {}
            for name in ("domains", "permits"):
                if not isinstance(state.get(name), dict):
                    state[name] = {}
            _prune(state, time.time())
            yield state
            # Written in place: only lock holders read it, and a torn write reads as unlimited.
            path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        finally:
            unlock()


def _pid_alive(pid: Any) -> bool:
    try:
        import psutil
        return psutil.pid_exists(int(pid))
    except (ImportError, TypeError, ValueError, OverflowError):
        return True  # unknown: the stale age still reclaims it


def _finite(value: Any) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _prune(state: dict[str, Any], now: float) -> None:
    permits = state["permits"]
    for permit_id, permit in list(permits.items()):
        well_formed = isinstance(permit, dict) and isinstance(permit.get("keys"), list)
        started = permit.get("started_at") if well_formed else None
        if not _finite(started) or now - started > PERMIT_STALE_S or not _pid_alive(permit.get("pid")):
            del permits[permit_id]
    domains = state["domains"]
    for key, record in list(domains.items()):
        updated = record.get("updated_at") if isinstance(record, dict) else None
        if not _finite(updated) or now - updated > IDLE_RESET_S:
            del domains[key]
            continue
        cut_at = record.get("cut_at")
        if _finite(cut_at) and now - cut_at > IDLE_RESET_S:
            for name in ("limit", "successes", "cut_at"):
                record.pop(name, None)


def _in_flight(state: dict[str, Any], key: str) -> int:
    return sum(1 for permit in state["permits"].values() if key in permit["keys"])


def _limit(record: Optional[dict[str, Any]]) -> Optional[float]:
    limit = record.get("limit") if isinstance(record, dict) else None
    if not _finite(limit) or limit < MIN_LIMIT:
        return None
    return float(limit)


def _cut(state: dict[str, Any], key: str, *, label: str, started_at: float, now: float, cause: str) -> None:
    """Halve ``key``'s limit unless this attempt started before its last cut (same epoch)."""
    record = state["domains"].setdefault(key, {})
    cut_at = record.get("cut_at")
    if _finite(cut_at) and started_at < cut_at:
        record["updated_at"] = now
        return
    limit = _limit(record)
    base = limit if limit is not None else _in_flight(state, key) + 1
    new = max(float(MIN_LIMIT), math.floor(base * BACKOFF_RATIO))
    record.update(limit=new, successes=0, cut_at=now, updated_at=now)
    logger.warning(
        "Background admission for %s cut to %d (%s; was %s, %d in flight)",
        label, new, cause, "unlimited" if limit is None else int(limit), _in_flight(state, key),
    )


def _grow(state: dict[str, Any], key: str, *, label: str, in_flight: int, now: float) -> None:
    record = state["domains"].setdefault(key, {})
    record["updated_at"] = now
    limit = _limit(record)
    if limit is None or in_flight * 2 < limit:
        return  # unlimited, or not using enough of the limit to learn anything about it
    prior = record.get("successes")
    successes = (int(prior) if _finite(prior) else 0) + 1
    if successes >= limit:
        record.update(limit=limit + 1, successes=0)
        logger.info("Background admission for %s grew to %d", label, int(limit + 1))
    else:
        record["successes"] = successes


def _latency_spiked(record: dict[str, Any], ttfb: float) -> bool:
    """Fold ``ttfb`` into the domain's average and say whether it was a spike against it."""
    average = record.get("ttfb")
    spiked = _finite(average) and ttfb >= LATENCY_SPIKE_FLOOR_S and ttfb > LATENCY_SPIKE_RATIO * average
    record["ttfb"] = ttfb if not _finite(average) else average + LATENCY_EWMA_ALPHA * (ttfb - average)
    return bool(spiked)


def try_acquire(agent: Any, keys: tuple[str, ...], labels: Optional[tuple[str, ...]] = None) -> Optional[bool]:
    """Take a permit when every domain in ``keys`` has room; ``None`` when state failed (fail open).
    ``labels`` name the domains in this process's logs and never reach the shared state."""
    now = time.time()
    try:
        with _locked_state() as state:
            for key in keys:
                limit = _limit(state["domains"].get(key))
                if limit is not None and _in_flight(state, key) >= int(limit):
                    return False
            permit_id = uuid.uuid4().hex
            state["permits"][permit_id] = {"keys": list(keys), "pid": os.getpid(), "started_at": now}
    except OSError as exc:
        logger.warning("Background admission state failed; admitting: %s", exc)
        return None
    agent._background_permit = (permit_id, keys, labels or keys)
    return True


def release_background_attempt(agent: Any, *, succeeded: bool = False) -> None:
    """Return the attempt's permit; a success grows its domains or, on a latency spike, cuts its route.

    Latency is judged per route only: an account's models have different speeds, and only an
    account rate limit is evidence against the whole account."""
    held = getattr(agent, "_background_permit", None)
    if not held:
        return
    agent._background_permit = None
    permit_id, keys, labels = held
    started = getattr(agent, "_current_api_request_started_at", None)
    first_chunk = getattr(agent, "_last_api_first_chunk_at", None)
    now = time.time()
    if not _finite(started):
        started = now
    ttfb = first_chunk - started if succeeded and _finite(first_chunk) else None
    try:
        with _locked_state() as state:
            counts = {key: _in_flight(state, key) for key in keys}
            state["permits"].pop(permit_id, None)
            if not succeeded:
                return
            for index, key in enumerate(keys):
                record = state["domains"].setdefault(key, {"updated_at": now})
                if index == 0 and ttfb is not None and ttfb >= 0 and _latency_spiked(record, ttfb):
                    _cut(state, key, label=labels[index], started_at=started, now=now,
                         cause=f"first byte after {ttfb:.0f}s")
                else:
                    _grow(state, key, label=labels[index], in_flight=counts[key], now=now)
    except OSError as exc:
        logger.warning("Background admission release failed: %s", exc)


def record_congestion(agent: Any, classified: Any) -> None:
    """Cut the failing route's domains for a server-class error, from any turn, attended or not."""
    reason = getattr(classified, "reason", None)
    if reason not in BUDGET_REASONS:
        return
    domains = tuple(zip(_route_domains(agent), _route_labels(agent)))
    domains = domains if reason in _ACCOUNT_REASONS else domains[:1]
    now = time.time()
    raw_started = getattr(agent, "_current_api_request_started_at", None)
    started = raw_started if _finite(raw_started) else now
    cause = f"{reason.value} {getattr(classified, 'status_code', None) or ''}".strip()
    try:
        with _locked_state() as state:
            for key, label in domains:
                _cut(state, key, label=label, started_at=started, now=now, cause=cause)
    except OSError as exc:
        logger.warning("Background admission cut failed: %s", exc)


def route_keys(provider: str, base_url: str, model: str) -> tuple[str, str]:
    """``(route, account)`` admission keys a background attempt on this route acquires."""
    from types import SimpleNamespace
    return _route_domains(SimpleNamespace(provider=provider, base_url=base_url, model=model))


def route_full(provider: str, base_url: str, model: str, *,
               pending: Optional[Mapping[str, int]] = None) -> bool:
    """Whether a background attempt on this route would wait at admission now: its route or
    account domain has as many live permits, plus ``pending[key]`` attempts the caller started
    that have not taken one yet, as its limit. Read-only and lock-free (a torn read is
    unlimited), for callers deciding whether to start work on the route at all."""
    keys = route_keys(provider, base_url, model)
    counts: Mapping[str, int] = pending or {}
    try:
        raw = json.loads(_state_path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    state: dict[str, Any] = {}
    for name in ("domains", "permits"):
        section = raw.get(name)
        state[name] = dict(section) if isinstance(section, dict) else {}
    try:
        _prune(state, time.time())
        return any((limit := _limit(state["domains"].get(key))) is not None
                   and _in_flight(state, key) + max(0, int(counts.get(key, 0))) >= int(limit)
                   for key in keys)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _fresh_kanban_turn(conversation_history: Any, api_call_count: int) -> bool:
    """A worker's first attempt: requeueing it loses no work."""
    from agent.delegation_context import owned_kanban_task
    return bool(owned_kanban_task()) and not conversation_history and int(api_call_count or 0) <= 1


def _throttled_result(agent: Any, messages: Any, conversation_history: Any, api_call_count: int) -> dict[str, Any]:
    from agent.turn_failure_copy import stamp_failure
    text = (f"⏳ {getattr(agent, 'model', '') or 'The model'} is congested; this background task "
            "was requeued instead of adding to the load.")
    agent._flush_status_buffer()
    agent._persist_session(messages, conversation_history)
    return stamp_failure({
        "final_response": text, "messages": messages, "api_calls": api_call_count,
        "completed": False, "failed": True, "error": text,
    }, FailoverReason.rate_limit.value, True)


def _route_name(agent: Any) -> str:
    """``provider/model`` for the parent's status and completion: no endpoint, no credentials."""
    provider, _endpoint, model = _route_parts(agent)
    return f"{provider}/{model}"


def _note_failover(agent: Any, *, waited_s: float, from_route: str) -> None:
    """Record an admission failover where the parent reads it (delegate list and completion route)."""
    to_route = _route_name(agent)
    history = getattr(agent, "_admission_failovers", None)
    history = list(history) if isinstance(history, list) else []
    history.append({"from_route": from_route, "to_route": to_route, "waited_s": int(waited_s)})
    agent._admission_failovers = history[-_FAILOVER_HISTORY:]
    attribution = getattr(agent, "_fallback_attribution", None)
    if isinstance(attribution, dict):
        attribution["fallback_reason"] = "background_admission_wait"
    logger.warning("%sBackground admission: waited %.0fs for %s; failed over to %s",
                   getattr(agent, "log_prefix", ""), waited_s, from_route, to_route)


def admit_background_attempt(
    agent: Any, *, messages: Any, conversation_history: Any, api_call_count: int,
    fail_over: Optional[Callable[[], bool]] = None,
) -> Optional[dict[str, Any]] | object:
    """Admit this attempt, waiting while its domain is full. ``None`` admits; a dict ends the turn
    (interrupted, or a fresh Kanban run throttled for ``REQUEUE_AFTER_S`` and requeued).

    After ``ADMISSION_WAIT_CAP_S`` on one route, ``fail_over`` is asked to move the turn to a later
    chain entry; ``FAILED_OVER`` means it did and the caller restarts the request on that route.
    With nothing to move to the wait goes on, re-asking every cap, and stays visible to the parent.
    """
    release_background_attempt(agent)  # a permit an earlier attempt never reached the call with
    if not is_background_turn(agent):
        return None
    keys, labels = _route_domains(agent), _route_labels(agent)
    deadline = time.monotonic() + REQUEUE_AFTER_S if _fresh_kanban_turn(conversation_history, api_call_count) else None
    waited_since = last_touch = time.monotonic()
    next_failover = waited_since + ADMISSION_WAIT_CAP_S
    announced = False
    try:
        while is_background_turn(agent) and try_acquire(agent, keys, labels) is False:
            now = time.monotonic()
            if not announced:
                announced = True
                agent._admission_wait = {"since": time.time() - (now - waited_since), "route": _route_name(agent)}
                logger.info("%sBackground admission: waiting for %s capacity", getattr(agent, "log_prefix", ""), labels[0])
            if fail_over is not None and now >= next_failover:
                from_route = _route_name(agent)
                if fail_over():
                    _note_failover(agent, waited_s=now - waited_since, from_route=from_route)
                    return FAILED_OVER
                next_failover = now + ADMISSION_WAIT_CAP_S
            if deadline is not None and now >= deadline:
                logger.warning("%sBackground admission: requeueing fresh Kanban run after %.0fs throttled",
                               getattr(agent, "log_prefix", ""), now - waited_since)
                return _throttled_result(agent, messages, conversation_history, api_call_count)
            if now - last_touch >= _ACTIVITY_EVERY_S:
                agent._touch_activity(
                    f"{WAIT_ACTIVITY} on {_route_name(agent)}, {now - waited_since:.0f}s")
                last_touch = now
            from agent.turn_recovery import interruptible_backoff_sleep
            interrupted = interruptible_backoff_sleep(
                agent, POLL_S, None, messages=messages, conversation_history=conversation_history,
                api_call_count=api_call_count, abort_message="Interrupt detected during background admission, aborting.",
                interrupt_text="Operation interrupted: waiting for background admission.",
                activity_label="background admission",
            )
            if interrupted is not None:
                return interrupted
        return None
    finally:
        agent._admission_wait = None
