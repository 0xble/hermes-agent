"""A lost managed worker must be DISPOSED OF on the board, within one dispatcher tick.

Regression for a card left ``running`` after its managed worker died in the ``worker.adopt``
handshake (claim expired, every recorded pid dead, the owner gateway alive and its admission
settled ``terminal/interrupted``). These tests pin the disposition the dispatcher owes every
lost attempt:

  A1  a killed worker under a live claim is booked ``crashed`` within one tick;
  A2  an elapsed ``claim_expires`` never leaves the card ``running`` after one tick, even
      with no heartbeat and no pid (and even behind a settled owner receipt);
  A3  every such booking of a card-side loss increments ``consecutive_failures``, so
      ``kanban.failure_limit`` covers it and the card blocks at the limit. A lost channel
      alone cannot prove the task never started (``test_kanban_pre_execution_loss``).
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_owner_recovery

NOW = int(time.time())
HOST = kb._claimer_id().split(":", 1)[0]
FINGERPRINT = "6a232414-2dbf-40ab-a534-d9b71db05658:116|4162240"
CLAIM_LAPSED = -1800  # claim_expires_in for a claim that expired half an hour ago


def _absent_pid(base: int = 3_800_000) -> int:
    pid = base
    while psutil.pid_exists(pid):
        pid += 1
    return pid


@pytest.fixture
def board(tmp_path, monkeypatch):
    """An isolated HERMES_HOME board plus the owner ledger a receipt points at."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    conn = kbc.connect()
    ledger = tmp_path / "state.db"
    with sqlite3.connect(ledger) as store:
        store.execute(
            "CREATE TABLE session_admissions "
            "(target_session_id TEXT, request_id TEXT, status TEXT, outcome TEXT)"
        )
    scratch = _Board(conn, ledger)
    yield scratch
    conn.close()


class _Board:
    def __init__(self, conn, ledger: Path):
        self.conn = conn
        self.ledger = ledger

    # --- seeding ----------------------------------------------------------------------
    def running(
        self, tid: str = "t_lost", *, worker_pid=None, record_worker_pid: bool = True,
        claim_expires_in: int = 900, heartbeat_age=None, owner: bool = True,
        admission=("terminal", "interrupted"), worker_lost=None, dead_seconds: int = 120,
        owner_pid=None, lost_to_restart: bool = False,
    ) -> int:
        """A ``running`` card whose managed worker was lost."""
        worker_pid = _absent_pid() if worker_pid is None else int(worker_pid)
        lock = f"{HOST}:{_absent_pid(base=3_900_000)}"
        started = NOW - dead_seconds
        run_id = int(self.conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, claim_lock, claim_expires, "
            "worker_pid, started_at) VALUES (?, 'fan', 'running', ?, ?, ?, ?)",
            (tid, lock, NOW + claim_expires_in, worker_pid if record_worker_pid else None, started),
        ).lastrowid)
        self.conn.execute(
            "INSERT INTO tasks (id, title, assignee, status, created_at, claim_lock, claim_expires, "
            "worker_pid, worker_started_at, last_heartbeat_at, current_run_id, started_at, priority) "
            "VALUES (?, ?, 'fan', 'running', ?, ?, ?, ?, ?, ?, ?, ?, 5)",
            (tid, tid, NOW - 86400, lock, NOW + claim_expires_in,
             worker_pid if record_worker_pid else None,
             FINGERPRINT if record_worker_pid else None,
             (NOW - heartbeat_age) if heartbeat_age is not None else None, run_id, started),
        )
        self.event(tid, run_id, "claimed", {"lock": lock, "expires": NOW + claim_expires_in}, started)
        self.event(tid, run_id, "spawned",
                   {"pid": worker_pid, "started_at": FINGERPRINT} if record_worker_pid else {}, started)
        if owner:
            request_id = f'kanban:["default","{tid}",{run_id}]'
            self.event(tid, run_id, "owner_admitted",
                       {"db": str(self.ledger), "session_id": "sess-1", "pid": owner_pid or _absent_pid(base=3_950_000),
                        "request_id": request_id}, started + 3)
            if admission:
                with sqlite3.connect(self.ledger) as store:
                    store.execute("INSERT INTO session_admissions VALUES ('sess-1', ?, ?, ?)",
                                  (request_id, admission[0], admission[1]))
        if worker_lost is not None:
            self.event(tid, run_id, "worker_lost",
                       {"reason": worker_lost, "claim_lock": lock, "run_id": run_id,
                        "pid": worker_pid, "bound": False, **({"restart": True} if lost_to_restart else {})},
                       started + 24)
        self.conn.commit()
        return run_id

    def event(self, tid: str, run: int, kind: str, payload: dict, ts: int) -> None:
        self.conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)", (tid, run, kind, json.dumps(payload), ts))

    # --- reading ---------------------------------------------------------------------
    def state(self, tid: str) -> dict:
        return dict(self.conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone())

    def run(self, run_id: int) -> dict:
        return dict(self.conn.execute("SELECT * FROM task_runs WHERE id = ?", (run_id,)).fetchone())

    def tick(self, *, failure_limit: int | None = None) -> kbd.DispatchResult:
        """One real dispatcher tick: reclaim phase + promotion, no spawn slot."""
        return kbd.dispatch_once(self.conn, max_spawn=0, failure_limit=failure_limit,
                                 stale_timeout_seconds=0)


# --- A1: a killed worker under a LIVE claim is booked crashed within one tick --------------

def test_a_killed_managed_worker_is_disposed_of_within_one_tick(board):
    run_id = board.running("t_killed", claim_expires_in=900, heartbeat_age=30,
                           worker_lost="managed_worker_failed")
    board.tick(failure_limit=2)
    row, run = board.state("t_killed"), board.run(run_id)
    assert row["status"] == "ready"                      # left ``running``
    assert (row["claim_lock"], row["worker_pid"], row["current_run_id"]) == (None, None, None)
    assert run["outcome"] == "crashed"
    assert "managed worker lost: managed_worker_failed" in run["error"]
    assert json.loads(run["metadata"])["attempt_note"] == "managed worker lost: managed_worker_failed"
    assert row["consecutive_failures"] == 0              # never bound: no card code ran
    assert json.loads(run["metadata"]).get("infrastructure") is True
    assert row["last_failure_error"]


def test_a_worker_lost_to_a_card_side_reason_blocks_the_card_at_the_failure_limit(board):
    """The breaker covers a card-side loss: one loss short of the limit, the next loss blocks.

    ``_account_crashes`` books a plain crash against ``DEFAULT_FAILURE_LIMIT`` (the sweep
    resolves the threshold there rather than against the dispatcher's ``failure_limit``),
    so the card is seeded one failure short of that limit instead of pinning a threshold
    this path never reads.
    """
    board.running("t_killed", claim_expires_in=900, heartbeat_age=30,
                  worker_lost="invalid_worker_frame")
    board.conn.execute("UPDATE tasks SET consecutive_failures = ? WHERE id = 't_killed'",
                       (kbd.DEFAULT_FAILURE_LIMIT - 1,))
    board.conn.commit()
    board.tick()
    row = board.state("t_killed")
    assert row["status"] == "blocked"
    assert row["consecutive_failures"] == kbd.DEFAULT_FAILURE_LIMIT
    kinds = [r["kind"] for r in board.conn.execute(
        "SELECT kind FROM task_events WHERE task_id = 't_killed' ORDER BY id")]
    assert "gave_up" in kinds


@pytest.mark.parametrize("reason, charged", [("invalid_worker_frame", 1), ("managed_worker_failed", 0)],
                         ids=["card-side", "channel-lost"])
def test_a_lost_worker_that_exited_cleanly_is_a_crash_not_a_protocol_violation(board, reason, charged):
    """rc=0 after a lost managed execution is not a protocol violation: the turn never ran.
    A card-side loss charges the breaker once, a channel lost before binding never."""
    run_id = board.running("t_clean", claim_expires_in=900, heartbeat_age=30, worker_lost=reason)
    # The worker's own exit trailer says rc=0 (the CLI's epilogue after a lost turn).
    log = kb.worker_log_path("t_clean")
    log.parent.mkdir(parents=True, exist_ok=True)
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
    log.write_text(f"I fixed the protocol violation from the last run.\n{KANBAN_WORKER_EXIT_TRAILER}0\n",
                   encoding="utf-8")
    board.tick(failure_limit=2)
    run = board.run(run_id)
    assert run["outcome"] == "crashed"
    assert f"managed worker lost: {reason}" in run["error"]
    assert run["error"].startswith("pid ") and "exited cleanly after its managed worker was lost." in run["error"]
    assert "I fixed the protocol violation" in run["error"]  # the worker's own output is kept
    assert run["error"].index("[managed worker lost") < run["error"].index("Worker's last output")
    assert "without kanban_complete" not in run["error"]
    assert board.state("t_clean")["consecutive_failures"] == charged
    # Not a protocol violation as well: one loss is charged to one budget.
    assert "protocol_violation" not in json.loads(run["metadata"] or "{}")
    kinds = [r[0] for r in board.conn.execute(
        "SELECT kind FROM task_events WHERE task_id='t_clean' AND run_id=?", (run_id,))]
    assert "protocol_violation" not in kinds and "crashed" in kinds
    assert kbd._protocol_violation_streak(board.conn, "t_clean") == 0


def test_a_crash_whose_output_quotes_protocol_violation_is_not_one(board):
    """The streak's text match reads our own error head, never the worker's quoted output."""
    run_id = board.running("t_quote", claim_expires_in=900, heartbeat_age=30, owner=False)
    log = kb.worker_log_path("t_quote")
    log.parent.mkdir(parents=True, exist_ok=True)
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
    log.write_text(f"Retrying after the earlier protocol violation.\n{KANBAN_WORKER_EXIT_TRAILER}1\n",
                   encoding="utf-8")
    board.tick(failure_limit=5)
    run = board.run(run_id)
    assert run["outcome"] == "crashed" and "protocol violation" in run["error"]
    assert kbd._protocol_violation_streak(board.conn, "t_quote") == 0


# --- A2: an elapsed claim lock is never "still running" after one tick ---------------------

@pytest.mark.parametrize("shape, error, charged", [
    (dict(record_worker_pid=False, owner=False), "stale_lock=", 1),
    (dict(record_worker_pid=False, owner=True), "owner admission settled interrupted", 1),
    (dict(owner=False), "stale_lock=", 1),
    # Lost its owner link before binding: no card code ran, so the reclaim does not charge it.
    (dict(owner=True, worker_lost="managed_worker_failed"), "managed worker lost: managed_worker_failed", 0),
], ids=["no-pid", "no-pid-receipt", "dead-pid", "dead-pid-lost"])
def test_an_elapsed_claim_never_stays_running_after_one_tick(board, shape, error, charged):
    run_id = board.running("t_lapsed", claim_expires_in=CLAIM_LAPSED, heartbeat_age=None, **shape)
    board.tick(failure_limit=2)
    row, run = board.state("t_lapsed"), board.run(run_id)
    assert row["status"] == "ready"
    assert run["outcome"] == "reclaimed"
    assert error in run["error"]
    assert row["consecutive_failures"] == charged


def test_an_expired_claim_whose_worker_was_lost_before_binding_is_bounded_not_endless(board):
    """The uncharged reclaim shares the storage-transient streak cap: past it the loss is charged."""
    for n in range(kbd.STORAGE_TRANSIENT_RETRY_LIMIT):
        board.conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, metadata) "
                           "VALUES ('t_cap', 'fan', 'reclaimed', ?, ?, '{\"storage_transient\": true}')",
                           (NOW - 5000 + n, NOW - 4000 + n))
    run_id = board.running("t_cap", claim_expires_in=CLAIM_LAPSED, heartbeat_age=None,
                           owner=True, worker_lost="managed_worker_failed")
    board.tick(failure_limit=9)
    assert board.state("t_cap")["consecutive_failures"] == 1
    assert json.loads(board.run(run_id)["metadata"])["storage_transient"] is True


def test_a_settled_receipt_with_a_live_gateway_owner_no_longer_holds_the_claim(board):
    """The fence itself: a live owner PROCESS is not a live ATTEMPT."""
    import os
    board.running("t_gateway", claim_expires_in=CLAIM_LAPSED, owner=True, owner_pid=os.getpid(),
                  admission=("terminal", "interrupted"))
    assert kanban_owner_recovery.owner_reclaim_paused(board.conn, "t_gateway") is True
    assert kanban_owner_recovery.owner_attempt_provably_over(board.conn, "t_gateway") is True
    board.tick(failure_limit=2)
    assert board.state("t_gateway")["status"] == "ready"


# --- the reclaim's kill step: an absent pid is gone, not "survived" -----------------------

@pytest.mark.parametrize("live", [False, True], ids=["absent-pid", "live-pid"])
def test_a_refused_signal_reads_the_pid_not_the_error(board, live):
    """A bare OSError from the kill (Windows reports an absent pid as error 87) is a success only
    when the pid is really gone; a live worker that refuses the signal is not terminated."""
    import os
    pid = os.getpid() if live else _absent_pid(base=3_970_000)

    def refusing_kill(pid, sig):
        raise OSError(87, "The parameter is incorrect")

    info = kbd._terminate_reclaimed_worker(pid, f"{HOST}:{_absent_pid(base=3_980_000)}",
                                           started_at=kbd._process_fingerprint(pid) if live else None,
                                           signal_fn=refusing_kill)
    assert info["terminated"] is (not live)


# --- D1: the OWNER writes the loss where the dispatcher can read it -----------------------
# ``worker.adopt`` precedes ``bind_worker_context``, so a worker that dies in the handshake
# writes neither ``worker_bound`` nor ``worker_result``: without this event the run learns
# nothing about its own loss and the dispatcher can only guess from a dead pid.

def _owner_policy(board, tid, run_id):
    from types import SimpleNamespace
    row = board.state(tid)
    return SimpleNamespace(kanban_json=json.dumps({
        "task_id": tid, "db": str(kb.kanban_db_path()), "run_id": run_id,
        "claim_lock": row["claim_lock"], "board": None,
    }))


@pytest.mark.asyncio
async def test_the_owner_records_the_loss_on_the_board_and_one_tick_disposes_of_it(board):
    """Through the gateway's loss handler: a Stop, a superseded generation or a cancellation
    records nothing; a real loss leaves one worker_lost event that the next tick books."""
    import asyncio
    from types import SimpleNamespace
    from gateway.session_managed_worker import _ManagedWorkerStopped, _record_lost_attempt
    run_id = board.running("t_owner", claim_expires_in=900, heartbeat_age=30)
    policy = _owner_policy(board, "t_owner", run_id)
    authority = SimpleNamespace()
    for exc, reason in [(_ManagedWorkerStopped(), "managed_worker_stopped"), (RuntimeError(), "stale_generation"),
                        (asyncio.CancelledError(), "CancelledError"),
                        (RuntimeError(), "managed_worker_failed")]:
        recording = _record_lost_attempt(authority, policy, exc, reason, None)
        if recording is not None:
            await recording
    events = [json.loads(r[0]) for r in board.conn.execute(
        "SELECT payload FROM task_events WHERE task_id='t_owner' AND kind='worker_lost'")]
    assert [e["reason"] for e in events] == ["managed_worker_failed"]

    board.tick(failure_limit=2)
    run = board.run(run_id)
    assert run["outcome"] == "crashed"
    assert "managed worker lost: managed_worker_failed" in run["error"]
    assert board.state("t_owner")["consecutive_failures"] == 0  # lost channel before binding: uncharged


def test_a_loss_recorded_against_a_superseded_run_is_dropped(board):
    """The owner's note is run-scoped: it may never be evidence about a LATER attempt."""
    from gateway.session_kanban import record_worker_loss
    run_id = board.running("t_stale", claim_expires_in=900, heartbeat_age=30)
    policy = _owner_policy(board, "t_stale", run_id)

    def count():
        return board.conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id='t_stale' AND kind='worker_lost'").fetchone()[0]
    record_worker_loss(policy, "managed_worker_failed", pid=1234, bound=False)
    assert count() == 1
    board.conn.execute("UPDATE tasks SET status='ready', current_run_id=NULL WHERE id='t_stale'")
    board.conn.commit()
    record_worker_loss(policy, "managed_worker_failed", pid=1234, bound=False)
    assert count() == 1


# --- an owner restart is the host's reason, never a failed attempt (within a streak) --------

def _prior_restarts(board, tid: str, count: int) -> None:
    """``count`` earlier attempts of ``tid`` re-queued for an owner restart (closed, marked)."""
    for n in range(count):
        board.conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, outcome, started_at, ended_at, metadata) "
            "VALUES (?, 'fan', 'reclaimed', 'reclaimed', ?, ?, ?)",
            (tid, NOW - 9000 + n * 100, NOW - 8950 + n * 100, json.dumps({"owner_restart": True})))
    board.conn.commit()


def test_a_worker_that_exits_as_an_owner_stop_is_requeued_without_a_charge(board):
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
    from hermes_cli.turn_exit import KANBAN_OWNER_STOP_EXIT_CODE
    run_id = board.running("t_stop", claim_expires_in=900, heartbeat_age=30, owner=False)
    log = kb.worker_log_path("t_stop")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"\n{KANBAN_WORKER_EXIT_TRAILER}{KANBAN_OWNER_STOP_EXIT_CODE}\n", encoding="utf-8")
    result = board.tick(failure_limit=1)
    row, run = board.state("t_stop"), board.run(run_id)
    assert (row["status"], row["consecutive_failures"], run["outcome"]) == ("ready", 0, "reclaimed")
    assert json.loads(run["metadata"])["owner_restart"] is True
    assert "t_stop" not in result.crashed and "t_stop" not in result.auto_blocked


@pytest.mark.parametrize("shape", [
    dict(claim_expires_in=900, heartbeat_age=30),                    # crash sweep: dead worker pid
    dict(claim_expires_in=CLAIM_LAPSED, record_worker_pid=False),    # TTL reclaim: no pid ever bound
], ids=["crash-sweep", "ttl-reclaim"])
@pytest.mark.parametrize("reason", ["owner restarted", ""], ids=["named", "no-reason"])
def test_an_attempt_lost_to_an_owner_restart_is_requeued_without_a_charge(board, shape, reason):
    run_id = board.running("t_restart", worker_lost=reason, lost_to_restart=True, **shape)
    board.tick(failure_limit=1)
    row, run = board.state("t_restart"), board.run(run_id)
    assert (row["status"], row["consecutive_failures"], run["outcome"]) == ("ready", 0, "reclaimed")
    assert json.loads(run["metadata"])["owner_restart"] is True


def _bound_exit(board, tid, run_id, code):
    lock = board.state(tid)["claim_lock"]
    binding = {"pid": _absent_pid(base=3_960_000), "claim_lock": lock}
    board.event(tid, run_id, "worker_bound", binding, NOW - 100)
    board.event(tid, run_id, "worker_result", {**binding, "exit_code": code, "last_output": ""}, NOW - 90)
    board.conn.commit()


def test_an_owner_restart_that_exits_code_1_is_not_charged_and_never_gives_up(board):
    """The turn a restart cut short exits 1 after boot recovery recorded ``owner restarted``:
    the card keeps 0 failures, is re-queued, and the systemic burst (limit 1) never gives up."""
    run_ids = {}
    for n in range(3):
        tid = f"t_burst{n}"
        run_ids[tid] = board.running(tid, claim_expires_in=900, heartbeat_age=30,
                                     worker_lost="owner restarted", lost_to_restart=True)
        _bound_exit(board, tid, run_ids[tid], 1)
    result = board.tick(failure_limit=1)
    for tid, run_id in run_ids.items():
        row, run = board.state(tid), board.run(run_id)
        assert (row["status"], row["consecutive_failures"], run["outcome"]) == ("ready", 0, "reclaimed")
        assert json.loads(run["metadata"])["owner_restart"] is True
    assert not result.crashed and not result.auto_blocked
    assert not board.conn.execute("SELECT 1 FROM task_events WHERE kind='gave_up'").fetchone()


def test_exit_code_1_without_an_owner_restart_record_is_still_charged(board):
    run_id = board.running("t_real", claim_expires_in=900, heartbeat_age=30)
    _bound_exit(board, "t_real", run_id, 1)
    board.tick(failure_limit=5)
    assert (board.state("t_real")["consecutive_failures"], board.run(run_id)["outcome"]) == (1, "crashed")


@pytest.mark.parametrize("shape", [
    dict(claim_expires_in=900, heartbeat_age=30),
    dict(claim_expires_in=CLAIM_LAPSED, record_worker_pid=False),
], ids=["crash-sweep", "ttl-reclaim"])
def test_the_restart_after_a_free_streak_is_charged(board, shape):
    """A card whose attempts keep ending in owner restarts (one that takes its gateway down)
    still reaches its retry budget: past OWNER_RESTART_LIMIT in a row, the next one is charged."""
    from hermes_cli.kanban_owner_recovery import OWNER_RESTART_LIMIT
    run_id = board.running("t_loop", worker_lost="owner restarted", lost_to_restart=True, **shape)
    _prior_restarts(board, "t_loop", OWNER_RESTART_LIMIT)
    board.tick(failure_limit=5)
    row, run = board.state("t_loop"), board.run(run_id)
    assert row["consecutive_failures"] == 1
    assert "owner_restart" not in json.loads(run["metadata"] or "{}")


def test_a_timeout_through_an_owner_restart_is_not_charged(board):
    """The attempt's clock ran through the owner's restart: the timeout re-queues it uncharged."""
    run_id = board.running("t_slow", claim_expires_in=900, heartbeat_age=30, owner=False,
                           worker_lost="owner restarted", lost_to_restart=True)
    board.conn.execute("UPDATE tasks SET max_runtime_seconds = 1 WHERE id = 't_slow'")
    board.conn.commit()
    assert kbd.enforce_max_runtime(board.conn, signal_fn=lambda _pid, _sig: None) == ["t_slow"]
    row, run = board.state("t_slow"), board.run(run_id)
    assert (row["consecutive_failures"], run["outcome"]) == (0, "timed_out")
    assert json.loads(run["metadata"])["owner_restart"] is True


@pytest.mark.asyncio
async def test_only_the_owners_own_stop_records_a_restart(board):
    """The cause decides, not the owner's state: a worker the owner Stopped for its restart is the
    owner's restart; a loss during a drain that the owner did not cause is charged. A real loss
    recorded before the restart keeps its verdict."""
    from types import SimpleNamespace
    from gateway.session_kanban import record_worker_loss
    from gateway.session_managed_worker import _ManagedWorkerStopped, _record_lost_attempt
    draining = SimpleNamespace(retiring=True, runner=SimpleNamespace(_draining=True))

    run_id = board.running("t_stopped", claim_expires_in=900, heartbeat_age=30)
    policy = _owner_policy(board, "t_stopped", run_id)
    recording = _record_lost_attempt(draining, policy, _ManagedWorkerStopped(), "managed_worker_stopped", None, owner_stop=True)
    assert recording is not None
    await recording
    record_worker_loss(policy, "owner restarted", restart=True)  # boot recovery finds it recorded
    events = [json.loads(r[0]) for r in board.conn.execute(
        "SELECT payload FROM task_events WHERE task_id='t_stopped' AND kind='worker_lost'")]
    assert [(e["reason"], e.get("restart")) for e in events] == [("managed_worker_stopped", True)]

    crashed = board.running("t_crash", claim_expires_in=900, heartbeat_age=30)
    policy = _owner_policy(board, "t_crash", crashed)
    await _record_lost_attempt(draining, policy, RuntimeError(), "invalid_worker_frame", None)
    record_worker_loss(policy, "owner restarted", restart=True)
    board.tick(failure_limit=5)
    assert (board.state("t_stopped")["consecutive_failures"], board.run(run_id)["outcome"]) == (0, "reclaimed")
    assert (board.state("t_crash")["consecutive_failures"], board.run(crashed)["outcome"]) == (1, "crashed")


@pytest.mark.parametrize("terminal_result", [None, 1, 79], ids=["forced-stop", "crash", "cooperative-stop"])
@pytest.mark.asyncio
async def test_gateway_stop_accounting_uses_exact_attempt_evidence(board, terminal_result):
    from types import SimpleNamespace
    from gateway.session_managed_worker import _ManagedWorkerStopped, _record_lost_attempt
    from hermes_cli.kanban_owner_recovery import OWNER_RESTART_LIMIT

    tid = "t_drain"
    run_id = board.running(tid)
    _prior_restarts(board, tid, OWNER_RESTART_LIMIT)
    state = board.state(tid)
    pid = _absent_pid()
    scope = {"pid": pid}
    binding = {"pid": pid, "claim_lock": state["claim_lock"]}
    board.event(tid, run_id, "worker_bound", binding, NOW)
    if terminal_result is not None:
        board.event(tid, run_id, "worker_result", {**binding, "exit_code": terminal_result}, NOW)
    board.conn.commit()
    policy = _owner_policy(board, tid, run_id)
    authority = SimpleNamespace(retiring=True, runner=SimpleNamespace(_draining=True))
    reason = "managed_worker_stopped"
    recording = _record_lost_attempt(authority, policy, _ManagedWorkerStopped(), reason, scope, owner_stop=True)
    assert recording is not None
    await recording
    result = board.tick()
    run = board.run(run_id)
    if terminal_result == 1:
        assert (run["outcome"], board.state(tid)["consecutive_failures"]) == ("crashed", 1)
        assert tid in result.crashed
    else:
        assert (run["outcome"], board.state(tid)["consecutive_failures"]) == ("reclaimed", 0)
        assert json.loads(run["metadata"])["infrastructure"] is True
        assert tid not in result.crashed


@pytest.mark.asyncio
async def test_eof_after_a_gateway_stop_request_is_not_proof_it_killed_the_worker(board):
    from types import SimpleNamespace
    from gateway.session_managed_worker import _record_lost_attempt

    tid = "t_eof"
    run_id = board.running(tid)
    policy = _owner_policy(board, tid, run_id)
    authority = SimpleNamespace(retiring=True, runner=SimpleNamespace(_draining=True))
    recording = _record_lost_attempt(authority, policy, EOFError(), "EOFError", {"pid": _absent_pid()}, owner_stop=True)
    assert recording is not None
    await recording
    board.tick()
    assert (board.run(run_id)["outcome"], board.state(tid)["consecutive_failures"]) == ("crashed", 1)
