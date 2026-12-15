"""Canonical admission fences and unbound-run diagnostics for dispatcher reclaim paths."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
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


def _admission_row(receipt, *, missing=None):
    """``(status, outcome)`` from the owner ledger ``receipt`` names, or None when unreadable.

    None is "the owner said nothing we can read" — never "the owner said the attempt ended".
    """
    if not receipt:
        return None
    try:
        with closing(sqlite3.connect(Path(receipt['db']).as_uri() + '?mode=ro', uri=True)) as owner:
            row = owner.execute('SELECT status,outcome FROM session_admissions WHERE target_session_id=? AND request_id=?',
                                (receipt['session_id'], receipt['request_id'])).fetchone()
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error):
        return None
    return (row[0], row[1]) if row is not None else missing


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
        if (row is None or row[0] in {'queued', 'unknown'}
                or not _has_execution_event(conn, task_id, ('worker_bound',))):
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


def _launcher_gone(conn, task_id):
    """True when the run's spawned submitter is not running. An unreadable row is not proof
    it is alive, so it reads as gone and the caller holds the claim."""
    from hermes_cli.kanban_db_dispatch import _worker_alive
    row = conn.execute('SELECT worker_pid, worker_started_at FROM tasks WHERE id=?', (task_id,)).fetchone()
    return row is None or not _worker_alive(row['worker_pid'], row['worker_started_at'])


def _run_worker_pids(conn, task_row, task_id):
    """Every worker pid recorded for the task's current run, with its spawn fingerprint."""
    recorded = [(task_row['worker_pid'], task_row['worker_started_at'])]
    for kind in ('spawned', 'worker_bound'):
        payload = _latest_run_event(conn, task_id, kind)
        recorded.append((payload.get('pid'), payload.get('started_at')))
    return [(int(pid), fingerprint) for pid, fingerprint in recorded if pid]


def _admission_outcome(conn, task_id, receipt):
    """An explicit precommit refusal is an unstarted outcome, never inferred from absence."""
    admission = _admission_row(receipt, missing=('absent', None))
    if admission != ('absent', None):
        return admission
    refusal = _latest_run_event(conn, task_id, 'admission_refused')
    if (refusal == {'session_id': receipt['session_id'], 'request_id': receipt['request_id'],
                    'reason': 'runtime_draining'} and not _has_execution_event(
                        conn, task_id, ('worker_bound', 'worker_result', 'worker_lost'))):
        return ('refused', 'runtime_draining')
    return None


def owner_attempt_provably_over(conn, task_id) -> bool:
    """Require terminal settlement and no live launcher. Without recorded pids also require
    expiry and no fresh heartbeat. An unresolved admission is escalated, not retried.
    """
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_dispatch import _worker_alive
    if _has_execution_event(conn, task_id, ('worker_bound',)):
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
    admission = _admission_outcome(conn, task_id, receipt)
    settled = admission is not None and admission[0] in ('terminal', 'refused')
    # A dead gateway is not a verdict on an admission. Only settlement can release
    # an unbound claim. A still-queued turn can be picked up by its successor.
    if not settled:
        return False
    if pids:
        return True
    now = int(time.time())
    expires = kb._to_epoch(row['claim_expires'])
    if expires is None or expires >= now:
        return False
    heartbeat = kb._to_epoch(row['last_heartbeat_at'])
    if heartbeat is not None and now - heartbeat <= kb.DEFAULT_CLAIM_HEARTBEAT_MAX_STALE_SECONDS:
        return False
    return True


STARTUP_PROGRESS_GRACE_SECONDS = 300


_STARTUP_MILESTONES = "('spawned','worker_registered','owner_admitted','worker_bound')"


def _run_progress(conn, task_id):
    """``(run_id, heartbeat, latest milestone event id)`` of the current running run with no
    result or stall report yet. Any startup milestone or heartbeat changes the snapshot."""
    run = conn.execute(
        "SELECT r.id, r.last_heartbeat_at, (SELECT MAX(e.id) FROM task_events e WHERE e.task_id=r.task_id "
        f"AND e.run_id=r.id AND e.kind IN {_STARTUP_MILESTONES}) AS milestone "
        "FROM tasks t JOIN task_runs r ON r.id=t.current_run_id "
        "WHERE t.id=? AND r.task_id=t.id AND t.status='running' AND r.status='running'",
        (task_id,)).fetchone()
    if run is None or _has_execution_event(conn, task_id, ('admission_stalled', 'worker_result')):
        return None
    return run['id'], run['last_heartbeat_at'], run['milestone']


def _stall_stage(conn, task_id, now):
    """Why the current run needs its owner, or None. Startup must reach a first heartbeat within
    the grace after its latest startup milestone, whether or not its pids are alive. A run the
    unsettled-execution fence holds is reported once its last sign of life is that old."""
    from hermes_cli import kanban_db as kb
    progress = _run_progress(conn, task_id)
    if progress is None:
        return None
    run_id, heartbeat_at, _ = progress
    started, milestone = conn.execute(
        "SELECT r.started_at, (SELECT MAX(e.created_at) FROM task_events e WHERE e.task_id=r.task_id "
        f"AND e.run_id=r.id AND e.kind IN {_STARTUP_MILESTONES}) "
        "FROM task_runs r WHERE r.id=?", (run_id,)).fetchone()
    signs = [kb._to_epoch(v) for v in (started, milestone, heartbeat_at)]
    signs = [v for v in signs if v is not None]
    if not signs or now - max(signs) < STARTUP_PROGRESS_GRACE_SECONDS:
        return None
    if heartbeat_at is None:
        return 'bound' if _has_execution_event(conn, task_id, ('worker_bound',)) else 'unbound'
    return 'unsettled' if unsettled_execution(conn, task_id) else None


def report_unbound_attempts(conn):
    """Wake the owning topic once per run that stopped progressing before settlement.

    Reporting never releases a claim or authorizes a replay, and live pids do not hide a stall.
    """
    import logging
    from hermes_cli import kanban_db as kb
    now = int(time.time())
    candidates = conn.execute(
        "SELECT t.id FROM tasks t JOIN task_runs r ON r.id=t.current_run_id "
        "WHERE t.status='running' AND r.status='running' AND r.task_id=t.id AND r.started_at<=? "
        "AND NOT EXISTS (SELECT 1 FROM task_events e WHERE e.task_id=t.id AND e.run_id=r.id "
        "AND e.kind IN ('admission_stalled','worker_result'))",
        (now - STARTUP_PROGRESS_GRACE_SECONDS,)).fetchall()
    for (task_id,) in candidates:
        # Owner ledgers are read before the board writer is taken, never under it.
        progress = _run_progress(conn, task_id)
        stage = _stall_stage(conn, task_id, now)
        if stage is None:
            continue
        row = _admission_row(_owner_receipt(conn, task_id))
        status = row[0] if row else 'unverified'
        with kb.write_txn(conn):
            # A heartbeat, startup milestone, result or report that landed since the first look wins:
            # the run's own grace restarts from it.
            if _run_progress(conn, task_id) != progress:
                continue
            kb._append_event(conn, task_id, 'admission_stalled', {'admission': status, 'stage': stage},
                             run_id=progress[0])
        logging.getLogger(__name__).error('Kanban %s run %s stopped progressing (%s), admission %s',
                                          task_id, progress[0], stage, status)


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
    admission = _admission_outcome(conn, task_id, receipt)
    if admission is not None and admission[0] == 'refused':
        return 'owner refused admission before commit: runtime_draining'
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


def _unstarted_loss(conn, task_id, lost):
    if lost:
        return lost.get('reason') == 'managed_worker_failed' and not _has_execution_event(
            conn, task_id, ('worker_bound', 'worker_result'))
    return (_has_execution_event(conn, task_id, ('admission_refused',)) and
            _admission_outcome(conn, task_id, _owner_receipt(conn, task_id)) == ('refused', 'runtime_draining'))


def _unstarted_loss_metadata(conn, task_id, lost) -> dict:
    """A reclaim's verdict for a worker that lost its owner link before binding to the card.

    The same bounded, uncharged booking ``apply_attempt_note`` gives that loss when the worker's
    death is seen first, so the verdict does not depend on which reclaim path wins. Past the
    streak cap the run is still marked (so the streak holds) but charged.
    """
    if not _unstarted_loss(conn, task_id, lost):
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
    unstarted = _unstarted_loss(conn, task_id, lost)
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
    elif lost or unstarted:
        from hermes_cli import kanban_db_dispatch
        if lost:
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
        if unstarted:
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
    if unsettled_execution(conn, task_id):
        return True
    if not owner_reclaim_paused(conn, task_id):
        return False
    if crash_sweep and bound_interpreter_gone(conn, task_id):
        return False
    return not owner_attempt_provably_over(conn, task_id)


def _execution_settled(conn, task_id, receipt) -> bool:
    """Whether an authority settled the exact attempt: its own result under this claim, a
    terminal admission, or the owner's loss record for this claim after it settled ``unknown``.
    Heartbeats and dead processes are evidence of activity, never of settlement."""
    task = conn.execute('SELECT worker_pid, claim_lock FROM tasks WHERE id=?', (task_id,)).fetchone()
    if task is None:
        return False
    if managed_run_exit_code(conn, task_id, task['worker_pid'], task['claim_lock']) is not None:
        return True
    admission = _admission_row(receipt)
    if admission is None:
        return False
    if admission[0] == 'terminal':
        return True
    # ``_settle_lost`` writes the loss note first, then settles ``unknown``: the pair is the owner's
    # verdict on a crash. ``started`` with a note is that interval, still in flight.
    lost = _latest_run_event(conn, task_id, 'worker_lost')
    return (admission[0] == 'unknown' and isinstance(lost.get('claim_lock'), str)
            and lost['claim_lock'] == task['claim_lock'])


def unsettled_execution(conn, task_id) -> bool:
    """One decision for every sweep: a bound owner attempt that lost its launcher or interpreter
    may have executed, so it is never reissued until it is settled (``_execution_settled``)."""
    receipt = _owner_receipt(conn, task_id)
    if receipt is None or not _has_execution_event(conn, task_id, ('worker_bound',)):
        return False
    if not (bound_interpreter_gone(conn, task_id) or _launcher_gone(conn, task_id)):
        return False  # both live: each path's own liveness rule applies (timeout may signal)
    return not _execution_settled(conn, task_id, receipt)


def owner_reclaim_blocked_after_kill(conn, task_id, *, signalled: bool) -> bool:
    """The under-lock re-check for a reclaim path, after its termination step.

    ``signalled`` means this host delivered a signal to the verified original worker, not that it
    tried: a kill that found the pid gone or recycled proves nothing about why the interpreter died.
    When this host just signalled the run's worker (``signalled``), killing it takes its bound
    interpreter down too (``_watch_submitter``) and the owner settles the admission ``unknown``:
    a pause this path caused itself, which would leave a timed-out run for the crash sweep to
    misbook ``crashed``. Only an interpreter still LIVE (one that bound after the first look)
    keeps the claim. Without a local signal (a foreign-host claim) the bound interpreter's pid
    means nothing here, so a "dead" reading is no proof and the plain gate applies.
    """
    blocked = owner_reclaim_blocked(conn, task_id)
    if blocked and signalled and bound_interpreter_gone(conn, task_id):
        blocked = False  # this path's own kill ended the bound interpreter: book it here
    # A failed save is the crash sweep's to park, and a live bound interpreter may still be
    # writing its result: neither is released here, whichever path killed what.
    return blocked or terminal_storage_failure(conn, task_id) or bound_result_pending(conn, task_id)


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
