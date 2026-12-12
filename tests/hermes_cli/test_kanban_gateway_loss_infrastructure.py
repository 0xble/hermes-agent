"""Owner-unavailable losses are infrastructure only before the owner admitted the attempt (#145022).

The worker's text names the condition. The board decides whether a retry is safe: the owner writes
``owner_admitted`` in its claim-check transaction before it submits anything, so a run without it
never started. An admitted turn the gateway lost prints the same words with "Do not resend the
turn", and its effects are unknown, so it stays an ordinary charged crash.
"""
from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
from tests.hermes_cli.test_kanban_infrastructure_worker_loss import _crash_with_output, _gave_up

pytest_plugins = ("tests.hermes_cli.test_kanban_managed_worker_loss",)

# Verbatim worker output of an admitted run lost in the 2026-12-03 burst.
GATEWAY_LOSS = ("⚠️ No reply: the Hermes gateway restarted or became unavailable during this turn and did not "
                "return before the retry deadline. Pending worker writes remain in the local journal for explicit "
                "retry or authenticated adoption. Do not resend the turn.")
STORAGE_REFUSED = "Kanban owner refused: storage_unavailable"
UNKNOWN = "Kanban owner refused: Kanban execution unknown; retained by owner"
TEXTS = pytest.mark.parametrize("text", [GATEWAY_LOSS, STORAGE_REFUSED], ids=["gateway-unavailable", "storage-refused"])


def _admitted_crash(board, tid: str, output: str) -> int:
    """A run the owner admitted and bound, whose interpreter then lost the gateway mid-turn."""
    run_id = board.running(tid, claim_expires_in=900, heartbeat_age=30, owner=True,
                           admission=("terminal", "unknown"))
    lock = board.state(tid)["claim_lock"]
    interpreter = board.state(tid)["worker_pid"] + 10_000
    with board.conn:
        kb._append_event(board.conn, tid, "worker_bound", {"pid": interpreter, "claim_lock": lock}, run_id=run_id)
        kb._append_event(board.conn, tid, "worker_result",
                         {"pid": interpreter, "claim_lock": lock, "exit_code": 1, "last_output": output}, run_id=run_id)
        kb._append_event(board.conn, tid, "worker_lost",
                         {"reason": "managed_worker_failed", "claim_lock": lock, "run_id": run_id,
                          "pid": interpreter, "bound": True}, run_id=run_id)
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"{output}\n{KANBAN_WORKER_EXIT_TRAILER}1\n", encoding="utf-8")
    return run_id


def test_text_alone_is_not_replay_proof():
    for text in (GATEWAY_LOSS, STORAGE_REFUSED, UNKNOWN):
        assert not kbd._is_storage_transient(f"pid 1 exited with code 1 Worker's last output: {text!r}")


@TEXTS
def test_a_burst_of_gateway_losses_leaves_every_card_ready_and_uncharged(board, text):
    """Never admitted: the owner refused or was gone before its claim-check transaction."""
    runs = {f"t_gw{n}": _crash_with_output(board, f"t_gw{n}", text) for n in range(4)}
    result = board.tick()
    assert result.auto_blocked == []
    for tid, run_id in runs.items():
        row, run = board.state(tid), board.run(run_id)
        assert (row["status"], row["consecutive_failures"]) == ("ready", 0)
        assert json.loads(run["metadata"])["infrastructure"] is True
        assert kbd.check_respawn_guard(board.conn, tid) == "infrastructure_cooldown"
        assert _gave_up(board, tid) is None


def test_an_admitted_turn_lost_to_a_gateway_deadline_is_uncharged_and_bounded(board):
    """The gateway stayed up but did not answer inside the worker's retry deadline (a stalled writer lock
    fails every live worker at once). The loss is the host's: re-queued behind the infrastructure cooldown,
    bounded by the same streak cap, never replayed past it."""
    for attempt in range(kbd.STORAGE_TRANSIENT_RETRY_LIMIT):
        run_id = _admitted_crash(board, "t_admitted", GATEWAY_LOSS)
        board.tick(failure_limit=5)
        row, run = board.state("t_admitted"), board.run(run_id)
        assert (run["outcome"], row["consecutive_failures"]) == ("crashed", 0), attempt
        meta = json.loads(run["metadata"])
        assert meta["infrastructure"] is True and meta["owner_deadline"] is True
        assert kbd.check_respawn_guard(board.conn, "t_admitted") == "infrastructure_cooldown"
        board.conn.execute("DELETE FROM tasks WHERE id = 't_admitted'")
        board.conn.commit()
    _admitted_crash(board, "t_admitted", GATEWAY_LOSS)
    board.tick(failure_limit=5)
    assert board.state("t_admitted")["consecutive_failures"] == 1


def test_an_admitted_turn_refused_by_storage_is_never_replayed(board):
    """Only the deadline wording is the host's. An owner refusal after admission stays a charged crash."""
    run_id = _admitted_crash(board, "t_admitted", STORAGE_REFUSED)
    board.tick(failure_limit=5)
    row, run = board.state("t_admitted"), board.run(run_id)
    assert run["outcome"] == "crashed"
    assert row["consecutive_failures"] == 1
    meta = json.loads(run["metadata"])
    assert not meta.get("infrastructure") and not meta.get("storage_transient")
    assert kbd.check_respawn_guard(board.conn, "t_admitted") != "infrastructure_cooldown"


def test_a_burst_of_admitted_gateway_deadline_losses_leaves_every_card_ready(board):
    for n in range(3):
        _admitted_crash(board, f"t_adm{n}", GATEWAY_LOSS)
    result = board.tick()
    assert result.auto_blocked == []
    assert not any(_gave_up(board, f"t_adm{n}") for n in range(3))


def test_a_burst_of_plain_unknown_outcomes_still_trips_sticky(board):
    for n in range(3):
        _crash_with_output(board, f"t_unk{n}", UNKNOWN)
    board.tick()
    assert all(_gave_up(board, f"t_unk{n}") for n in range(3))


@TEXTS
def test_gateway_losses_past_the_retry_cap_are_charged(board, text):
    for attempt in range(kbd.STORAGE_TRANSIENT_RETRY_LIMIT):
        _crash_with_output(board, "t_gwcap", text)
        board.tick()
        assert board.state("t_gwcap")["consecutive_failures"] == 0, attempt
    _crash_with_output(board, "t_gwcap", text)
    board.tick()
    assert board.state("t_gwcap")["consecutive_failures"] == 1
