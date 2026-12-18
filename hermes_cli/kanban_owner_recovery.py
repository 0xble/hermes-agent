"""Read-only canonical admission fences for dispatcher reclaim paths."""
import json
from pathlib import Path
import time
import psutil


def _owner_receipt(conn, task_id):
    """The parsed ``owner_admitted`` receipt of the task's CURRENT run, or None.

    The receipt is the owner's pointer to its own admission ledger. No receipt means the run
    never reached an owner (a plain dispatcher worker): nothing about it is ambiguous.
    """
    marker = conn.execute(
        "SELECT e.payload FROM task_events e JOIN tasks t ON t.current_run_id=e.run_id "
        "WHERE t.id=? AND e.task_id=t.id AND e.kind='owner_admitted' ORDER BY e.id DESC LIMIT 1",
        (task_id,)).fetchone()
    if marker is None:
        return None
    try:
        receipt = json.loads(marker['payload'])
    except (ValueError, TypeError):
        return {}
    return receipt if isinstance(receipt, dict) else {}


def _admission_row(receipt):
    """``(status, outcome)`` from the owner ledger ``receipt`` names, or None when unreadable.

    None is "the owner said nothing we can read" — never "the owner said the attempt ended".
    """
    if not receipt:
        return None
    from persistence.core.errors import STORE_FAILURES
    from persistence_assembly import open_persistence_reader

    try:
        session_id, request_id = receipt['session_id'], receipt['request_id']
        if session_id is None or request_id is None:
            return None  # a NULL identity names no row, while match() drops a None filter
        with open_persistence_reader(Path(receipt['db'])) as owner:
            rows = owner.admissions.match(session_id=session_id, request_id=request_id)
    except (OSError, KeyError, TypeError, ValueError, *STORE_FAILURES):
        return None
    return (rows[0].status, rows[0].outcome) if rows else None


def _has_worker_pid(conn, task_id) -> bool:
    row = conn.execute("SELECT worker_pid FROM tasks WHERE id=?", (task_id,)).fetchone()
    return row is not None and row['worker_pid'] is not None


def owner_reclaim_paused(conn, task_id):
    """Missing/ambiguous owner receipts never authorize another attempt."""
    receipt = _owner_receipt(conn, task_id)
    if receipt is None:
        return False
    try:
        row = _admission_row(receipt)
        if row is not None and row[0] == 'terminal':
            # Interrupted still pauses the generic reclaim paths; owner_attempt_provably_over decides
            # when nothing can still be running it.
            return row[1] == 'interrupted'
        if row is None or row[0] in {'queued', 'unknown'}:
            return True
        if not _has_worker_pid(conn, task_id):
            # Without a submitter pid to extend or signal, release_stale_claims cannot tell a live
            # started admission from a stranded claim; hold until adopted or settled.
            return True
        from hermes_cli.process_identity import worker_birth
        return worker_birth(psutil.Process(receipt['pid'])) != receipt['birth']
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        return True


def _latest_run_event(conn, task_id, kind):
    """The newest ``kind`` payload on the task's CURRENT run, or ``{}``.

    A payload that cannot be read is not a payload that says the attempt is over, so
    callers treat ``{}`` as "no evidence" rather than as an absence.
    """
    row = conn.execute(
        "SELECT e.payload FROM task_events e JOIN tasks t ON t.current_run_id=e.run_id "
        "WHERE t.id=? AND e.task_id=t.id AND e.kind=? ORDER BY e.id DESC LIMIT 1",
        (task_id, kind)).fetchone()
    try:
        payload = json.loads(row['payload']) if row else {}
    except (ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _host_local_lock(lock) -> bool:
    """True when ``lock`` was issued by this host — the only pids we can judge."""
    from hermes_cli import kanban_db as kb
    return bool(lock) and str(lock).startswith(kb._host_prefix())


def bound_interpreter_gone(conn, task_id):
    """True when the owner bound an interpreter to the task's current run and it is dead."""
    bound = _latest_run_event(conn, task_id, 'worker_bound')
    if not bound:
        return False
    from hermes_cli.kanban_db_dispatch import _worker_alive
    return not _worker_alive(bound.get('pid'), bound.get('started_at'))


def _owner_process_gone(receipt) -> bool:
    """True when the receipt's own pid is gone, or its number now belongs to another process.

    The identity rule ``owner_reclaim_paused`` already applies: a live pid whose ``birth``
    differs is a recycled number, not the owner. A zombie keeps its birth until reaped but has
    already exited, so liveness goes through the dispatcher's zombie-aware ``_pid_alive``. A live pid we cannot compare (no ``birth``
    recorded) and an unreadable one are never proof of death.
    """
    try:
        pid = int(receipt['pid'])
    except (KeyError, TypeError, ValueError):
        return False
    from hermes_cli import kanban_db as kb
    if not kb._pid_alive(pid):
        return True  # absent, or an exited zombie still waiting to be reaped
    try:
        from hermes_cli.process_identity import worker_birth
        current = worker_birth(psutil.Process(pid))
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False
    birth = receipt.get('birth')
    return birth is not None and current != birth


def _run_worker_pids(conn, task_row, task_id):
    """Every worker pid recorded for the task's current run, with its spawn fingerprint."""
    recorded = [(task_row['worker_pid'], task_row['worker_started_at'])]
    for kind in ('spawned', 'worker_bound'):
        payload = _latest_run_event(conn, task_id, kind)
        recorded.append((payload.get('pid'), payload.get('started_at')))
    return [(int(pid), fingerprint) for pid, fingerprint in recorded if pid]


def owner_attempt_provably_over(conn, task_id) -> bool:
    """True when an unresolved owner receipt cannot still be executing this attempt.

    ``owner_reclaim_paused`` is about effects: an admission that may still be in flight is
    never repeated. It must not also mean the run keeps its claim forever. A paused run whose
    owner died, or whose owner settled the admission after losing its worker, may never have
    written a ``worker_bound`` event, so ``bound_interpreter_gone`` cannot speak for it. This
    asks the question that matters — can anything still be executing this attempt? — from
    evidence the board already keeps:

      * the run never bound an interpreter (a bound run is the crash sweep's to book);
      * every worker pid recorded for the run (``tasks.worker_pid``, its ``spawned`` and
        ``worker_bound`` events) is dead or recycled;
      * and the owner's own admission is SETTLED (``status='terminal'``) with at least one
        recorded pid, or the host-local claim has EXPIRED with no heartbeat inside
        ``DEFAULT_CLAIM_HEARTBEAT_MAX_STALE_SECONDS`` and the admission is settled or (pids
        recorded) the owner's process is gone.

    A settled admission outranks the owner's liveness: the owner is usually the long-lived
    gateway, alive by design, and it settles a lost managed worker's admission without
    extending the claim.

    Missing evidence is never proof: no receipt, a live pid whose identity cannot be
    compared, no recorded pid inside the claim's TTL, or an unreadable clock all return False
    and the pause holds.
    """
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_dispatch import _worker_alive
    if _latest_run_event(conn, task_id, 'worker_bound'):
        return False  # a bound run is the crash sweep's to book (bound_interpreter_gone)
    receipt = _owner_receipt(conn, task_id)
    if receipt is None:
        return False  # no receipt: this pause did not come from an owner attempt
    row = conn.execute(
        "SELECT claim_lock, claim_expires, worker_pid, worker_started_at, last_heartbeat_at "
        "FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None or not _host_local_lock(row['claim_lock']):
        return False
    pids = _run_worker_pids(conn, row, task_id)
    if any(_worker_alive(pid, fingerprint) for pid, fingerprint in pids):
        return False
    admission = _admission_row(receipt)
    settled = admission is not None and admission[0] == 'terminal'
    if settled and pids:
        return True
    now = int(time.time())
    expires = kb._to_epoch(row['claim_expires'])
    if expires is None or expires >= now:
        return False
    heartbeat = kb._to_epoch(row['last_heartbeat_at'])
    if heartbeat is not None and now - heartbeat <= kb.DEFAULT_CLAIM_HEARTBEAT_MAX_STALE_SECONDS:
        return False
    # A lapsed claim: a settled admission is proof; an unsettled one needs recorded pids and a dead owner.
    return settled or (bool(pids) and _owner_process_gone(receipt))


def owner_attempt_note(conn, task_id, lost=None) -> str:
    """One clause naming why the owner says the attempt ended, or ``""``.

    The reclaim paths put this in the run error so the board says what happened instead of
    a bare ``stale_lock=``: a managed worker that died (its owner recorded ``worker_lost``,
    passed as ``lost`` when the caller already read it) is a different fault from a worker
    that never started.
    """
    if lost is None:
        lost = _latest_run_event(conn, task_id, 'worker_lost')
    reason = str(lost.get('reason') or '')
    if reason:
        return f"managed worker lost: {reason[:80]}"
    receipt = _owner_receipt(conn, task_id)
    if receipt is None:
        return ""
    admission = _admission_row(receipt)
    if admission is not None and admission[0] == 'terminal':
        return f"owner admission settled {admission[1] or 'terminal'}"
    return ""


# Consecutive owner restarts a card is re-queued for free; the next one is charged as a failure, so a
# card whose attempts keep taking its owner down still reaches its retry budget.
OWNER_RESTART_LIMIT = 3

def _proven_startup_loss(conn, task_id, lost, dead):
    from agent.managed_worker import MCP_DISCOVERY_TIMEOUT
    from hermes_cli.turn_exit import KANBAN_OWNER_SILENT_EXIT_CODE

    if dead.rate_limited or dead.terminal_provider:
        return False
    if lost.get("reason") == MCP_DISCOVERY_TIMEOUT and lost.get("bound") is True:
        bound = _latest_run_event(conn, task_id, "worker_bound")
        return (type(lost.get("pid")) is int and lost["pid"] > 0
                and type(bound.get("pid")) is int and bound["pid"] == lost["pid"]
                and isinstance(lost.get("claim_lock"), str)
                and bound.get("claim_lock") == lost["claim_lock"] == dead.event_payload.get("claimer")
                and not _has_execution_event(conn, task_id, ("worker_result",)))
    # The owner must commit its marker under this same write lock before it
    # can submit. A missing reply alone cannot prove the attempt was unstarted.
    return (dead.kind == "nonzero_exit" and dead.code == KANBAN_OWNER_SILENT_EXIT_CODE
            and not _has_execution_event(conn, task_id,
                                         ("owner_admitted", "worker_lost", "worker_bound", "worker_result")))


def _has_execution_event(conn, task_id, kinds):
    # An unreadable payload still counts as an event, not proof of absence.
    placeholders = ",".join("?" for _ in kinds)
    return conn.execute(
        f"SELECT 1 FROM task_events e JOIN tasks t ON t.current_run_id=e.run_id "
        f"WHERE t.id=? AND e.task_id=t.id AND e.kind IN ({placeholders}) LIMIT 1",
        (task_id, *kinds),
    ).fetchone() is not None


def owner_restart_streak(conn, task_id) -> int:
    """The card's trailing closed runs re-queued for an owner restart (``owner_restart`` in the run
    metadata); any other closed run ends the streak."""
    rows = conn.execute("SELECT metadata FROM task_runs WHERE task_id=? AND ended_at IS NOT NULL "
                        "ORDER BY id DESC LIMIT ?", (task_id, OWNER_RESTART_LIMIT)).fetchall()
    streak = 0
    for row in rows:
        try:
            marked = json.loads(row["metadata"] or "{}").get("owner_restart") is True
        except (ValueError, TypeError, AttributeError):
            marked = False
        if not marked:
            break
        streak += 1
    return streak


def _restart_metadata(conn, task_id, lost, exit_code):
    """An exact-run result beats a loss note. Cap inferred recoveries, not explicit Stops."""
    from hermes_cli.turn_exit import KANBAN_OWNER_STOP_EXIT_CODE
    if exit_code == KANBAN_OWNER_STOP_EXIT_CODE or (
        exit_code is None and lost.get('restart') is True and lost.get('drain_stop') is True
    ):
        return {'owner_restart': True, 'infrastructure': True}
    # The turn the restart cut short returns exit 1 ("gateway restarted, no reply") after boot
    # recovery recorded ``owner restarted``; that pair is the restart, not a card failure.
    # Any other code stays the card's: terminal and provider failures are never reinterpreted, and
    # a result that recorded a terminal storage failure is parked for reconciliation instead.
    cut_short = (exit_code == 1 and lost.get('reason') == 'owner restarted'
                 and not terminal_storage_failure(conn, task_id))
    if (exit_code is None or cut_short) and lost.get('restart') is True \
            and owner_restart_streak(conn, task_id) < OWNER_RESTART_LIMIT:
        return {'owner_restart': True}
    return {}


def owner_restart_metadata(conn, task_id, lost=None) -> dict:
    """The uncharged verdict, if any, for a TTL reclaim or a runtime timeout."""
    if lost is None:
        lost = _latest_run_event(conn, task_id, "worker_lost")
    task = conn.execute('SELECT worker_pid, claim_lock FROM tasks WHERE id=?', (task_id,)).fetchone()
    code = managed_run_exit_code(conn, task_id, task['worker_pid'], task['claim_lock']) if task else None
    return _restart_metadata(conn, task_id, lost, code) or _unstarted_loss_metadata(conn, task_id, lost)


def _unstarted_loss_metadata(conn, task_id, lost) -> dict:
    """A reclaim's verdict for a worker that lost its owner link before binding to the card.

    The same bounded, uncharged booking ``apply_attempt_note`` gives that loss when the worker's
    death is seen first, so the verdict does not depend on which reclaim path wins. Past the
    streak cap the run is still marked (so the streak holds) but charged.
    """
    if lost.get('reason') != 'managed_worker_failed' or _has_execution_event(
            conn, task_id, ('worker_bound', 'worker_result')):
        return {}
    from hermes_cli.kanban_db_dispatch import STORAGE_TRANSIENT_RETRY_LIMIT, _storage_transient_streak
    return {'storage_transient': True, 'unstarted': True,
            'infrastructure': _storage_transient_streak(conn, task_id) < STORAGE_TRANSIENT_RETRY_LIMIT}


def reclaim_verdict(conn, task_id, claim_lock) -> tuple[str, dict]:
    """A stale-lock reclaim's ``(run error, run metadata extra)``: the error names how the attempt
    ended when the owner recorded it, and a free owner restart is marked ``owner_restart`` (not
    charged, and counted toward the card's restart streak)."""
    lost = _latest_run_event(conn, task_id, "worker_lost")
    note = owner_attempt_note(conn, task_id, lost)
    extra = owner_restart_metadata(conn, task_id, lost)
    return f"stale_lock={claim_lock}" + (f" [{note}]" if note else ""), extra


def apply_attempt_note(conn, task_id, pid, dead, *, exit_code=None) -> None:
    """Fold the owner's own record of how the attempt ended into ONE dead worker's booking.

    A bound interpreter whose ``worker_result`` says exit 0 after its managed execution was
    lost reads as a protocol violation. The owner's ``worker_lost`` evidence outranks it: the
    turn never finished, so it books as a crash and charges the breaker, and the
    protocol-violation streak (which reads the persisted payload) does not count it. A loss the
    owner recorded as its own restart, or an owner-stop exit, books as a re-queue instead with no
    charge. Only inferred recoveries are subject to ``OWNER_RESTART_LIMIT``.
    """
    lost = _latest_run_event(conn, task_id, "worker_lost")
    from hermes_cli.turn_exit import KANBAN_OWNER_STOP_EXIT_CODE
    evidence = KANBAN_OWNER_STOP_EXIT_CODE if dead.owner_restart else exit_code
    extra = {} if dead.rate_limited or dead.terminal_provider else _restart_metadata(conn, task_id, lost, evidence)
    restart = bool(extra) or (evidence is None and lost.get('restart') is True
                              and not (dead.rate_limited or dead.terminal_provider))
    note = owner_attempt_note(conn, task_id, lost) or ("owner restarted" if restart else "")
    if extra:
        # The owner stopped under this attempt (its turn never settled): re-queue, never charge.
        dead.owner_restart, dead.protocol_violation, dead.event_kind = True, False, "reclaimed"
        dead.event_payload.pop("protocol_violation", None)
        dead.infrastructure = extra.get('infrastructure', False)
        dead.event_payload.update(extra, exit_kind=dead.kind, **({"worker_lost": lost} if lost else {}))
    elif restart:
        # Past the free streak: this restart is charged as a crash.
        dead.owner_restart, dead.protocol_violation, dead.event_kind = False, False, "crashed"
        dead.event_payload.pop("protocol_violation", None)
        dead.event_payload.pop("owner_restart", None)
        dead.event_payload.update(owner_restart_limit=OWNER_RESTART_LIMIT, exit_kind=dead.kind)
        from hermes_cli.kanban_db_dispatch import WORKER_OUTPUT_SEP
        _head, sep, output = dead.error_text.partition(WORKER_OUTPUT_SEP)
        dead.error_text = (f"pid {pid} ended in its owner's restart {OWNER_RESTART_LIMIT + 1} times in a row; "
                           f"charged as a failure{sep}{output}")
    elif lost:
        from hermes_cli import kanban_db_dispatch
        dead.event_payload["worker_lost"] = lost
        if (str(lost.get("reason") or "") == "EOFError"
                and kanban_db_dispatch._is_provider_wall_output(dead.error_text)):
            # The pipe closed after every provider route failed. The typed exit/result frame was
            # lost with it, but the last output is specific enough to distinguish this from an
            # ambiguous EOF. Reuse the bounded host-transient path: no charge until its cap.
            kanban_db_dispatch._mark_storage_transient(conn, task_id, dead, provider_wall=True)
        if dead.protocol_violation:
            from hermes_cli.kanban_db_dispatch import _PROTOCOL_VIOLATION_ERROR
            dead.protocol_violation = False
            dead.event_payload.pop("protocol_violation", None)
            dead.event_payload["exit_kind"] = dead.kind
            dead.event_kind = "crashed"
            # Keep the worker's last output that _classify_dead_worker appended.
            dead.error_text = (f"pid {pid} exited cleanly after its managed worker was lost."
                               + dead.error_text.removeprefix(_PROTOCOL_VIOLATION_ERROR))
        if (lost.get("reason") == "managed_worker_failed"
                and not _has_execution_event(conn, task_id, ("worker_bound", "worker_result"))):
            # The worker lost its owner link before binding to the card (``worker.adopt`` behind a
            # gateway handshake that timed out under load): no card code ran, so a retry is safe,
            # bounded by the same streak cap as other host-transient losses. A bare EOF stays
            # charged: the pipe closing says nothing about whether the worker started.
            kanban_db_dispatch._mark_storage_transient(conn, task_id, dead, unstarted=True)
        elif lost.get("reason") == "managed_worker_failed" and kanban_db_dispatch._OWNER_DEADLINE_RE.search(dead.error_text or ""):
            # The turn ran, but its owner link outlived the retry deadline while the gateway stayed up
            # (one stalled writer lock fails every live worker at once). The loss is the host's, so it is
            # re-queued without a charge, bounded by the same streak cap.
            kanban_db_dispatch._mark_storage_transient(conn, task_id, dead, owner_deadline=True)
    if not restart and _proven_startup_loss(conn, task_id, lost, dead):
        dead.infrastructure = True
        dead.event_payload["infrastructure"] = True
    if not note:
        return
    dead.event_payload["attempt_note"] = note
    # Before the worker's own output: the stored error is capped, and the output may be long.
    from hermes_cli.kanban_db_dispatch import WORKER_OUTPUT_SEP
    head, sep, output = dead.error_text.partition(WORKER_OUTPUT_SEP)
    dead.error_text = f"{head} [{note}]{sep}{output}"


def owner_reclaim_blocked(conn, task_id, *, crash_sweep=False, terminating=False) -> bool:
    """True when a reclaim path must leave this task alone.

    The pause protects the effects of an attempt that may still be in flight, and stops
    holding the claim as soon as nothing can still be executing it. A run whose bound
    interpreter is dead stays the crash sweep's alone (``crash_sweep=True``), so it is booked
    ``crashed`` and re-queued once rather than ``reclaimed`` by whichever path ticks first. A
    run that never bound one is released by any path once ``owner_attempt_provably_over``:
    the shape that used to be unreclaimable forever, because ``bound_interpreter_gone`` was the
    only override and it needs the ``worker_bound`` event that run never wrote.
    """
    # Only the crash sweep parks a failed save for reconciliation, even on an expired lease. A
    # host-local timeout may still end a submitter stuck on an unsettled receipt (``terminating``);
    # its post-kill re-check keeps the claim, so the crash sweep parks the run, never releases it.
    if not crash_sweep and terminal_storage_failure(conn, task_id):
        return not (terminating and _host_local_lock(_claim_lock(conn, task_id)))
    if crash_sweep and bound_result_pending(conn, task_id):
        return True
    if crash_sweep and terminal_storage_failure(conn, task_id):
        return False  # parked for reconciliation, never re-queued: safe under any receipt
    if not owner_reclaim_paused(conn, task_id):
        return False
    if crash_sweep and bound_interpreter_gone(conn, task_id):
        return False
    return not owner_attempt_provably_over(conn, task_id)


def owner_reclaim_blocked_after_kill(conn, task_id, *, signalled: bool) -> bool:
    """The under-lock re-check for a reclaim path, after its termination step.

    When this host just signalled the run's worker (``signalled``), killing it takes its bound
    interpreter down too (``_watch_submitter``) and the owner settles the admission ``unknown``:
    a pause this path caused itself, which would leave a timed-out run for the crash sweep to
    misbook ``crashed``. Only an interpreter still LIVE (one that bound after the first look)
    keeps the claim. Without a local signal (a foreign-host claim) the bound interpreter's pid
    means nothing here, so a "dead" reading is no proof and the plain gate applies.
    """
    # A failed save is the crash sweep's to park, and a live bound interpreter may still be
    # writing its result: neither is released here, whichever path killed what.
    return (owner_reclaim_blocked(conn, task_id, crash_sweep=signalled)
            or terminal_storage_failure(conn, task_id) or bound_result_pending(conn, task_id))


def _claim_lock(conn, task_id):
    row = conn.execute('SELECT claim_lock FROM tasks WHERE id=?', (task_id,)).fetchone()
    return row['claim_lock'] if row is not None else None


def terminal_storage_failure(conn, task_id):
    """Only the bound turn's typed failure, never a cleanup error, log tail or missing reply.

    This is durable evidence that replay is unsafe, so any host may recognize it. Only the
    claim's own host may judge its pids and dispose of the run.
    """
    result = _latest_run_event(conn, task_id, 'worker_result')
    if (result.get('terminal_storage_failure') is not True
            or type(result.get('exit_code')) is not int or result['exit_code'] != 1):
        return False
    bound = _latest_run_event(conn, task_id, 'worker_bound')
    lock = _claim_lock(conn, task_id)
    return (type(result.get('pid')) is int and result['pid'] > 0
            and type(bound.get('pid')) is int and bound['pid'] == result['pid']
            and lock is not None and bound.get('claim_lock') == result.get('claim_lock') == lock)


def bound_result_pending(conn, task_id):
    """True while this host's bound interpreter is alive and has not recorded its result.

    The interpreter stops watching its submitter once its turns end, before its result write
    takes the board lock, so a dead submitter is no proof that the attempt's verdict is in.
    """
    if not _host_local_lock(_claim_lock(conn, task_id)):
        return False
    bound = _latest_run_event(conn, task_id, 'worker_bound')
    if type(bound.get('pid')) is not int or bound['pid'] <= 0:
        return False
    if _latest_run_event(conn, task_id, 'worker_result').get('pid') == bound['pid']:
        return False
    from hermes_cli.kanban_db_dispatch import _worker_alive
    return _worker_alive(bound['pid'], bound.get('started_at'))


def wait_for_bound_result(conn, task_id, attempts=10, delay=0.5):
    """After a termination, give the bound interpreter ~5 s to exit or record its result.

    Called outside the write transaction, so the interpreter's own result write can land.
    """
    for _ in range(attempts):
        if not bound_result_pending(conn, task_id):
            return
        time.sleep(delay)


def managed_run_result(conn, task_id):
    """The current run's latest ``worker_result`` payload. Callers first prove it is this run's
    own with :func:`managed_run_exit_code`."""
    return _latest_run_event(conn, task_id, 'worker_result')


def managed_run_exit_code(conn, task_id, worker_pid, claim_lock):
    """The exit code a managed run's authority recorded for the task's CURRENT run, else None.

    Managed interpreters are children of the authority, not the dispatcher, so their result is
    read from the run's ``worker_result`` event (it survives a dispatcher restart and cannot be
    reaped here). It speaks for the run only under the same claim and from a pid of this run:
    the dispatcher's own worker, or the owner-side interpreter ``worker_bound`` recorded under
    that claim — ``session_kanban._record_worker_result`` writes the interpreter's pid, never the
    spawned submitter's ``tasks.worker_pid``."""
    def latest(kind):
        row = conn.execute(
            "SELECT e.payload FROM task_events e JOIN tasks t ON t.current_run_id=e.run_id "
            "WHERE t.id=? AND e.task_id=t.id AND e.kind=? ORDER BY e.id DESC LIMIT 1", (task_id, kind)).fetchone()
        try:
            payload = json.loads(row['payload']) if row else {}
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    result, bound = latest('worker_result'), latest('worker_bound')
    pids = {worker_pid, *([bound.get('pid')] if bound.get('claim_lock') == claim_lock else [])}
    pid, code = result.get('pid'), result.get('exit_code')
    if type(pid) is int and pid > 0 and pid in pids and result.get('claim_lock') == claim_lock and type(code) is int:
        return code
    return None
