"""Isolated script and protected-interval lanes beside the general executor.

Due jobs are submitted by business priority (``cron.constants.job_priority_rank``), and the script
lane keeps that order across ticks. The general, reserved and person-send executors stay FIFO.
"""

import concurrent.futures
import heapq
import logging
import threading
import time
from datetime import datetime

from cron.constants import PROTECTED_INTERVAL_MAX_SECONDS, is_protected_interval, job_priority_rank
from hermes_constants import hermes_home_key

logger = logging.getLogger("cron.scheduler")
_CRON_CADENCE_SAMPLES = 30
_frequent_cron_cache: dict[str, bool] = {}
_reserved_pools: dict[str, concurrent.futures.ThreadPoolExecutor] = {}
_lane_pools: dict[str, dict[str, concurrent.futures.ThreadPoolExecutor]] = {
    "reserved": _reserved_pools, "script": {}, "person-send": {},
}
_reserved_claims: dict[str, tuple[str, object]] = {}
_loaded_protected: dict[str, tuple[str, ...]] = {}
_lock = threading.Lock()
_wake = threading.Event()
_tick_scans = threading.local()
_SLOT_WAKE_CHECK_SECONDS = 0.25


PRODUCTION_RANK = 1


class PriorityThreadPoolExecutor:
    """Script-lane executor: best business rank first, FIFO within a rank.

    A thin wrapper over the public ThreadPoolExecutor API. Each submit pushes one entry on a
    heap and exactly one ``_run_next`` token on the inner executor, so tokens always equal
    entries. Whichever worker takes a token runs the best entry queued at that moment: a live
    job submitted behind a backlog overtakes it as soon as any worker frees. Because nothing is
    resubmitted later, the inner executor's own shutdown contract applies unchanged: with
    ``cancel_futures=False`` every queued token still drains and completes its entry. Worker
    count is the inner pool's.
    """

    def __init__(self, max_workers: int, *, thread_name_prefix: str):
        self._inner = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix=thread_name_prefix)
        self._lock = threading.Lock()
        self._heap: list = []
        self._sequence = 0

    def submit(self, fn, /, *args, **kwargs):
        return self.submit_ranked(PRODUCTION_RANK, fn, *args, **kwargs)

    def submit_ranked(self, rank: int, fn, /, *args, **kwargs):
        future = concurrent.futures.Future()
        with self._lock:
            entry = (rank, self._sequence, fn, args, kwargs, future)
            self._sequence += 1
            heapq.heappush(self._heap, entry)
            try:
                self._inner.submit(self._run_next)
            except BaseException:
                self._heap.remove(entry)
                heapq.heapify(self._heap)
                raise
        return future

    def _run_next(self) -> None:
        with self._lock:
            if not self._heap:
                # A token whose submit raised after the inner pool queued it (thread start failed)
                # outlives its removed entry; it has nothing to run.
                return
            _, _, fn, args, kwargs, future = heapq.heappop(self._heap)
        if future.set_running_or_notify_cancel():
            try:
                future.set_result(fn(*args, **kwargs))
            except BaseException as exc:  # health: allow BLE001 -- executor boundary: the caller's Future owns the exception, exactly as ThreadPoolExecutor's own worker does
                future.set_exception(exc)

    def shutdown(self, wait=True, *, cancel_futures=False):
        if cancel_futures:
            with self._lock:
                pending = [entry[-1] for entry in self._heap]
            for future in pending:
                future.cancel()
        # Tokens for cancelled entries still pop and skip them, keeping the count exact.
        self._inner.shutdown(wait=wait, cancel_futures=False)


def submit_ranked(pool, job: dict, fn, /, *args):
    """Submit with the job's business rank when the pool orders by rank; plain pools ignore it."""
    if isinstance(pool, PriorityThreadPoolExecutor):
        return pool.submit_ranked(job_priority_rank(job), fn, *args)
    return pool.submit(fn, *args)


class AgentAdmissionRequired(Exception):
    """The persisted fire requires agent capacity, not the script-only lane."""

    lane = "general"


class ScriptAdmissionRequired(AgentAdmissionRequired):
    """A queued person-send no longer qualifies for its dedicated lane."""

    lane = "script"


PERSON_SEND_MARKER = b"# hermes: person-send"
_SHEBANG_LINE_LIMIT = 256


def is_person_send(job: dict) -> bool:
    """Author opt-in for frozen one-shot sends, never a name/path heuristic.

    This scheduling declaration is not authorization or a sandbox. Existing
    script timeout, lifecycle guard and provider-side send checks still apply.
    The marker is line 1, or line 2 when line 1 is a `#!` shebang. Read at most two
    bounded lines inside this profile's validated scripts root.
    """
    schedule = job.get("schedule")
    if (not job.get("no_agent") or job.get("deliver") != "local"
            or not isinstance(schedule, dict) or schedule.get("kind") != "once"):
        return False
    from pathlib import Path
    from cron import scheduler
    from cron.lifecycle_guard import _on_cloud_path

    try:
        root = (scheduler._get_hermes_home() / "scripts").resolve()
        raw = Path(job.get("script") or "").expanduser()
        path = (raw if raw.is_absolute() else root / raw).resolve()
        if not path.is_relative_to(root) or _on_cloud_path(path) or not path.is_file():
            return False
        with path.open("rb") as script:
            first = script.readline(_SHEBANG_LINE_LIMIT)
            if first.rstrip(b"\r\n") == PERSON_SEND_MARKER:
                return True
            # A complete shebang line may precede the marker; nothing else may.
            if not (first.startswith(b"#!") and first.endswith(b"\n")):
                return False
            return script.readline(len(PERSON_SEND_MARKER) + 2).rstrip(b"\r\n") == PERSON_SEND_MARKER
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def script_pool(home, lane="script"):
    """Share the existing profile-owned auxiliary-pool lifecycle for script classes."""
    with _lock:
        return _get_lane_pool(hermes_home_key(home), lane)


def _frequent_cron_expr(expr: str) -> bool:
    """Median gap over the next fires is at most the protected bound.

    The median keeps the answer stable across a window edge: ``* 9-17 * * *`` stays frequent
    at 17:59, while ``0,1 18 * * *`` (two fires a minute apart once a day) does not.
    """
    if expr in _frequent_cron_cache:
        return _frequent_cron_cache[expr]
    from cron import jobs as job_store

    if not job_store._ensure_croniter():
        return False  # Not cached: a transient import failure must not pin the answer.
    try:
        fires = job_store.croniter(expr, job_store._hermes_now())
        times = [fires.get_next(datetime) for _ in range(_CRON_CADENCE_SAMPLES + 1)]
    except Exception:  # health: allow BLE001 -- croniter raises several types for a bad expression
        result = False
    else:
        gaps = sorted((b - a).total_seconds() for a, b in zip(times, times[1:]))
        result = 0 < gaps[len(gaps) // 2] <= PROTECTED_INTERVAL_MAX_SECONDS
    _frequent_cron_cache[expr] = result
    return result


def _is_protected(job: dict) -> bool:
    """Short intervals, plus agent cron expressions with the same cadence.

    The guarantee must survive an every-minute job changing notation. Script-only cron jobs
    stay out: they already bypass agent waiters on the script lane and would otherwise take
    the single reservation ahead of the agent job that needs it.
    """
    if is_protected_interval(job):
        return True
    schedule = job.get("schedule") or {}
    return (not job.get("no_agent") and isinstance(schedule, dict)
            and schedule.get("kind") == "cron" and _frequent_cron_expr(str(schedule.get("expr") or "")))


def reserved_job_id(jobs: list[dict], home) -> str | None:
    """Select the best-impact eligible protected job; ties retain persisted store order."""
    from cron.jobs import is_job_runnable, is_terminal_job

    eligible = tuple(
        str(job["id"]) for job in sorted(
            jobs, key=job_priority_rank)
        if _is_protected(job) and is_job_runnable(job) and not is_terminal_job(job))
    key = hermes_home_key(home)
    with _lock:
        held = _reserved_claims.get(key)
        loaded = eligible
        if held is not None and held[0] not in eligible:
            loaded = (held[0], *eligible)
        if _loaded_protected.get(key) != loaded:
            _loaded_protected[key] = loaded
            if len(loaded) > 1:
                logger.error(
                    "Cron has %d protected interval jobs but only 1 reserved worker; "
                    "%s use the general pool best-effort (FIFO), or the script lane for no_agent jobs",
                    len(loaded), ", ".join(loaded[1:]))
    return eligible[0] if eligible else None


def submit_due_jobs(due_jobs: list[dict], pool, process_job) -> list:
    """Keep agent FIFO bounded without putting script-only fires behind agent waiters."""
    from cron import jobs, scheduler

    home = scheduler._get_hermes_home()
    # The due subset omits future protected jobs, so reservation needs the full store order.
    reserved_id = reserved_job_id(jobs.load_jobs(), home)
    with _lock:
        held = _reserved_claims.get(hermes_home_key(home))
        if held is not None and held[0] != reserved_id:
            # Selection can change while the previous owner still holds its fenced slot.
            # Treat the replacement as overflow, keeping its place in the general FIFO.
            reserved_id = None
    due_jobs = sorted(due_jobs, key=job_priority_rank)
    futures = []
    # Start the reserved lane before general submission bookkeeping. Within a rank, due-scan
    # order is kept for every lane (including protected extras in the general pool).
    for job in due_jobs:
        if job["id"] == reserved_id:
            future = submit_reserved(job, process_job)
            if future is not None:
                futures.append(future)
            break
    for job in due_jobs:
        if job["id"] == reserved_id:
            continue
        # Only no_agent guarantees no model work. Monitor/pre-run scripts may wake an agent.
        if job.get("no_agent"):
            lane = "person-send" if is_person_send(job) else "script"
            future = scheduler._submit_with_guard(
                job, script_pool(home, lane), process_job, dispatch_lane=lane)
        else:
            future = scheduler._submit_with_guard(job, pool, process_job)
        if future is not None:
            futures.append(future)
    return futures


def _get_lane_pool(key: str, lane: str) -> concurrent.futures.ThreadPoolExecutor:
    """Called under _lock. Bound each profile's scripts; keep its reservation serial."""
    pools = _lane_pools[lane]
    pool = pools.get(key)
    if pool is None:
        pool = (PriorityThreadPoolExecutor(max_workers=4, thread_name_prefix="cron-script")
                if lane == "script" else concurrent.futures.ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix=f"cron-{lane}"))
        pools[key] = pool
    return pool


def submit_reserved(job: dict, process_job):
    """Keep the reservation until the existing running-job release passes its process fence."""
    from cron import scheduler

    home = scheduler._get_hermes_home()
    key = hermes_home_key(home)
    token = object()
    with _lock:
        if key in _reserved_claims:
            return None
        pool = _get_lane_pool(key, "reserved")
        _reserved_claims[key] = (job["id"], token)
    try:
        future = scheduler._submit_with_guard(
            job, pool, process_job, registration_owner=token, dispatch_lane="reserved")
    except BaseException:
        _release_unsubmitted(key, token)
        raise
    if future is None:
        _release_unsubmitted(key, token)
    return future


def _release_unsubmitted(key, token) -> None:
    with _lock:
        claim = _reserved_claims.get(key)
        if claim is not None and claim[1] is token:
            _reserved_claims.pop(key)


def worker_released(inflight_key: tuple, owner, *, wake: bool = True) -> None:
    """Called only AFTER the running claim passes the detached-process exit fence."""
    with _lock:
        claim = _reserved_claims.get(inflight_key[0])
        if claim is not None and claim[0] == inflight_key[1] and claim[1] is owner:
            _reserved_claims.pop(inflight_key[0])
    # Failed dispatches return their claim too, but have freed no worker capacity.
    if wake:
        _wake.set()


def discard_reserved_pools(home_keys) -> None:
    for key in home_keys:
        with _lock:
            pools = [lane.pop(key) for lane in _lane_pools.values() if key in lane]
            _loaded_protected.pop(key, None)
        for pool in pools:
            pool.shutdown(wait=False, cancel_futures=False)


def shutdown_reserved_pools() -> None:
    for lane in _lane_pools.values():
        for pool in list(lane.values()):
            pool.shutdown(wait=True, cancel_futures=False)
        lane.clear()


def note_due_scan(started_at: datetime) -> None:
    """Only an ungated scan can leave a newly crossed deadline needing a prompt rescan."""
    from cron import scheduler

    if not hasattr(_tick_scans, "started"):
        _tick_scans.started = {}
    _tick_scans.started[hermes_home_key(scheduler._get_hermes_home())] = started_at


def next_due_wait(max_wait: float) -> float:
    """Read, never claim/advance, the active home's next eligible deadline.

    In-flight records rely on release wakes. Only deadlines crossed since this tick's
    ungated scan get a bounded rescan. Already-due records were deliberately skipped.
    """
    from cron import jobs, scheduler

    wait = max_wait
    now = jobs._hermes_now().timestamp()
    scanned_at = getattr(_tick_scans, "started", {}).pop(
        hermes_home_key(scheduler._get_hermes_home()), None)
    # Reload after dispatch: workers may have completed and rearmed since reservation selection.
    for job in jobs.load_jobs():
        if (not jobs.is_job_runnable(job) or jobs.is_terminal_job(job)
                or scheduler.is_job_running(job["id"])):
            continue
        due = jobs._parse_aware(job.get("next_run_at"))
        if due is not None:
            remaining = due.timestamp() - now
            if remaining > 0:
                wait = min(wait, remaining)
            elif scanned_at is not None and due > scanned_at:
                wait = min(wait, 1.0)
    return wait


def due_wait_for_homes(max_wait: float, profile_homes=None) -> float:
    """The multiplex ticker sleeps to the earliest deadline in any served home's scope."""
    from cron.scheduler_provider import _profile_cron_scope, _profile_entry

    try:
        if profile_homes is None:
            return next_due_wait(max_wait)
        for entry in profile_homes:
            with _profile_cron_scope(_profile_entry(entry)[1]):
                max_wait = min(max_wait, next_due_wait(max_wait))
    except Exception:
        logger.warning("Cron next-deadline scan failed; retaining heartbeat wait", exc_info=True)
    return max_wait


def begin_tick() -> None:
    # Releases before this tick are already visible to its due scan.
    _wake.clear()
    _tick_scans.started = {}


def wait_for_next_tick(stop_event, timeout, *, max_wait, failures=0, profile_homes=None):
    wait = min(timeout, max_wait)
    if failures:
        # Slot releases must not turn fd-exhaustion backoff into a retry burst.
        stop_event.wait(wait)
        return
    wait = due_wait_for_homes(wait, profile_homes)
    wait_for_tick(stop_event, wait)


def wait_for_tick(stop_event, timeout: float) -> None:
    """Slot releases interrupt the deadline wait. Keep stop_event's shutdown bound small too."""
    if timeout <= 0:
        stop_event.wait(0)
        return
    deadline = time.monotonic() + timeout
    while not stop_event.is_set():
        if _wake.is_set():
            _wake.clear()
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        stop_event.wait(min(remaining, _SLOT_WAKE_CHECK_SECONDS))


def completion_next_run(job: dict, next_run: str | None) -> str | None:
    """Spend scheduling/spawn headroom only for the protected completion cadence."""
    from datetime import timedelta
    from cron.constants import PROTECTED_INTERVAL_HEADROOM_SECONDS

    if next_run is not None and is_protected_interval(job):
        return (datetime.fromisoformat(next_run) - timedelta(
            seconds=PROTECTED_INTERVAL_HEADROOM_SECONDS)).isoformat()
    return next_run
