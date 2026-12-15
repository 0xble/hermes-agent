"""A dead attempt behind an unresolved owner receipt must not hold its claim forever.

Regression for #140858. Card t_5ea03658 sat ``running`` for 16 hours: claimed 07:48, worker
killed by a restart at 08:59, claim expired 08:03, no heartbeat, and no ``worker_bound``
event. ``owner_reclaim_paused`` was true — a killed owner leaves a ``terminal/interrupted``
admission, or a pid that is gone — and every reclaim path read that as "leave it alone", so
``release_stale_claims``, ``detect_crashed_workers`` and ``reconcile_orphaned_running`` all
declined. ``bound_interpreter_gone``, the one override, needs the ``worker_bound`` event that
run never wrote. The card held its profile's ``max_in_progress_per_profile`` slot while every
card queued behind it was deferred, and no diagnostics rule could see a ``running`` card at
all, so the alarms named the victims and never the cause.

The pause is about effects that may still be in flight. These tests pin both sides of that
line: a live worker, a fresh heartbeat, a live claim, a foreign host's lock or an identity
that cannot be read all keep the card; a provably dead attempt is reclaimed by the platform's
own path.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_diagnostics as kd
from hermes_cli import kanban_owner_recovery
from hermes_cli.process_identity import worker_birth
from hermes_cli.kanban_owner_recovery import (
    bound_interpreter_gone,
    owner_attempt_provably_over,
    owner_reclaim_blocked,
    owner_reclaim_paused,
)

NOW = int(time.time())
HOST = kb._claimer_id().split(":", 1)[0]
FINGERPRINT = "6a232414-2dbf-40ab-a534-d9b71db05658:116|4162240"


def _absent_pid(base: int = 3_500_000) -> int:
    """A pid that provably does not exist on this host, so a fixture can never hit a process."""
    pid = base
    while psutil.pid_exists(pid):
        pid += 1
    return pid


class _Board:
    """A scratch board plus the scratch admission ledger an owner receipt points at."""

    def __init__(self, root: Path):
        self.path = root / "kanban.db"
        kbc.init_db(self.path)
        self.conn = kbc.connect(self.path)
        self.ledger = root / "state.db"
        with sqlite3.connect(self.ledger) as store:
            store.execute(
                "CREATE TABLE session_admissions "
                "(target_session_id TEXT, request_id TEXT, status TEXT, outcome TEXT)"
            )

    def close(self) -> None:
        self.conn.close()

    # --- seeding --------------------------------------------------------------------------
    def dead_attempt(
        self, tid: str = "t_ghost", *, worker_pid=None, worker_fingerprint=FINGERPRINT,
        worker_bound: bool = False, record_worker_pid: bool = True, owner_pid=None,
        owner_birth=None, admission=("terminal", "interrupted"), dead_hours: int = 15,
        expires_age_seconds=None, lock_host=None, heartbeat_age=None,
    ) -> int:
        """A ``running`` card whose worker died the way t_5ea03658's did."""
        worker_pid = _absent_pid() if worker_pid is None else worker_pid
        owner_pid = _absent_pid(base=3_600_000) if owner_pid is None else owner_pid
        lock = f"{lock_host or HOST}:{owner_pid}"
        expires = NOW - (expires_age_seconds if expires_age_seconds is not None
                         else dead_hours * 3600)
        started = NOW - dead_hours * 3600
        run_id = self.conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, claim_lock, claim_expires, "
            "worker_pid, started_at) VALUES (?, 'default', 'running', ?, ?, ?, ?)",
            (tid, lock, expires, worker_pid if record_worker_pid else None, started),
        ).lastrowid
        assert run_id is not None
        run = int(run_id)
        self.conn.execute(
            "INSERT INTO tasks (id, title, assignee, status, created_at, claim_lock, claim_expires, "
            "worker_pid, worker_started_at, last_heartbeat_at, current_run_id, started_at, priority) "
            "VALUES (?, ?, 'default', 'running', ?, ?, ?, ?, ?, ?, ?, ?, 5)",
            (tid, tid, NOW - 86400, lock, expires,
             worker_pid if record_worker_pid else None,
             worker_fingerprint if record_worker_pid else None,
             (NOW - heartbeat_age) if heartbeat_age is not None else None, run, started),
        )
        self.event(tid, run, "claimed", {"source_status": "ready"}, started)
        if record_worker_pid:
            spawned = {"pid": worker_pid, "started_at": worker_fingerprint}
        else:
            spawned = {}
        self.event(tid, run, "spawned", spawned, started)
        payload = {"db": str(self.ledger), "session_id": "sess-1", "pid": owner_pid,
                   "request_id": f'kanban:["default","{tid}",1]'}
        if owner_birth is not None:
            payload["birth"] = owner_birth
        self.event(tid, run, "owner_admitted", payload, started + 30)
        if worker_bound:
            self.event(tid, run, "worker_bound",
                       {"pid": worker_pid, "claim_lock": lock, "started_at": worker_fingerprint},
                       started + 60)
        if admission:
            with sqlite3.connect(self.ledger) as store:
                store.execute("INSERT INTO session_admissions VALUES ('sess-1', ?, ?, ?)",
                              (payload["request_id"], admission[0], admission[1]))
        self.conn.commit()
        return run

    def event(self, tid: str, run: int, kind: str, payload: dict, ts: int) -> None:
        self.conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)", (tid, run, kind, json.dumps(payload), ts))

    def ready(self, tid: str) -> None:
        self.conn.execute(
            "INSERT INTO tasks (id, title, assignee, status, created_at, priority) "
            "VALUES (?, ?, 'default', 'ready', ?, 5)", (tid, tid, NOW - 86400))
        self.conn.commit()

    # --- reading --------------------------------------------------------------------------
    def state(self, tid: str) -> dict:
        return dict(self.conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone())

    def events(self, tid: str) -> list:
        return self.conn.execute(
            "SELECT kind, payload, created_at FROM task_events WHERE task_id = ? ORDER BY id",
            (tid,)).fetchall()

    def diagnostics(self, tid: str, *, config: dict | None = None) -> list:
        return kd.compute_task_diagnostics(
            self.state(tid), self.events(tid), [], now=NOW, config=config or {})


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    scratch = _Board(tmp_path)
    yield scratch
    scratch.close()


@pytest.mark.parametrize('status', ['queued', 'started', 'unknown', None])
def test_unbound_attempt_is_reported_once_and_never_replayed(board, status):
    from gateway import kanban_watchers_notifier as notifier
    run = board.dead_attempt(admission=(status, None) if status else None, heartbeat_age=100000)
    board.conn.execute('UPDATE task_runs SET last_heartbeat_at=? WHERE id=?', (NOW - 600, run))
    board.conn.commit()
    for _ in range(2):
        kbd.dispatch_once(board.conn, max_spawn=0)
    assert board.state('t_ghost')['current_run_id'] == run
    events = [e for e in board.events('t_ghost') if e['kind'] == 'admission_stalled']
    assert len(events) == 1
    assert json.loads(events[0]['payload'])['admission'] == (status or 'unverified')
    assert 'admission_stalled' in notifier.TERMINAL_KINDS and 'admission_stalled' in notifier._WAKE_KINDS


@pytest.mark.parametrize('bad', [{'claim_lock': 'wrong'}, {'pid': 0}, {'exit_code': True}])
def test_invalid_result_cannot_hide_a_stall(board, bad):
    run = board.dead_attempt(worker_bound=True, admission=('unknown', None))
    task = board.state('t_ghost')
    result = dict(pid=task['worker_pid'], claim_lock=task['claim_lock'], exit_code=1)
    board.event('t_ghost', run, 'worker_result', result | bad, NOW)
    board.conn.commit()
    kbd.dispatch_once(board.conn, max_spawn=0)
    assert board.state('t_ghost')['current_run_id'] == run
    assert [e['kind'] for e in board.events('t_ghost')].count('admission_stalled') == 1


def test_live_unbound_launcher_is_not_progress_and_old_heartbeat_cannot_kill_it(board):
    pid = os.getpid()
    run = board.dead_attempt(worker_pid=pid, worker_fingerprint=kbd._process_fingerprint(pid),
                             owner_pid=pid, owner_birth=worker_birth(psutil.Process()),
                             admission=('started', None), heartbeat_age=100000)
    assert kb.release_stale_claims(board.conn, signal_fn=lambda *_: pytest.fail('signalled')) == 0
    from hermes_cli.kanban_owner_recovery import report_unbound_attempts
    report_unbound_attempts(board.conn)
    assert [e['kind'] for e in board.events('t_ghost')].count('admission_stalled') == 1
    board.event('t_ghost', run, 'worker_bound', {'pid': pid}, NOW)
    board.conn.commit()
    assert not owner_reclaim_paused(board.conn, 't_ghost')


def test_manual_claim_is_not_an_owner_startup(board):
    board.ready('manual')
    claim = kb.claim_task(board.conn, 'manual')
    assert claim is not None
    board.conn.execute('UPDATE task_runs SET started_at=? WHERE id=?', (NOW - 600, claim.current_run_id))
    board.conn.commit()
    kanban_owner_recovery.report_unbound_attempts(board.conn)
    assert not any(e['kind'] == 'admission_stalled' for e in board.events('manual'))


@pytest.mark.parametrize('failure', ['publication', 'after_bind', 'superseded'])
def test_spawn_error_cannot_release_an_executing_or_replaced_claim(board, monkeypatch, tmp_path, failure):
    board.ready('race')
    monkeypatch.setattr(kbd._kbw, 'resolve_workspace', lambda *a, **kw: tmp_path)
    launches = []

    def spawn(task, workspace):
        run = task.current_run_id
        launches.append(run)
        if failure == 'superseded':
            board.conn.execute("UPDATE tasks SET claim_lock='replacement' WHERE id='race'")
            board.conn.commit()
            raise OSError('stale launch')
        assert kbd.adopt_worker_pid(board.conn, task.id, run, os.getpid())
        board.event(task.id, run, 'owner_admitted', {'db': str(board.ledger), 'session_id': 's', 'request_id': 'r'}, NOW)
        with sqlite3.connect(board.ledger) as store:
            store.execute("INSERT INTO session_admissions VALUES ('s', 'r', 'started', NULL)")
        board.event(task.id, run, 'worker_bound', {'pid': os.getpid(), 'claim_lock': task.claim_lock}, NOW)
        board.conn.commit()
        if failure == 'after_bind':
            raise OSError('late spawn error')
        return os.getpid()

    def fail_publish(*args, **kwargs):
        raise OSError('PID publication failed')

    monkeypatch.setattr(kbd, '_set_worker_pid', fail_publish)
    result = kbd.dispatch_once(board.conn, max_spawn=1, spawn_fn=spawn, failure_limit=1)
    current = board.state('race')
    assert launches == [current['current_run_id']]
    assert current['status'] == 'running' and current['consecutive_failures'] == 0
    if failure == 'publication':
        assert len(result.spawned) == 1 and result.spawn_failures == 0


@pytest.mark.parametrize('kind', ['spawned', 'worker_registered'])
def test_live_launcher_before_marker_is_reported_once(board, kind):
    pid = os.getpid()
    run = board.dead_attempt(worker_pid=pid, worker_fingerprint=kbd._process_fingerprint(pid), admission=None)
    board.conn.execute("DELETE FROM task_events WHERE kind='owner_admitted'")
    board.conn.execute("UPDATE task_events SET kind=? WHERE kind='spawned'", (kind,))
    board.conn.commit()
    for _ in range(2):
        kbd.dispatch_once(board.conn, max_spawn=0)
    assert board.state('t_ghost')['current_run_id'] == run
    assert [e['kind'] for e in board.events('t_ghost')].count('admission_stalled') == 1


@pytest.mark.parametrize('early_tick', [True, False])
def test_late_binding_without_settlement_never_replays(board, early_tick):
    run = board.dead_attempt(admission=('unknown', None))
    if early_tick:
        kbd.dispatch_once(board.conn, max_spawn=0)
    board.event('t_ghost', run, 'worker_bound', {'pid': _absent_pid(), 'started_at': FINGERPRINT}, NOW - 400)
    board.conn.commit()
    kbd.dispatch_once(board.conn, max_spawn=0)
    assert board.state('t_ghost')['current_run_id'] == run
    assert [e['kind'] for e in board.events('t_ghost')].count('admission_stalled') == 1


@pytest.mark.parametrize('run_heartbeat', [False, True], ids=['startup', 'mid-run'])
def test_late_binding_under_a_live_owner_holds_until_settled(board, run_heartbeat):
    """Launcher and interpreter dead, owner still live, admission not yet settled: no sweep may
    replay it, heartbeat or not. A loss note cannot resolve unknown effects."""
    run = board.dead_attempt(worker_bound=True, owner_pid=os.getpid(),
                             owner_birth=worker_birth(psutil.Process()), admission=('started', None))
    if run_heartbeat:
        board.conn.execute('UPDATE task_runs SET last_heartbeat_at=? WHERE id=?', (NOW - 600, run))
        board.conn.commit()
    assert kbd.detect_crashed_workers(board.conn) == []
    assert kb.release_stale_claims(board.conn) == 0
    kbd.dispatch_once(board.conn, max_spawn=0)
    with sqlite3.connect(board.ledger) as store:  # unknown alone is not the owner's verdict
        store.execute("UPDATE session_admissions SET status='unknown'")
    kbd.dispatch_once(board.conn, max_spawn=0)
    assert kb.release_stale_claims(board.conn) == 0
    assert (board.state('t_ghost')['status'], board.state('t_ghost')['current_run_id']) == ('running', run)
    stalled = [json.loads(e['payload']) for e in board.events('t_ghost') if e['kind'] == 'admission_stalled']
    assert [p['stage'] for p in stalled] == ['unsettled' if run_heartbeat else 'bound']
    board.event('t_ghost', run, 'worker_lost', {'reason': 'EOFError', 'claim_lock': board.state('t_ghost')['claim_lock'],
                                                'run_id': run, 'bound': True}, NOW)
    board.conn.commit()
    assert kbd.detect_crashed_workers(board.conn) == []
    assert kb.release_stale_claims(board.conn) == 0
    assert board.state('t_ghost')['current_run_id'] == run
    with sqlite3.connect(board.ledger) as store:
        store.execute("UPDATE session_admissions SET status='terminal', outcome='interrupted'")
    assert kbd.detect_crashed_workers(board.conn) == ['t_ghost']
    assert board.conn.execute('SELECT outcome FROM task_runs WHERE id=?', (run,)).fetchone()[0] == 'crashed'


@pytest.mark.parametrize('order', ['note-then-started', 'foreign-claim-note'])
def test_a_loss_note_without_the_owner_settling_never_releases(board, order):
    """The note alone is ``_settle_lost`` in flight; a note for another claim says nothing."""
    run = board.dead_attempt(worker_bound=True, heartbeat_age=600, admission=('started' if order ==
                             'note-then-started' else 'unknown', None))
    lock = board.state('t_ghost')['claim_lock'] if order == 'note-then-started' else 'other:1'
    board.event('t_ghost', run, 'worker_lost', {'reason': 'x', 'claim_lock': lock, 'run_id': run}, NOW)
    board.conn.commit()
    assert kbd.detect_crashed_workers(board.conn) == []
    assert kb.release_stale_claims(board.conn) == 0
    assert board.state('t_ghost')['current_run_id'] == run


def test_a_heartbeated_run_with_an_exact_result_is_a_settled_crash(board):
    run = board.dead_attempt(worker_bound=True, heartbeat_age=600, admission=('started', None))
    bound = json.loads(board.conn.execute("SELECT payload FROM task_events WHERE kind='worker_bound'").fetchone()[0])
    board.event('t_ghost', run, 'worker_result', {'pid': bound['pid'], 'claim_lock': bound['claim_lock'],
                                                  'exit_code': 1, 'last_output': ''}, NOW)
    board.conn.commit()
    assert kbd.detect_crashed_workers(board.conn) == ['t_ghost']


@pytest.mark.parametrize('bound_age, heartbeat, reported', [
    (60, False, False),     # healthy start: bound just now, first heartbeat still on its way
    (200, False, False),    # bound just before the sweep: its own grace has not run out
    (301, False, True),     # bound, both pids alive, no heartbeat: wedged startup
    (400, True, False),     # heartbeat landed: progress, never reported
], ids=['healthy', 'just-bound', 'wedged', 'heartbeat'])
def test_a_live_bound_startup_is_reported_once_after_its_own_grace(board, bound_age, heartbeat, reported):
    pid = os.getpid()
    run = board.dead_attempt(worker_pid=pid, worker_fingerprint=kbd._process_fingerprint(pid),
                             owner_pid=pid, owner_birth=worker_birth(psutil.Process()), admission=('started', None),
                             expires_age_seconds=-3600)
    board.event('t_ghost', run, 'worker_bound',
                {'pid': pid, 'claim_lock': board.state('t_ghost')['claim_lock'],
                 'started_at': kbd._process_fingerprint(pid)}, NOW - bound_age)
    if heartbeat:
        board.conn.execute('UPDATE task_runs SET last_heartbeat_at=? WHERE id=?', (NOW - 10, run))
    board.conn.commit()
    from hermes_cli.kanban_owner_recovery import report_unbound_attempts
    for _ in range(2):
        report_unbound_attempts(board.conn)
    assert [e['kind'] for e in board.events('t_ghost')].count('admission_stalled') == int(reported)
    assert (board.state('t_ghost')['status'], board.state('t_ghost')['current_run_id']) == ('running', run)


def test_a_heartbeat_racing_the_report_wins(board, monkeypatch):
    from hermes_cli import kanban_owner_recovery as recovery
    run = board.dead_attempt(worker_bound=True, admission=('started', None))
    real = recovery._admission_row

    def heartbeat_during_ledger_read(*args, **kwargs):
        board.conn.execute('UPDATE task_runs SET last_heartbeat_at=? WHERE id=?', (NOW, run))
        board.conn.commit()
        return real(*args, **kwargs)

    monkeypatch.setattr(recovery, '_admission_row', heartbeat_during_ledger_read)
    recovery.report_unbound_attempts(board.conn)
    assert 'admission_stalled' not in [e['kind'] for e in board.events('t_ghost')]


def test_a_dead_launcher_with_a_live_bound_interpreter_holds_until_settled(board):
    """Launcher first: the bound interpreter may still execute, then dies before any heartbeat.
    The same run stays current through the started-to-unknown transition."""
    run = board.dead_attempt(owner_pid=os.getpid(), owner_birth=worker_birth(psutil.Process()),
                             admission=('started', None))
    board.event('t_ghost', run, 'worker_bound',
                {'pid': os.getpid(), 'started_at': kbd._process_fingerprint(os.getpid())}, NOW - 400)
    board.conn.commit()
    assert owner_reclaim_blocked(board.conn, 't_ghost') is True
    assert kb.release_stale_claims(board.conn) == 0
    kbd.dispatch_once(board.conn, max_spawn=0)
    assert board.state('t_ghost')['current_run_id'] == run
    board.conn.execute("UPDATE task_events SET payload=? WHERE task_id='t_ghost' AND kind='worker_bound'",
                       (json.dumps({'pid': _absent_pid(), 'started_at': FINGERPRINT}),))
    board.conn.commit()
    kbd.dispatch_once(board.conn, max_spawn=0)
    with sqlite3.connect(board.ledger) as store:
        store.execute("UPDATE session_admissions SET status='unknown'")
    kbd.dispatch_once(board.conn, max_spawn=0)
    assert kb.release_stale_claims(board.conn) == 0
    assert (board.state('t_ghost')['status'], board.state('t_ghost')['current_run_id']) == ('running', run)
    assert [e['kind'] for e in board.events('t_ghost')].count('admission_stalled') == 1


@pytest.mark.parametrize('bound_age', [0, 8, 400], ids=['at-bind', '8s-after-bind', 'wedged'])
def test_expired_claim_between_first_bind_and_first_heartbeat_keeps_the_live_worker(board, bound_age):
    """The previous run's task heartbeat must not judge a freshly bound live worker of the next claim."""
    board.ready('t_ghost')
    board.conn.execute('UPDATE tasks SET last_heartbeat_at=? WHERE id=?', (NOW - 100000, 't_ghost'))
    board.conn.commit()
    task = kb.claim_task(board.conn, 't_ghost')
    assert task is not None
    run, lock, pid = task.current_run_id, task.claim_lock, os.getpid()
    fingerprint = kbd._process_fingerprint(pid)
    board.conn.execute('UPDATE tasks SET worker_pid=?, worker_started_at=?, claim_expires=? WHERE id=?',
                       (pid, fingerprint, NOW - 60, 't_ghost'))
    board.conn.execute('UPDATE task_runs SET claim_expires=?, worker_pid=?, started_at=? WHERE id=?',
                       (NOW - 60, pid, NOW - bound_age - 3, run))
    board.event('t_ghost', run, 'spawned', {'pid': pid, 'started_at': fingerprint}, NOW - bound_age - 2)
    board.event('t_ghost', run, 'owner_admitted', {'db': str(board.ledger), 'session_id': 'sess-1', 'pid': pid,
                'birth': worker_birth(psutil.Process()), 'request_id': 'r'}, NOW - bound_age - 1)
    with sqlite3.connect(board.ledger) as store:
        store.execute("INSERT INTO session_admissions VALUES ('sess-1', 'r', 'started', NULL)")
    board.event('t_ghost', run, 'worker_bound', {'pid': pid, 'claim_lock': lock, 'started_at': fingerprint},
                NOW - bound_age)
    board.conn.commit()
    assert kb.release_stale_claims(board.conn, signal_fn=lambda *_: pytest.fail('signalled')) == 0
    kbd.dispatch_once(board.conn, max_spawn=0)
    row = board.state('t_ghost')
    assert (row['status'], row['current_run_id'], row['claim_lock']) == ('running', run, lock)
    kinds = [e['kind'] for e in board.events('t_ghost')]
    assert 'reclaimed' not in kinds and 'reclaim_deferred' not in kinds and kinds.count('claimed') == 1
    assert kinds.count('admission_stalled') == int(bound_age > kanban_owner_recovery.STARTUP_PROGRESS_GRACE_SECONDS)


def test_new_claim_resets_only_the_previous_attempt_heartbeat(board):
    board.ready('t_fresh')
    board.conn.execute('UPDATE tasks SET last_heartbeat_at=1')
    board.conn.commit()
    task = kb.claim_task(board.conn, 't_fresh')
    assert task is not None and task.last_heartbeat_at is None


# --- the incident shape is named by diagnostics and reclaimed by the platform's own paths --

def test_dead_attempt_behind_an_unresolved_receipt_is_named_and_reclaimed(board):
    """Every reclaim path declined this card and no diagnostic could see it; both must now act."""
    board.dead_attempt("t_ghost")
    board.dead_attempt("t_ghost2")
    board.dead_attempt("t_live", worker_pid=os.getpid(), worker_fingerprint=kbd._process_fingerprint(os.getpid()))
    assert owner_reclaim_paused(board.conn, "t_ghost") is True      # the pause still applies
    assert bound_interpreter_gone(board.conn, "t_ghost") is False   # nothing bound to read
    assert owner_reclaim_blocked(board.conn, "t_ghost") is False

    hits = [d for d in board.diagnostics("t_ghost") if d.kind == "stale_running"]
    assert [d.severity for d in hits] == ["critical"]                  # 15x the 1h grace
    assert [a.kind for a in hits[0].actions] == ["reclaim", "cli_hint"]
    assert not [d for d in board.diagnostics("t_live") if d.kind == "stale_running"]

    assert kb.release_stale_claims(board.conn) == 2
    row = board.state("t_ghost")
    assert (row["status"], row["claim_lock"], row["worker_pid"], row["current_run_id"]) == ("ready", None, None, None)
    run = board.conn.execute("SELECT status, outcome FROM task_runs WHERE task_id = 't_ghost'").fetchone()
    assert tuple(run) == ("reclaimed", "reclaimed")
    assert board.state("t_live")["status"] == "running"


@pytest.mark.parametrize("shape", [
    dict(worker_pid=os.getpid(), worker_fingerprint=kbd._process_fingerprint(os.getpid())),  # live worker
    dict(worker_bound=True, worker_pid=os.getpid(),
         worker_fingerprint=kbd._process_fingerprint(os.getpid())),                          # live bound interpreter
    # A settled admission is proof on its own (see the next test), so these model an attempt
    # that may still be executing: its admission is still ``started``.
    dict(heartbeat_age=300, admission=("started", None)),                                    # fresh heartbeat
    dict(expires_age_seconds=-3600, admission=("started", None)),                            # live claim
    dict(lock_host="some-other-host"),                                                       # foreign host
    dict(owner_pid=os.getpid(), owner_birth=None, admission=("started", None)),               # live owner in flight
    dict(record_worker_pid=False, admission=("started", None)),                              # no pid recorded
    dict(record_worker_pid=False, expires_age_seconds=-3600),                                # no pid yet, settled
], ids=["live-worker", "live-bound", "fresh-heartbeat", "live-claim", "foreign-host", "live-owner", "no-pid",
        "no-pid-live-claim"])
def test_the_pause_still_holds_every_attempt_that_may_be_alive(board, shape):
    """Missing evidence is never proof: reclaiming beside a possibly-live attempt repeats its effects."""
    board.dead_attempt("t_ghost", **shape)
    assert owner_attempt_provably_over(board.conn, "t_ghost") is False
    assert kb.release_stale_claims(board.conn) == 0
    assert kbd.detect_crashed_workers(board.conn) == []
    assert board.state("t_ghost")["status"] == "running"


def test_a_settled_admission_is_proof_even_while_the_owner_gateway_is_alive(board):
    """The owner is the long-lived gateway (alive by design): its settled admission, not its
    death, proves a lost managed worker's attempt over. A bound run stays the crash sweep's."""
    board.dead_attempt("t_ghost2")  # admission=("terminal", "interrupted"), dead owner pid
    board.dead_attempt("t_gateway", owner_pid=os.getpid(), owner_birth=None,
                       admission=("terminal", "interrupted"))
    board.dead_attempt("t_bound", worker_bound=True, owner_pid=os.getpid(), owner_birth=None,
                       admission=("terminal", "interrupted"))
    assert owner_reclaim_paused(board.conn, "t_gateway") is True   # effects still uncertain
    assert owner_attempt_provably_over(board.conn, "t_gateway") is True
    assert owner_attempt_provably_over(board.conn, "t_bound") is False
    assert kb.release_stale_claims(board.conn) == 2
    row = board.state("t_gateway")
    assert (row["status"], row["claim_lock"], row["worker_pid"]) == ("ready", None, None)
    run = board.conn.execute(
        "SELECT outcome, error FROM task_runs WHERE task_id = 't_gateway'").fetchone()
    assert run["outcome"] == "reclaimed"
    assert "owner admission settled interrupted" in run["error"]
    # Booked against the breaker like any other non-completing attempt (A3).
    assert board.state("t_gateway")["consecutive_failures"] == 1
    assert board.state("t_bound")["status"] == "running"


# --- the gate is decided under the same write lock as the release ---------------------------

_RECLAIM_PATHS = {
    "ttl": lambda conn: kb.release_stale_claims(conn),
    "stale": lambda conn: kbd.detect_stale_running(conn, stale_timeout_seconds=1, signal_fn=lambda *_: None),
    "runtime": lambda conn: kbd.enforce_max_runtime(conn, signal_fn=lambda *_: None),
}


@pytest.mark.parametrize("path", sorted(_RECLAIM_PATHS))
def test_an_interpreter_bound_after_the_gate_keeps_its_claim(board, monkeypatch, path):
    """Binding changes neither claim_lock nor worker_pid, so only a re-check inside the
    reclaim transaction can see an owner that recovered after the first look."""
    run = board.dead_attempt("t_ghost")
    board.conn.execute("UPDATE tasks SET max_runtime_seconds = 1 WHERE id = 't_ghost'")
    board.conn.commit()
    real_gate, calls = owner_reclaim_blocked, []

    def gate_then_bind(conn, task_id, **kwargs):
        verdict = real_gate(conn, task_id, **kwargs)
        if not calls:  # the recovered owner binds a live interpreter right after the first look
            board.event(task_id, run, "worker_bound",
                        {"pid": os.getpid(), "started_at": kbd._process_fingerprint(os.getpid())}, NOW)
            board.conn.commit()
        calls.append(verdict)
        return verdict

    monkeypatch.setattr(kanban_owner_recovery, "owner_reclaim_blocked", gate_then_bind)
    assert not _RECLAIM_PATHS[path](board.conn)
    assert calls[0] is False and calls[-1] is True
    row = board.state("t_ghost")
    assert (row["status"], row["current_run_id"]) == ("running", run)



@pytest.mark.parametrize("path", ["ttl", "stale"])
def test_a_foreign_host_interpreter_bound_after_the_gate_keeps_its_claim(board, monkeypatch, path):
    """No local signal was sent for a foreign-host claim, so its bound interpreter's pid says
    nothing here: an absent local pid is no proof that the remote attempt ended."""
    run = board.dead_attempt("t_remote", lock_host="some-other-host", admission=("terminal", "completed"))
    real_gate, calls = owner_reclaim_blocked, []

    def gate_then_remote_bind(conn, task_id, **kwargs):
        verdict = real_gate(conn, task_id, **kwargs)
        if not calls:  # the remote owner admits and binds an interpreter right after the first look
            board.event(task_id, run, "worker_bound", {"pid": _absent_pid(base=3_700_000)}, NOW)
            board.conn.commit()
            with sqlite3.connect(board.ledger) as store:
                store.execute("UPDATE session_admissions SET status = 'unknown', outcome = NULL")
        calls.append(verdict)
        return verdict

    monkeypatch.setattr(kanban_owner_recovery, "owner_reclaim_blocked", gate_then_remote_bind)
    assert not _RECLAIM_PATHS[path](board.conn)
    row = board.state("t_remote")
    assert (row["status"], row["current_run_id"]) == ("running", run)

@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize('path', sorted(_RECLAIM_PATHS))
def test_signal_to_live_launcher_cannot_resolve_interpreter_loss(board, path):
    """The interpreter crashes first. Even a successful launcher kill cannot settle effects."""
    worker, interpreter = (subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
                           for _ in range(2))
    try:
        run = board.dead_attempt(
            "t_slow", worker_pid=worker.pid, worker_fingerprint=kbd._process_fingerprint(worker.pid), heartbeat_age=7200,
            owner_pid=os.getpid(), owner_birth=worker_birth(psutil.Process()), admission=("started", None))
        board.event("t_slow", run, "worker_bound", {"pid": interpreter.pid,
                    "started_at": kbd._process_fingerprint(interpreter.pid)}, NOW)
        board.conn.execute("UPDATE tasks SET max_runtime_seconds = 1 WHERE id = 't_slow'")
        board.conn.commit()

        def crash_then_signal(pid, sig):
            interpreter.kill()
            interpreter.wait()
            os.kill(pid, sig)
            worker.wait()
            with sqlite3.connect(board.ledger) as store:
                store.execute("UPDATE session_admissions SET status = 'unknown'")

        paths = {'ttl': lambda: kb.release_stale_claims(board.conn, signal_fn=crash_then_signal),
                 'stale': lambda: kbd.detect_stale_running(board.conn, stale_timeout_seconds=1, signal_fn=crash_then_signal),
                 'runtime': lambda: kbd.enforce_max_runtime(board.conn, signal_fn=crash_then_signal)}
        assert not paths[path]()
        assert worker.returncode is not None and interpreter.returncode is not None
        assert kbd.detect_crashed_workers(board.conn) == []
        assert board.state('t_slow')['current_run_id'] == run
    finally:
        for child in (worker, interpreter):
            child.kill()
            child.wait()


@pytest.mark.platforms("linux", "macos")
def test_an_exited_unreaped_owner_no_longer_holds_the_slot(board):
    """A zombie keeps its birth until reaped, but it has exited: it cannot be executing anything."""
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        birth = worker_birth(psutil.Process(child.pid))
        child.stdin.close()
        deadline = time.time() + 10
        while psutil.Process(child.pid).status() != psutil.STATUS_ZOMBIE:
            assert time.time() < deadline, "child never exited"
            time.sleep(0.02)
        board.dead_attempt("t_ghost", owner_pid=child.pid, owner_birth=birth)
        assert kb.release_stale_claims(board.conn) == 1
        assert board.state("t_ghost")["status"] == "ready"
    finally:
        child.wait()


def test_an_earlier_runs_live_pid_does_not_hide_the_current_dead_run(board):
    """Only the current attempt's pids speak for it in the stale_running diagnostic."""
    run = board.dead_attempt("t_ghost")
    board.event("t_ghost", run - 1, "spawned", {"pid": os.getpid()}, NOW - 100_000)
    board.conn.commit()
    assert [d.kind for d in board.diagnostics("t_ghost") if d.kind == "stale_running"] == ["stale_running"]

@pytest.mark.parametrize('kind', ['worker_registered', 'owner_admitted', 'worker_bound'])
def test_a_startup_milestone_racing_the_report_restarts_its_grace(board, monkeypatch, kind):
    """A milestone committed while the report reads the owner ledger is progress: no report now,
    and the run keeps its one report for a wedge after its own grace."""
    from hermes_cli import kanban_owner_recovery as recovery
    run = board.dead_attempt(admission=('started', None))
    real = recovery._admission_row

    def milestone_during_ledger_read(*args, **kwargs):
        board.event('t_ghost', run, kind, {}, NOW)
        board.conn.commit()
        return real(*args, **kwargs)

    monkeypatch.setattr(recovery, '_admission_row', milestone_during_ledger_read)
    recovery.report_unbound_attempts(board.conn)
    assert 'admission_stalled' not in [e['kind'] for e in board.events('t_ghost')]


@pytest.mark.parametrize('path', sorted(_RECLAIM_PATHS))
def test_processes_that_exit_before_an_undelivered_signal_keep_the_fence(board, monkeypatch, path):
    """Both pids alive at the first look under a live owner, then both exit before the kill, which
    finds nothing: the reclaim did not end the attempt, so unknown execution is never released."""
    worker, interpreter = (subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE)
                           for _ in range(2))
    try:
        run = board.dead_attempt(
            worker_pid=worker.pid, worker_fingerprint=kbd._process_fingerprint(worker.pid), heartbeat_age=7200,
            owner_pid=os.getpid(), owner_birth=worker_birth(psutil.Process()), admission=('started', None))
        board.event('t_ghost', run, 'worker_bound', {'pid': interpreter.pid,
                    'started_at': kbd._process_fingerprint(interpreter.pid)}, NOW)
        board.conn.execute("UPDATE tasks SET max_runtime_seconds=1 WHERE id='t_ghost'")
        board.conn.commit()
        for child in (worker, interpreter):  # exit on their own, after the first gate
            child.kill()
            child.wait()

        def gone(pid, sig):
            raise ProcessLookupError

        monkeypatch.setattr(kanban_owner_recovery, 'owner_reclaim_blocked',
                            lambda conn, tid, **kw: False if not kw.get('crash_sweep') and kw.get('terminating')
                            else owner_reclaim_blocked(conn, tid, **kw))
        paths = {'ttl': lambda: kb.release_stale_claims(board.conn, signal_fn=gone),
                 'stale': lambda: kbd.detect_stale_running(board.conn, stale_timeout_seconds=1, signal_fn=gone),
                 'runtime': lambda: kbd.enforce_max_runtime(board.conn, signal_fn=gone)}
        assert not paths[path]()
        assert (board.state('t_ghost')['status'], board.state('t_ghost')['current_run_id']) == ('running', run)
    finally:
        for child in (worker, interpreter):
            child.kill()
            child.wait()


@pytest.mark.platforms('linux', 'macos')
@pytest.mark.parametrize('path', sorted(_RECLAIM_PATHS))
def test_a_signal_accepted_by_an_exited_unreaped_worker_keeps_the_fence(board, monkeypatch, path):
    """Both processes exit on their own after the first gate but stay unreaped: kill() succeeds on
    the zombie without ending anything, so it is no evidence this reclaim ended the attempt."""
    worker, interpreter = (subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE)
                           for _ in range(2))
    try:
        run = board.dead_attempt(
            worker_pid=worker.pid, worker_fingerprint=kbd._process_fingerprint(worker.pid), heartbeat_age=7200,
            owner_pid=os.getpid(), owner_birth=worker_birth(psutil.Process()), admission=('started', None))
        board.event('t_ghost', run, 'worker_bound', {'pid': interpreter.pid,
                    'started_at': kbd._process_fingerprint(interpreter.pid)}, NOW)
        board.conn.execute("UPDATE tasks SET max_runtime_seconds=1 WHERE id='t_ghost'")
        board.conn.commit()
        for child in (worker, interpreter):  # exit on their own, left unreaped
            assert child.stdin is not None
            child.stdin.close()
        deadline = time.time() + 10
        while any(psutil.Process(c.pid).status() != psutil.STATUS_ZOMBIE for c in (worker, interpreter)):
            assert time.time() < deadline, 'children never exited'
            time.sleep(0.02)

        monkeypatch.setattr(kanban_owner_recovery, 'owner_reclaim_blocked',
                            lambda conn, tid, **kw: False if not kw.get('crash_sweep') and kw.get('terminating')
                            else owner_reclaim_blocked(conn, tid, **kw))
        paths = {'ttl': lambda: kb.release_stale_claims(board.conn, signal_fn=os.kill),
                 'stale': lambda: kbd.detect_stale_running(board.conn, stale_timeout_seconds=1, signal_fn=os.kill),
                 'runtime': lambda: kbd.enforce_max_runtime(board.conn, signal_fn=os.kill)}
        assert not paths[path]()
        assert (board.state('t_ghost')['status'], board.state('t_ghost')['current_run_id']) == ('running', run)
    finally:
        for child in (worker, interpreter):
            child.kill()
            child.wait()


def _retire(board, *, request_id=None, status='terminal', marker=True):
    """Retirement moved the admission into a tombstone (hermes_state_mutation_retirement)."""
    from hermes_state_mutation_retirement import RETIRED_PREFIX
    from hermes_state_terminal import ADMISSION_PREFIX
    receipt = kanban_owner_recovery._owner_receipt(board.conn, 't_ghost')
    with sqlite3.connect(board.ledger) as store:
        store.execute('CREATE TABLE IF NOT EXISTS state_meta (key TEXT PRIMARY KEY, value TEXT)')
        store.execute('DELETE FROM session_admissions')
        if marker:
            store.execute('INSERT INTO state_meta VALUES (?, ?)', (RETIRED_PREFIX + receipt['session_id'], '{}'))
        row = {'admission_id': 'a1', 'target_session_id': receipt['session_id'],
               'request_id': request_id or receipt['request_id'], 'status': status, 'outcome': 'interrupted'}
        store.execute('INSERT INTO state_meta VALUES (?, ?)', (ADMISSION_PREFIX + 'a1', json.dumps(row)))


@pytest.mark.parametrize('shape, settled', [
    ('exact', True), ('other-request', False), ('not-retired', False), ('non-terminal', False)])
def test_a_retired_terminal_admission_settles_only_its_exact_attempt(board, shape, settled):
    run = board.dead_attempt(worker_bound=True, heartbeat_age=600, admission=('started', None))
    _retire(board, request_id='other' if shape == 'other-request' else None,
            status='unknown' if shape == 'non-terminal' else 'terminal', marker=shape != 'not-retired')
    assert kanban_owner_recovery.unsettled_execution(board.conn, 't_ghost') is (not settled)
    assert kbd.detect_crashed_workers(board.conn) == (['t_ghost'] if settled else [])
    if not settled:
        assert kb.release_stale_claims(board.conn) == 0
        assert board.state('t_ghost')['current_run_id'] == run


@pytest.mark.parametrize('foreign', [True, False])
def test_a_foreign_hosts_pids_are_not_a_mid_run_loss(board, foreign):
    run = board.dead_attempt(worker_bound=True, heartbeat_age=600, admission=('started', None),
                             lock_host='elsewhere' if foreign else None, expires_age_seconds=-3600)
    board.conn.execute('UPDATE task_runs SET last_heartbeat_at=? WHERE id=?', (NOW - 600, run))
    board.conn.commit()
    kanban_owner_recovery.report_unbound_attempts(board.conn)
    stalled = [json.loads(e['payload'])['stage'] for e in board.events('t_ghost') if e['kind'] == 'admission_stalled']
    assert stalled == ([] if foreign else ['unsettled'])
