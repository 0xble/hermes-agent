"""Only proven startup losses bypass the retry budget and the same-error breaker."""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
pytest_plugins = ("tests.hermes_cli.test_kanban_managed_worker_loss",)


def _write_exit_trailer(tid: str, code: int) -> None:
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"\n{KANBAN_WORKER_EXIT_TRAILER}{code}\n", encoding="utf-8")


def test_five_proven_startup_losses_in_one_tick_stay_retryable(board):
    from hermes_cli.turn_exit import KANBAN_OWNER_SILENT_EXIT_CODE
    runs = {f"t_lost{n}": board.running(f"t_lost{n}", owner=False) for n in range(5)}
    for tid in runs:
        pid = board.state(tid)["worker_pid"]
        log = kb.worker_log_path(tid)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"{KANBAN_WORKER_EXIT_TRAILER}{KANBAN_OWNER_SILENT_EXIT_CODE} pid={pid}\n", encoding="utf-8")
    result = board.tick()
    assert result.auto_blocked == []
    for tid, run_id in runs.items():
        row, run = board.state(tid), board.run(run_id)
        assert row["status"] == "ready"
        assert row["consecutive_failures"] == 0
        assert run["outcome"] == "crashed"
        assert json.loads(run["metadata"])["infrastructure"] is True
        assert kbd.check_respawn_guard(board.conn, tid) == "infrastructure_cooldown"
        kinds = [r["kind"] for r in board.conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ?", (tid,))]
        assert "gave_up" not in kinds


@pytest.mark.parametrize("provider_error", [
    "Provider said: HTTP 503: auth_unavailable: no auth available "
    "(providers=codex, model=gpt-6.2-sol; last upstream error: server_is_overloaded). "
    "The fallback chain was exhausted; no eligible route remains.",
    "Provider said: HTTP 429: All credentials for model minimax-m4 are cooling down "
    "(last error: rate_limit_error). The fallback chain was exhausted; no eligible route remains.",
])
def test_a_worker_lost_after_a_provider_wall_is_uncharged(board, provider_error):
    """An EOF after the provider exhausted every route is a host/provider loss, not the card's."""
    run_id = board.running("t_provider_lost", claim_expires_in=900, heartbeat_age=30,
                           worker_lost="EOFError")
    log = kb.worker_log_path("t_provider_lost")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(provider_error + "\n", encoding="utf-8")
    board.conn.execute("UPDATE tasks SET consecutive_failures = 2 WHERE id = 't_provider_lost'")
    board.conn.commit()
    board.tick(failure_limit=3)
    row, run = board.state("t_provider_lost"), board.run(run_id)
    assert row["status"] == "ready"
    assert row["consecutive_failures"] == 2
    assert run["outcome"] == "crashed"
    assert json.loads(run["metadata"])["infrastructure"] is True
    assert kbd.check_respawn_guard(board.conn, "t_provider_lost") == "infrastructure_cooldown"
    kinds = [r["kind"] for r in board.conn.execute(
        "SELECT kind FROM task_events WHERE task_id = 't_provider_lost'")]
    assert "gave_up" not in kinds


def test_a_worker_that_lost_its_owner_before_binding_is_uncharged(board):
    """``worker.adopt`` never reached the owner (a gateway handshake that timed out under load):
    the interpreter bound nothing, so no card code ran and a retry is safe."""
    run_id = board.running("t_unbound", claim_expires_in=900, heartbeat_age=30, worker_lost="managed_worker_failed")
    board.conn.execute("UPDATE tasks SET consecutive_failures = 1 WHERE id = 't_unbound'")
    board.conn.commit()
    board.tick(failure_limit=2)
    row, run = board.state("t_unbound"), board.run(run_id)
    assert (row["status"], row["consecutive_failures"]) == ("ready", 1)
    meta = json.loads(run["metadata"])
    assert meta["infrastructure"] is True and meta["unstarted"] is True
    assert kbd.check_respawn_guard(board.conn, "t_unbound") == "infrastructure_cooldown"


def test_a_worker_lost_after_it_bound_is_still_charged(board):
    run_id = board.running("t_bound", claim_expires_in=900, heartbeat_age=30, worker_lost="managed_worker_failed")
    lock = board.state("t_bound")["claim_lock"]
    with board.conn:
        kb._append_event(board.conn, "t_bound", "worker_bound",
                         {"pid": board.state("t_bound")["worker_pid"] + 1, "claim_lock": lock}, run_id=run_id)
    board.tick(failure_limit=2)
    row, run = board.state("t_bound"), board.run(run_id)
    assert row["consecutive_failures"] == 1
    assert "infrastructure" not in json.loads(run["metadata"])


def test_unbound_worker_losses_past_the_retry_cap_are_charged(board):
    for attempt in range(kbd.STORAGE_TRANSIENT_RETRY_LIMIT):
        board.running("t_unbound_cap", claim_expires_in=900, heartbeat_age=30, worker_lost="managed_worker_failed")
        board.tick()
        assert board.state("t_unbound_cap")["consecutive_failures"] == 0, attempt
        board.conn.execute("DELETE FROM tasks WHERE id = 't_unbound_cap'")
        board.conn.commit()
    board.running("t_unbound_cap", claim_expires_in=900, heartbeat_age=30, worker_lost="managed_worker_failed")
    board.tick()
    assert board.state("t_unbound_cap")["consecutive_failures"] == 1


_DEADLINE_OUTPUT = ("Session: local-abc \u26a0\ufe0f No reply: the Hermes gateway restarted or became unavailable "
                    "during this turn and did not return before the retry deadline. Pending worker writes "
                    "remain in the local journal for explicit retry or authenticated adoption. Do not resend the turn.")


def _bound_run(board, tid, output):
    run_id = board.running(tid, claim_expires_in=900, heartbeat_age=30, worker_lost="managed_worker_failed")
    lock = board.state(tid)["claim_lock"]
    with board.conn:
        kb._append_event(board.conn, tid, "worker_bound",
                         {"pid": board.state(tid)["worker_pid"] + 1, "claim_lock": lock}, run_id=run_id)
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(output + "\n", encoding="utf-8")
    return run_id


def test_a_bound_worker_whose_owner_never_answered_in_time_is_uncharged(board):
    """The gateway stayed up but stalled past the worker's retry deadline: the host's loss, not the card's."""
    run_id = _bound_run(board, "t_deadline", _DEADLINE_OUTPUT)
    board.tick()
    row, run = board.state("t_deadline"), board.run(run_id)
    assert (row["status"], row["consecutive_failures"]) == ("ready", 0)
    meta = json.loads(run["metadata"])
    assert meta["infrastructure"] is True and meta["owner_deadline"] is True


def test_a_bound_worker_loss_without_the_deadline_text_is_still_charged(board):
    _bound_run(board, "t_plain_bound", "something else broke")
    board.tick()
    assert board.state("t_plain_bound")["consecutive_failures"] == 1


def test_one_card_lost_to_ambiguous_eof_is_charged(board):
    run_id = board.running("t_eof", claim_expires_in=900, heartbeat_age=30, worker_lost="EOFError")
    board.conn.execute("UPDATE tasks SET consecutive_failures = 2 WHERE id = 't_eof'")
    board.conn.commit()
    board.tick(failure_limit=3)
    row, run = board.state("t_eof"), board.run(run_id)
    assert (row["status"], row["consecutive_failures"]) == ("blocked", 3)
    assert run["outcome"] == "crashed"
    assert "managed worker lost: EOFError" in run["error"]
    assert row["last_failure_error"]
    assert not json.loads(run["metadata"]).get("infrastructure")


@pytest.mark.parametrize("fault", ["storage", "expired", "prose", "refusal", "wrong_claim", "wrong_pid"])
def test_terminal_storage_loss_parks_only_the_bound_attempt(board, monkeypatch, fault):
    import os
    from types import SimpleNamespace
    from agent.runtime_session_store import WorkerPersistenceError
    from gateway import session_kanban as worker
    from tests.hermes_cli.test_kanban_managed_worker_loss import _absent_pid

    tid = "t_persist"
    run = board.running(tid, admission=("terminal", "failed"), claim_expires_in=-60 if fault == "expired" else 900)
    claim = board.state(tid)["claim_lock"]
    context = dict(task_id=tid, run_id=run, claim_lock=claim, db=board.conn.execute(
        "PRAGMA database_list").fetchone()[2])
    binding = dict(pid=os.getpid(), claim_lock=claim)
    board.event(tid, run, "worker_bound", binding, 1)
    board.conn.commit()

    def fail(*args):
        if fault == "prose":
            raise RuntimeError("storage_unavailable")
        raise WorkerPersistenceError("permission_denied" if fault == "refusal" else "storage_unavailable")

    monkeypatch.setattr(worker, "_run_task_turns", fail)
    with pytest.raises(RuntimeError, match="storage_unavailable|permission_denied"):
        worker._run_worker_turns(SimpleNamespace(), {"policy": {"kanban_json": json.dumps(context)}}, [])
    if fault in ("wrong_claim", "wrong_pid"):
        replacement = dict(binding, claim_lock="other") if fault == "wrong_claim" else dict(
            binding, pid=_absent_pid(base=3_975_000))
        board.event(tid, run, "worker_bound", replacement, 2)
    if fault != "expired":  # the owner loss note is best effort
        board.event(tid, run, "worker_lost", dict(binding, reason="managed_worker_exception", bound=True), 3)
    board.conn.commit()
    board.tick()
    row = board.state(tid)
    meta = json.loads(board.run(run)["metadata"] or "{}")
    if fault in ("storage", "expired"):
        assert (row["status"], row["consecutive_failures"]) == ("blocked", 0)
        assert meta["infrastructure"] and meta["terminal_storage_failure"]
        assert _gave_up(board, tid) is None
        board.tick()
        assert board.state(tid)["status"] == "blocked"
    else:
        assert row["consecutive_failures"] == 1 and not meta.get("infrastructure")


def _storage_result(board, tid, *, pid, foreign=False, expired=False, admission=("terminal", "failed")):
    """A bound attempt whose turn recorded a typed terminal storage failure."""
    run = board.running(tid, admission=admission, claim_expires_in=-60 if expired else 900, heartbeat_age=30)
    lock = board.state(tid)["claim_lock"]
    if foreign:
        lock = "foreign-host:" + lock.split(":", 1)[1]
        board.conn.execute("UPDATE tasks SET claim_lock = ? WHERE id = ?", (lock, tid))
    binding = dict(pid=pid, claim_lock=lock)
    board.event(tid, run, "worker_bound", binding, 1)
    board.event(tid, run, "worker_result", dict(binding, exit_code=1, last_output="",
                                                 terminal_storage_failure=True), 2)
    board.conn.commit()
    return run


@pytest.mark.parametrize("foreign,recorded", [(False, True), (False, False), (True, True)])
def test_missing_submitter_pid_parks_only_local_proven_storage_loss(board, foreign, recorded):
    """The dispatcher can exit after spawn, before writing the submitter PID."""
    from tests.hermes_cli.test_kanban_managed_worker_loss import _absent_pid

    tid = "t_spawn"
    if recorded:
        run = _storage_result(board, tid, pid=_absent_pid(), foreign=foreign, expired=True)
        board.event(tid, run, "worker_lost", dict(reason="owner restarted", restart=True), 3)
    else:
        run = board.running(tid, claim_expires_in=900)
    board.conn.execute("UPDATE tasks SET worker_pid = NULL, worker_started_at = NULL WHERE id = ?", (tid,))
    board.conn.execute("UPDATE task_runs SET worker_pid = NULL, worker_started_at = NULL WHERE id = ?", (run,))
    board.conn.commit()
    board.tick()
    row = board.state(tid)
    assert row["consecutive_failures"] == 0
    if recorded and not foreign:
        assert row["status"] == "blocked"
        meta = json.loads(board.run(run)["metadata"])
        assert meta["terminal_storage_failure"] and not meta.get("owner_restart")
        assert board.run(run)["outcome"] == "crashed"
        board.tick()
        assert board.state(tid)["status"] == "blocked"
    else:
        assert row["status"] == "running"


def test_a_foreign_hosts_storage_result_is_never_requeued_by_ttl_reclaim(board):
    """Host locality judges pids, not durable evidence: a foreign sweeper must not replay it."""
    import psutil
    pid = 3_970_000
    while psutil.pid_exists(pid):
        pid += 1
    _storage_result(board, "t_foreign", pid=pid, foreign=True, expired=True)
    board.tick()
    row = board.state("t_foreign")
    assert (row["status"], row["consecutive_failures"]) == ("running", 0)


def test_a_live_submitter_on_an_unsettled_storage_failure_is_timed_out_and_parked(board):
    """The owner could not settle the admission, so the receipt stays open: max-runtime still
    ends the submitter, and the run is parked uncharged rather than released for replay."""
    import psutil
    pid = 3_975_000
    while psutil.pid_exists(pid):
        pid += 1
    tid = "t_stuck"
    run = _storage_result(board, tid, pid=pid, admission=("started", None))
    board.conn.execute("UPDATE tasks SET max_runtime_seconds = 1 WHERE id = ?", (tid,))
    board.conn.commit()
    signals = []
    assert kbd.enforce_max_runtime(board.conn, signal_fn=lambda p, s: signals.append(p)) == []
    assert signals == [board.state(tid)["worker_pid"]]
    assert board.state(tid)["status"] == "running"
    board.tick()
    row = board.state(tid)
    meta = json.loads(board.run(run)["metadata"] or "{}")
    assert (row["status"], row["consecutive_failures"]) == ("blocked", 0)
    assert meta["terminal_storage_failure"] is True


def test_a_live_bound_interpreter_still_writing_its_result_keeps_the_claim(board, monkeypatch):
    """The submitter died (timeout kill) but the bound interpreter has not recorded its verdict:
    neither the timeout nor the crash sweep may release a run whose effects are still landing."""
    import os
    tid = "t_racing"
    run = board.running(tid, admission=("started", None), claim_expires_in=900, heartbeat_age=30)
    lock = board.state(tid)["claim_lock"]
    board.event(tid, run, "worker_bound", dict(pid=os.getpid(), claim_lock=lock,
                                               started_at=kbd._process_fingerprint(os.getpid())), 1)
    board.conn.execute("UPDATE tasks SET max_runtime_seconds = 1 WHERE id = ?", (tid,))
    board.conn.commit()
    from hermes_cli import kanban_owner_recovery
    # The interpreter outlives the wait (it is this test process): the fence must still hold.
    monkeypatch.setattr(kanban_owner_recovery, "wait_for_bound_result", lambda conn, task_id: None, raising=False)
    kbd.enforce_max_runtime(board.conn, signal_fn=lambda p, s: None)
    board.tick()
    row = board.state(tid)
    assert (row["status"], row["claim_lock"], row["consecutive_failures"]) == ("running", lock, 0)


def test_ttl_reclaim_alone_ends_a_stale_submitter_on_a_storage_failure_and_keeps_the_claim(board):
    """With max-runtime and stale-heartbeat checks off, the TTL path must still end a submitter
    stuck on an unsettled receipt, and must not release the run for replay."""
    from tests.hermes_cli.test_kanban_managed_worker_loss import _absent_pid
    tid = "t_ttl_stuck"
    _storage_result(board, tid, pid=_absent_pid(base=3_980_000), expired=True, admission=("started", None))
    board.conn.execute("UPDATE tasks SET last_heartbeat_at = ? WHERE id = ?",
                       (board.state(tid)["claim_expires"] - kb.DEFAULT_CLAIM_HEARTBEAT_MAX_STALE_SECONDS - 600, tid))
    board.conn.commit()
    submitter, signals = board.state(tid)["worker_pid"], []
    assert kb.release_stale_claims(board.conn, signal_fn=lambda p, s: signals.append(p)) == 0
    assert signals == [submitter]
    row = board.state(tid)
    assert (row["status"], row["consecutive_failures"]) == ("running", 0) and row["claim_lock"]


@pytest.mark.parametrize("current_output, charged", [("", True), ("WriterMutexTimeout: waited 30s", False)])
def test_an_earlier_attempts_save_failure_in_the_log_never_excuses_a_current_card_failure(
        board, current_output, charged):
    """The per-task log spans attempts. A bound run's exact result is judged by its own output."""
    from tests.hermes_cli.test_kanban_managed_worker_loss import _absent_pid
    tid = "t_stale_log"
    run = board.running(tid, claim_expires_in=900, heartbeat_age=30, worker_lost="managed_worker_exception")
    lock = board.state(tid)["claim_lock"]
    binding = dict(pid=_absent_pid(base=3_985_000), claim_lock=lock)
    board.event(tid, run, "worker_bound", binding, 1)
    board.event(tid, run, "worker_result", dict(binding, exit_code=1, last_output=current_output), 2)
    board.conn.commit()
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("previous attempt: WriterMutexTimeout: waited 30s\n", encoding="utf-8")
    board.tick()
    meta = json.loads(board.run(run)["metadata"] or "{}")
    assert board.state(tid)["consecutive_failures"] == (1 if charged else 0)
    assert bool(meta.get("infrastructure")) is not charged


_PROVIDER_WALL = ("Provider said: HTTP 503: server_is_overloaded. "
                  "The fallback chain was exhausted; no eligible route remains.")
_OWNER_DEADLINE = ("The gateway restarted or became unavailable and the worker did not return "
                   "before the retry deadline.")


@pytest.mark.parametrize("reason, log_tail", [
    ("EOFError", _PROVIDER_WALL), ("managed_worker_failed", _OWNER_DEADLINE)])
@pytest.mark.parametrize("current_output, charged", [("", True), ("card raised ValueError", True)])
def test_an_earlier_attempts_owner_loss_in_the_log_never_excuses_an_exact_current_failure(
        board, reason, log_tail, current_output, charged):
    """Provider-wall and owner-deadline matching read the exact result's output, not the log tail."""
    from tests.hermes_cli.test_kanban_managed_worker_loss import _absent_pid
    tid = "t_stale_owner_log"
    run = board.running(tid, claim_expires_in=900, heartbeat_age=30, worker_lost=reason)
    lock = board.state(tid)["claim_lock"]
    binding = dict(pid=_absent_pid(base=3_987_000), claim_lock=lock)
    board.event(tid, run, "worker_bound", binding, 1)
    board.event(tid, run, "worker_result", dict(binding, exit_code=1, last_output=current_output), 2)
    board.conn.commit()
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"previous attempt: {log_tail}\n", encoding="utf-8")
    board.tick()
    meta = json.loads(board.run(run)["metadata"] or "{}")
    assert board.state(tid)["consecutive_failures"] == (1 if charged else 0)
    assert bool(meta.get("infrastructure")) is not charged
    assert log_tail not in json.dumps(meta)


@pytest.mark.parametrize("reason, current_output", [
    ("EOFError", _PROVIDER_WALL), ("managed_worker_failed", _OWNER_DEADLINE)])
def test_an_exact_results_own_owner_loss_output_stays_uncharged(board, reason, current_output):
    from tests.hermes_cli.test_kanban_managed_worker_loss import _absent_pid
    tid = "t_exact_owner_loss"
    run = board.running(tid, claim_expires_in=900, heartbeat_age=30, worker_lost=reason)
    lock = board.state(tid)["claim_lock"]
    binding = dict(pid=_absent_pid(base=3_989_000), claim_lock=lock)
    board.event(tid, run, "worker_bound", binding, 1)
    board.event(tid, run, "worker_result", dict(binding, exit_code=1, last_output=current_output), 2)
    board.conn.commit()
    board.tick()
    meta = json.loads(board.run(run)["metadata"] or "{}")
    assert board.state(tid)["consecutive_failures"] == 0
    assert meta.get("infrastructure") is True


def test_card_side_worker_exception_is_not_mistaken_for_a_channel_loss(board):
    """The worker's broad exception frame is deliberately not infrastructure."""
    run_id = board.running("t_card_exception", claim_expires_in=900, heartbeat_age=30,
                           worker_lost="managed_worker_exception")
    board.conn.execute("UPDATE tasks SET consecutive_failures = ? WHERE id = 't_card_exception'",
                       (kbd.DEFAULT_FAILURE_LIMIT - 1,))
    board.conn.commit()
    board.tick()
    row, run = board.state("t_card_exception"), board.run(run_id)
    assert row["status"] == "blocked"
    assert row["consecutive_failures"] == kbd.DEFAULT_FAILURE_LIMIT
    assert run["outcome"] == "crashed"
    assert "infrastructure" not in json.loads(run["metadata"] or "{}")


def test_worker_error_frame_reserves_managed_worker_failed_for_owner_link_loss():
    from agent.managed_worker import worker_error_reason
    from agent.runtime_session_store import WorkerOwnerLinkLost, WorkerPersistenceError

    assert worker_error_reason(WorkerOwnerLinkLost("owner_unavailable")) == "managed_worker_failed"
    # An owner's refusal is an answer, not a lost link: it stays a card crash.
    for refusal in ("invalid_params", "permission_denied", "stale_generation"):
        assert worker_error_reason(WorkerPersistenceError(refusal)) == "managed_worker_exception"
    assert worker_error_reason(RuntimeError("card-side failure")) == "managed_worker_exception"
    from agent.runtime_session_store import WorkerAnswerTimeout
    assert worker_error_reason(WorkerAnswerTimeout("worker.persist phase=answer timeout=20s")) == "managed_worker_failed"
    assert worker_error_reason(ConnectionResetError("a card's tool failed")) == "managed_worker_exception"
    assert worker_error_reason(ValueError("card-side")) == "managed_worker_exception"
    try:
        try:
            raise WorkerAnswerTimeout("worker.persist phase=answer timeout=20s")
        except WorkerAnswerTimeout as timeout:
            raise RuntimeError("wrapped") from timeout
    except RuntimeError as wrapped:
        assert worker_error_reason(wrapped) == "managed_worker_failed"


def test_three_cards_crashing_with_the_same_non_infrastructure_error_still_trip_as_systemic(board):
    """No ``worker_lost``: the card's own worker died the same way 3 times in a tick."""
    for n in range(3):
        board.running(f"t_same{n}", claim_expires_in=900, heartbeat_age=30, owner=False)
        _write_exit_trailer(f"t_same{n}", 1)
    result = board.tick()
    assert sorted(result.auto_blocked) == ["t_same0", "t_same1", "t_same2"]
    for n in range(3):
        row = board.state(f"t_same{n}")
        assert (row["status"], row["consecutive_failures"]) == ("blocked", 1)
        gave_up = board.conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'gave_up'", (f"t_same{n}",)).fetchone()
        assert json.loads(gave_up["payload"])["sticky"] is True


def test_a_terminal_provider_crash_still_trips_at_once(board):
    """A worker that lost its channel after exiting on a rejected credential is the card's wall:
    the provider exit outranks the channel-loss reason."""
    run_id = board.running("t_provider", claim_expires_in=900, heartbeat_age=30,
                           worker_lost="managed_worker_failed")
    _write_exit_trailer("t_provider", kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE)
    result = board.tick()
    row, run = board.state("t_provider"), board.run(run_id)
    assert result.auto_blocked == ["t_provider"]
    assert (row["status"], row["consecutive_failures"]) == ("blocked", 1)
    assert "infrastructure" not in json.loads(run["metadata"])
    gave_up = board.conn.execute(
        "SELECT payload FROM task_events WHERE task_id = 't_provider' AND kind = 'gave_up'").fetchone()
    assert json.loads(gave_up["payload"])["terminal_provider"] is True


def test_infrastructure_losses_do_not_count_toward_the_systemic_fingerprint(board):
    """2 cards crash the same way as 1 infrastructure loss: that is 2 same-error crashes, not 3."""
    error = "pid 1 exited with code 1"
    for n in range(3):
        board.running(f"t_mix{n}", claim_expires_in=900, heartbeat_age=30, owner=False)
    dead = [kbd._DeadWorker("nonzero_exit", 1, error, "crashed", {"pid": 1}),
            kbd._DeadWorker("nonzero_exit", 1, error, "crashed", {"pid": 1}),
            kbd._DeadWorker("nonzero_exit", 1, error, "crashed", {"pid": 1}, infrastructure=True)]
    tripped = kbd._account_crashes(board.conn, [(f"t_mix{n}", 1, "c", d) for n, d in enumerate(dead)])
    assert tripped == []
    assert [board.state(f"t_mix{n}")["consecutive_failures"] for n in range(3)] == [1, 1, 0]


def test_a_card_tools_own_websocket_close_stays_a_card_crash():
    """A ConnectionClosed a card raised itself (an MCP or websocket tool) is not the owner link."""
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    from agent.managed_worker import worker_error_reason

    closed = ConnectionClosedError(Close(1011, "tool server went away"), None)
    assert worker_error_reason(closed) == "managed_worker_exception"
    try:
        try:
            raise closed
        except ConnectionClosedError as exc:
            raise RuntimeError("mcp call failed") from exc
    except RuntimeError as wrapped:
        assert worker_error_reason(wrapped) == "managed_worker_exception"


def _owner_rpc(monkeypatch, tmp_path, owner):
    """A real WorkerRPC dialing a loopback owner whose handler is *owner*."""
    import threading
    from types import SimpleNamespace

    from websockets.sync.server import serve

    from agent import runtime_session_store as store
    from hermes_cli import gateway_client, gateway_runtime
    import hermes_cli.gateway_runtime_discovery as discovery

    server = serve(owner, "127.0.0.1", 0, subprotocols=["hermes-gateway-v1"])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    endpoint = SimpleNamespace(api_origin=f"http://127.0.0.1:{server.socket.getsockname()[1]}", control_home=None)
    monkeypatch.setattr(gateway_runtime, "discover_gateway_endpoint",
                        lambda home, timeout: SimpleNamespace(state="ready", endpoint=endpoint, reason_code=None))
    monkeypatch.setattr(discovery, "query_identify", lambda home, timeout: {"pid": -1})
    monkeypatch.setattr(gateway_client, "_session_ticket", lambda home, endpoint, purpose, timeout=5: "ticket")
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    return store.WorkerRPC(tmp_path), server


def test_an_owner_refusal_over_the_real_link_stays_a_card_crash(monkeypatch, tmp_path):
    import json

    from agent.managed_worker import worker_error_reason
    from agent.runtime_session_store import WorkerOwnerLinkLost, WorkerPersistenceError

    def owner(ws):
        request = json.loads(ws.recv())
        ws.send(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                            "error": {"code": -32602, "message": "invalid_params"}}))

    rpc, server = _owner_rpc(monkeypatch, tmp_path, owner)
    try:
        with pytest.raises(WorkerPersistenceError, match="invalid_params") as refused:
            rpc("worker.persist")
    finally:
        server.shutdown()
    assert not isinstance(refused.value, WorkerOwnerLinkLost)
    assert worker_error_reason(refused.value) == "managed_worker_exception"


def test_an_owner_that_drops_the_link_mid_call_is_channel_loss(monkeypatch, tmp_path):
    from agent.managed_worker import worker_error_reason
    from agent.runtime_session_store import WorkerOwnerLinkLost

    def owner(ws):
        ws.recv()
        ws.close()  # the owner goes away before answering

    rpc, server = _owner_rpc(monkeypatch, tmp_path, owner)
    try:
        with pytest.raises(WorkerOwnerLinkLost, match="owner_link_lost") as lost:
            rpc("worker.persist")
    finally:
        server.shutdown()
    assert worker_error_reason(lost.value) == "managed_worker_failed"


@pytest.mark.parametrize(
    ("raised", "reason"),
    [("link", "managed_worker_failed"), ("refusal", "managed_worker_exception")],
)
def test_a_stored_failure_keeps_its_kind_when_flush_raises_it_again(tmp_path, raised, reason):
    """flush_token_counts re-raises the journal's stored failure: a lost link stays channel loss
    and an owner refusal stays a card crash."""
    from agent.managed_worker import worker_error_reason
    from agent.runtime_session_store import RuntimeSessionStore, WorkerOwnerLinkLost, WorkerPersistenceError

    def rpc(method, **params):
        if raised == "link":
            raise WorkerOwnerLinkLost("owner_link_lost: ConnectionResetError")
        raise WorkerPersistenceError("invalid_params")

    store = RuntimeSessionStore(rpc, {"session_id": "s"}, tmp_path / "private")
    try:
        with pytest.raises(WorkerPersistenceError):
            store.append_message("s", "user", "hi")
        with pytest.raises(WorkerPersistenceError) as again:
            store.flush_token_counts()
        assert worker_error_reason(again.value) == reason
    finally:
        store._outbox_owner.close()


def test_a_local_outbox_refusal_from_the_real_store_stays_a_card_crash(tmp_path):
    """A full local outbox is the worker's own refusal, never the owner link: it must keep the
    breaker's accounting (review of #1465, run 2)."""
    from agent.managed_worker import worker_error_reason
    from agent.runtime_session_store import RuntimeSessionStore, WorkerOwnerLinkLost, WorkerPersistenceError

    def unavailable(*args, **kwargs):
        raise TimeoutError("offline")

    store = RuntimeSessionStore(unavailable, {"session_id": "s"}, tmp_path / "private", max_bytes=500)
    try:
        with pytest.raises(WorkerPersistenceError, match="outbox_full") as full:
            store.append_messages_batch("s", [{"role": "user", "content": "x" * 1000}])
        assert not isinstance(full.value, WorkerOwnerLinkLost)
        assert worker_error_reason(full.value) == "managed_worker_exception"
        with pytest.raises(WorkerPersistenceError, match="outbox_full") as again:
            store.flush_token_counts()
        assert worker_error_reason(again.value) == "managed_worker_exception"
    finally:
        store._outbox_owner.close()


# --- transient state.db save failures: infrastructure, bounded, never systemic ---------------

_SAVE_FAILURE = (
    "Hermes couldn't save this conversation: another Hermes process is holding the database")


def _crash_with_output(board, tid: str, output: str, *, code: int = 1) -> int:
    prior = board.conn.execute(
        "SELECT consecutive_failures FROM tasks WHERE id = ?", (tid,)).fetchone()
    if prior is not None:  # re-crash of a card: keep its run history and failure count
        board.conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
    run_id = board.running(tid, claim_expires_in=900, heartbeat_age=30, owner=False)
    if prior is not None:
        board.conn.execute("UPDATE tasks SET consecutive_failures = ? WHERE id = ?",
                           (prior["consecutive_failures"], tid))
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"{output}\n{KANBAN_WORKER_EXIT_TRAILER}{code}\n", encoding="utf-8")
    return run_id


def _gave_up(board, tid: str):
    row = board.conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'gave_up'", (tid,)).fetchone()
    return json.loads(row["payload"]) if row else None


def test_a_burst_of_save_failure_crashes_leaves_every_card_ready_and_uncharged(board):
    runs = {f"t_save{n}": _crash_with_output(board, f"t_save{n}", _SAVE_FAILURE) for n in range(4)}
    result = board.tick()
    assert result.auto_blocked == []
    for tid, run_id in runs.items():
        row, run = board.state(tid), board.run(run_id)
        assert (row["status"], row["consecutive_failures"]) == ("ready", 0)
        meta = json.loads(run["metadata"])
        assert meta["infrastructure"] is True and meta["storage_transient"] is True
        assert kbd.check_respawn_guard(board.conn, tid) == "infrastructure_cooldown"
        assert _gave_up(board, tid) is None


def test_a_burst_of_outbox_full_crashes_leaves_every_card_ready_and_uncharged(board):
    output = "agent.runtime_session_store.WorkerPersistenceError: outbox_full"
    runs = {f"t_outbox{n}": _crash_with_output(board, f"t_outbox{n}", output) for n in range(4)}
    result = board.tick()
    assert result.auto_blocked == []
    for tid, run_id in runs.items():
        row, run = board.state(tid), board.run(run_id)
        assert (row["status"], row["consecutive_failures"]) == ("ready", 0)
        meta = json.loads(run["metadata"])
        assert meta["infrastructure"] is True and meta["storage_transient"] is True
        assert kbd.check_respawn_guard(board.conn, tid) == "infrastructure_cooldown"
        assert _gave_up(board, tid) is None


@pytest.mark.parametrize("text", [
    "WriterMutexTimeout: waited 30s",
    "another Hermes process is holding the database",
    "Hermes couldn't save this conversation: WorkerPersistenceError: outbox_full",
    # A managed-worker exception without the save-failure explanation (worker_lost managed_worker_exception).
    "agent.runtime_session_store.WorkerPersistenceError: outbox_full",
])
def test_each_storage_marker_is_classified_transient(text):
    assert kbd._is_storage_transient(f"pid 1 exited with code 1 Worker's last output: {text!r}")
    assert not kbd._is_storage_transient("pid 1 exited with code 1")


def test_a_burst_of_other_identical_crashes_still_trips_sticky_with_reason(board):
    for n in range(3):
        _crash_with_output(board, f"t_oth{n}", "boom")
    result = board.tick()
    assert len(result.auto_blocked) == 3
    for n in range(3):
        payload = _gave_up(board, f"t_oth{n}")
        assert payload["sticky"] is True
        assert payload["reason"] == "systemic_burst"


def test_a_genuine_crash_charges_the_budget_with_retry_budget_reason(board):
    _crash_with_output(board, "t_real", "boom")
    board.tick()
    assert board.state("t_real")["consecutive_failures"] == 1
    _crash_with_output(board, "t_real", "boom")
    board.tick()
    row = board.state("t_real")
    assert (row["status"], row["consecutive_failures"]) == ("blocked", kbd.DEFAULT_FAILURE_LIMIT)
    payload = _gave_up(board, "t_real")
    assert payload["reason"] == "retry_budget" and not payload.get("sticky")


def test_a_terminal_provider_gave_up_carries_its_reason(board):
    board.running("t_prov", claim_expires_in=900, heartbeat_age=30, owner=False)
    _write_exit_trailer("t_prov", kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE)
    board.tick()
    assert _gave_up(board, "t_prov")["reason"] == "terminal_provider"


def test_save_failures_past_the_retry_cap_block_with_a_clear_reason(board):
    limit = kbd.STORAGE_TRANSIENT_RETRY_LIMIT
    for attempt in range(limit):
        _crash_with_output(board, "t_broken", _SAVE_FAILURE)
        board.tick()
        row = board.state("t_broken")
        assert (row["status"], row["consecutive_failures"]) == ("ready", 0), attempt
    # The cap is spent: the next one is charged like any crash until the budget blocks it.
    for charged in range(1, kbd.DEFAULT_FAILURE_LIMIT + 1):
        _crash_with_output(board, "t_broken", _SAVE_FAILURE)
        board.tick()
        assert board.state("t_broken")["consecutive_failures"] == charged
    row = board.state("t_broken")
    assert row["status"] == "blocked"
    payload = _gave_up(board, "t_broken")
    assert payload["reason"] == "retry_budget"
    assert f"{limit + 1} times in a row" in payload["error"]


def test_an_adoption_the_owner_could_not_store_is_an_owner_loss_before_binding(monkeypatch, tmp_path):
    """``worker.adopt`` is the worker's first owner call, before it binds to the card or builds an
    agent. An owner whose state.db write failed there answers ``storage_unavailable``: nothing of
    the card ran, so the loss is the owner's (the bounded, uncharged pre-bind retry), never a crash.
    Any other refusal of the adoption stays a card crash."""
    import json

    from agent.managed_worker import adopt_execution, worker_error_reason
    from agent.runtime_session_store import WorkerPersistenceError

    answers = iter(["storage_unavailable", "permission_denied"])

    def owner(ws):
        request = json.loads(ws.recv())
        ws.send(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                            "error": {"code": 5001, "message": next(answers)}}))

    rpc, server = _owner_rpc(monkeypatch, tmp_path, owner)
    scope = {"session_id": "s", "execution_id": "e", "generation": 1, "epoch": 3}
    try:
        with pytest.raises(WorkerPersistenceError) as unstored:
            adopt_execution(rpc, scope)
        rpc.close()
        with pytest.raises(WorkerPersistenceError) as refused:
            adopt_execution(rpc, scope)
    finally:
        server.shutdown()
    assert worker_error_reason(unstored.value) == "managed_worker_failed"
    assert worker_error_reason(refused.value) == "managed_worker_exception"


def test_a_storage_failure_after_a_boot_recovered_restart_is_parked_not_a_restart(board):
    """A turn cut short by an owner restart returns exit 1 after boot recovery noted the restart.
    When that same result carries a terminal storage failure, the park wins: the run is booked a
    crash on the infrastructure path (no charge, no owner-restart streak slot)."""
    from tests.hermes_cli.test_kanban_managed_worker_loss import _absent_pid
    tid = "t_restart_storage"
    run = _storage_result(board, tid, pid=_absent_pid(base=3_990_000))
    lock = board.state(tid)["claim_lock"]
    board.event(tid, run, "worker_lost", dict(reason="owner restarted", claim_lock=lock, run_id=run,
                                              pid=None, bound=True, restart=True), 3)
    board.conn.commit()
    board.tick()
    row, meta = board.state(tid), json.loads(board.run(run)["metadata"] or "{}")
    assert (row["status"], row["consecutive_failures"]) == ("blocked", 0)
    assert meta["terminal_storage_failure"] and meta["infrastructure"]
    assert "owner_restart" not in meta
    assert row["last_failure_error"]
