"""Host-wide retry budget per provider endpoint (gRPC A6 retry throttling).

Every Hermes process on the host (gateway sessions, kanban workers, cron) shares one token bucket
per endpoint, kept under the Hermes root so every profile sees the same count. A failed retry of a
retryable server class takes one token, a validated response gives back ``TOKEN_RATIO``, and a
retry goes out only while the bucket holds more than half of ``MAX_TOKENS``. First attempts are
never throttled. Once the bucket is at or under the threshold, a failing turn skips its remaining
same-route retries, its transport rebuild and its auto-recovery ladder: a pending fallback runs
now, else the turn stops. A full outage therefore costs one attempt per turn instead of several.

Two deliberate departures from A6's example (``maxTokens`` 10, ``tokenRatio`` 0.1, every failed
RPC charged). On 2026-12-05 the OpenAI proxy failed about half of all first attempts with 503
``server_is_overloaded`` while nearly every retry succeeded, and replaying that hour under the
example values refused 333 retries that would have worked. Charging only failed retries (the
signal that retrying is not helping) with 0.5 back per success refused none of them. The bucket
holds 100 so one unattended turn's full same-provider window (about 10 failed retries over
180 s, ``fallback_cooldown``) fits several times over: only many turns failing together spend it,
after 50 failed retries host-wide.

A record nobody touched for ``IDLE_RESET_S`` describes old conditions and reads as full. State
errors fail open: an unreadable or unwritable file allows the retry and logs a warning.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit, urlunsplit

from agent.error_classifier import FailoverReason
from hermes_cli.route_identity import normalize_route_base_url
from hermes_constants import get_default_hermes_root

logger = logging.getLogger(__name__)

MAX_TOKENS = 100.0
TOKEN_RATIO = 0.5
THRESHOLD = MAX_TOKENS / 2
IDLE_RESET_S = 600.0

# Server-side failures a retry might outlast. Client errors, auth and quota walls never count: a
# malformed request or an empty balance says nothing about the endpoint's capacity.
BUDGET_REASONS = frozenset({
    FailoverReason.overloaded, FailoverReason.server_error, FailoverReason.timeout,
    FailoverReason.rate_limit, FailoverReason.upstream_rate_limit,
})


def _state_path() -> Path:
    return get_default_hermes_root() / "state" / "retry_budget.json"


def endpoint_key(agent: Any) -> str:
    """The endpoint the agent is calling now (a fallback's own endpoint once one is active).

    Userinfo, query and fragment are dropped: the key is written to disk and logs, and a URL can
    carry a key or password there."""
    base_url = normalize_route_base_url(getattr(agent, "base_url", "") or "")
    try:
        parts = urlsplit(base_url)
        if parts.scheme and parts.netloc:
            path = parts.path.rstrip("/")
            base_url = urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], path, "", ""))
        else:
            base_url = base_url.split("?", 1)[0].split("#", 1)[0].rsplit("@", 1)[-1]
    except ValueError:
        base_url = ""
    return base_url or str(getattr(agent, "provider", "") or "unknown").strip().lower()


def counts_against_budget(classified: Any) -> bool:
    return getattr(classified, "reason", None) in BUDGET_REASONS


@contextmanager
def _locked_buckets() -> Iterator[dict[str, Any]]:
    """Read-modify-write the bucket map under an exclusive cross-process lock."""
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(".retry_budget.lock").open("a+", encoding="utf-8") as lock_file:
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
                buckets = json.loads(path.read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                buckets = {}
            except ValueError:
                logger.warning("Retry budget state at %s is unreadable; starting every endpoint full", path)
                buckets = {}
            if not isinstance(buckets, dict):
                buckets = {}
            yield buckets
            if buckets:
                # Written in place: only lock holders read it, and a torn write reads as full.
                path.write_text(json.dumps(buckets, sort_keys=True), encoding="utf-8")
            else:
                path.unlink(missing_ok=True)
        finally:
            unlock()


def _tokens(buckets: dict[str, Any], key: str, now: float) -> float:
    record = buckets.get(key)
    if not isinstance(record, dict):
        return MAX_TOKENS
    tokens, updated_at = record.get("tokens"), record.get("updated_at")
    if not isinstance(tokens, (int, float)) or not isinstance(updated_at, (int, float)):
        return MAX_TOKENS
    if not (math.isfinite(tokens) and math.isfinite(updated_at)):
        return MAX_TOKENS
    if now - updated_at > IDLE_RESET_S:
        return MAX_TOKENS
    return min(max(float(tokens), 0.0), MAX_TOKENS)


def record_outcome(key: str, *, failed: bool) -> float | None:
    """Take a token for a failed retry or return ``TOKEN_RATIO`` for a success; the new count.

    ``None`` when the state could not be updated (logged; the budget fails open)."""
    # Healthy host: no file, so a success costs one stat and no lock. A failure racing this check
    # can create the file just after it; the refill lost then is one TOKEN_RATIO, never a refusal.
    if not failed and not _state_path().exists():
        return MAX_TOKENS
    now = time.time()
    try:
        with _locked_buckets() as buckets:
            tokens = _tokens(buckets, key, now)
            tokens = max(tokens - 1.0, 0.0) if failed else min(tokens + TOKEN_RATIO, MAX_TOKENS)
            buckets[key] = {"tokens": round(tokens, 3), "updated_at": now}
            # A full bucket is the default; keep only endpoints still recovering.
            for full in [k for k in buckets if _tokens(buckets, k, now) >= MAX_TOKENS]:
                del buckets[full]
            return tokens
    except OSError as exc:
        logger.warning("Retry budget update failed for %s: %s", key, exc)
        return None


def retry_allowed(key: str) -> bool:
    """True while the endpoint's bucket holds more than ``THRESHOLD`` tokens (A6 throttling)."""
    if not _state_path().exists():
        return True
    try:
        with _locked_buckets() as buckets:
            tokens = _tokens(buckets, key, time.time())
    except OSError as exc:
        logger.warning("Retry budget read failed for %s, allowing the retry: %s", key, exc)
        return True
    if tokens > THRESHOLD:
        return True
    logger.warning(
        "Retry budget spent for %s (%.1f of %.0f tokens): skipping same-route retries", key, tokens, MAX_TOKENS,
    )
    return False


def record_failed_attempt(agent: Any, classified: Any, *, retry_count: int) -> None:
    """Charge the endpoint when a retry (``retry_count`` 2 or more) failed with a server class."""
    if retry_count >= 2 and counts_against_budget(classified):
        record_outcome(endpoint_key(agent), failed=True)


def record_success(agent: Any) -> None:
    record_outcome(endpoint_key(agent), failed=False)


def retry_refused(agent: Any, classified: Any) -> bool:
    """True when this error's retry must be skipped because its endpoint's budget is spent."""
    return counts_against_budget(classified) and not retry_allowed(endpoint_key(agent))
