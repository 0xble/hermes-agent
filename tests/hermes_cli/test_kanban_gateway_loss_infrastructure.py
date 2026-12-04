"""Gateway-unavailable losses are infrastructure: uncharged, never systemic, bounded (#145022)."""
from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db_dispatch as kbd
from tests.hermes_cli.test_kanban_infrastructure_worker_loss import _crash_with_output, _gave_up

pytest_plugins = ("tests.hermes_cli.test_kanban_managed_worker_loss",)

GATEWAY_LOSS = "Kanban owner refused: the Hermes gateway restarted or became unavailable and did not return"
STORAGE_REFUSED = "Kanban owner refused: storage_unavailable"
UNKNOWN = "Kanban owner refused: Kanban execution unknown; retained by owner"


@pytest.mark.parametrize("text", [GATEWAY_LOSS, STORAGE_REFUSED])
def test_only_the_two_gateway_loss_texts_are_classified(text):
    assert kbd._is_storage_transient(f"pid 1 exited with code 1 Worker's last output: {text!r}")


def test_plain_unknown_outcome_is_not_auto_replayed():
    assert not kbd._is_storage_transient(UNKNOWN)


@pytest.mark.parametrize("text", [GATEWAY_LOSS, STORAGE_REFUSED])
def test_a_burst_of_gateway_losses_leaves_every_card_ready_and_uncharged(board, text):
    runs = {f"t_gw{n}": _crash_with_output(board, f"t_gw{n}", text) for n in range(4)}
    result = board.tick()
    assert result.auto_blocked == []
    for tid, run_id in runs.items():
        row, run = board.state(tid), board.run(run_id)
        assert (row["status"], row["consecutive_failures"]) == ("ready", 0)
        assert json.loads(run["metadata"])["infrastructure"] is True
        assert kbd.check_respawn_guard(board.conn, tid) == "infrastructure_cooldown"
        assert _gave_up(board, tid) is None


def test_a_burst_of_plain_unknown_outcomes_still_trips_sticky(board):
    for n in range(3):
        _crash_with_output(board, f"t_unk{n}", UNKNOWN)
    board.tick()
    assert all(_gave_up(board, f"t_unk{n}") for n in range(3))


@pytest.mark.parametrize('text', [GATEWAY_LOSS, STORAGE_REFUSED], ids=['gateway-unavailable', 'storage-refused'])
def test_gateway_losses_past_the_retry_cap_are_charged(board, text):
    for attempt in range(kbd.STORAGE_TRANSIENT_RETRY_LIMIT):
        _crash_with_output(board, "t_gwcap", text)
        board.tick()
        assert board.state("t_gwcap")["consecutive_failures"] == 0, attempt
    _crash_with_output(board, "t_gwcap", text)
    board.tick()
    assert board.state("t_gwcap")["consecutive_failures"] == 1
