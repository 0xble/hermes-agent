"""Goal evaluation may commit only against the exact durable snapshot it judged."""

import pytest

from hermes_cli.goals import manager as goals
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


@pytest.mark.parametrize("timing", ["before", "gate", "judge", "shared_judge", "commit"])
@pytest.mark.parametrize("mutation", ["pause", "clear", "replace", "pause_resume"])
@pytest.mark.parametrize("verdict", ["continue", "done", "blocked", "wait"])
def test_command_mutation_wins_over_stale_evaluation(tmp_path, monkeypatch, timing, mutation, verdict):
    handle = open_persistence(profile_scope(home=tmp_path))
    monkeypatch.setattr(goals, "_get_session_db", lambda: handle)
    db = raw_holder(handle)
    manager = goals.GoalManager("session")
    manager.set("original")
    manager.add_gate("true")
    command = manager if timing == "shared_judge" else goals.GoalManager("session")
    expected = []

    def mutate():
        if mutation == "pause":
            command.pause()
        elif mutation == "clear":
            command.clear()
        elif mutation == "replace":
            command.set("replacement")
        else:
            command.pause()
            command.resume(reset_budget=False)
        expected.append(db.get_meta("goal:session"))

    def gate(_gate, *, cwd):
        if timing == "gate":
            mutate()
        return True, 0, "ok"

    def judge(*args, **kwargs):
        if timing in {"judge", "shared_judge"}:
            mutate()
        return verdict, "result", False, {"seconds": 60} if verdict == "wait" else None, False

    monkeypatch.setattr(goals, "run_gate", gate)
    monkeypatch.setattr(goals, "judge_goal", judge)
    monkeypatch.setattr(goals, "collect_goal_evidence", lambda *args, **kwargs: [])
    if timing == "before":
        mutate()
    elif timing == "commit":
        real_write = db._execute_write

        def racing_write(callback, *args, **kwargs):
            monkeypatch.setattr(db, "_execute_write", real_write)
            mutate()
            return real_write(callback, *args, **kwargs)

        monkeypatch.setattr(db, "_execute_write", racing_write)
    try:
        decision = manager.evaluate_after_turn("old answer")
        assert expected
        assert decision["should_continue"] is False
        assert decision["verdict"] == "interrupted"
        assert db.get_meta("goal:session") == expected[-1]
        assert manager.state.to_json() == goals.load_goal("session").to_json()
    finally:
        handle.close()


@pytest.mark.parametrize("failure", ["db_unavailable", "read", "write", "gate", "judge"])
def test_evaluation_failures_preserve_goal_state(tmp_path, monkeypatch, failure):
    handle = open_persistence(profile_scope(home=tmp_path))
    monkeypatch.setattr(goals, "_get_session_db", lambda: handle)
    db = raw_holder(handle)
    manager = goals.GoalManager("session")
    manager.set("original")
    if failure == "gate":
        manager.add_gate("true")
    before = db.get_meta("goal:session")
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("continue", "more", False, None, False))
    monkeypatch.setattr(goals, "collect_goal_evidence", lambda *a, **k: [])

    def fail(*args, **kwargs):
        raise OSError("disk unavailable")

    read_meta = db.get_meta
    if failure == "db_unavailable":
        monkeypatch.setattr(goals, "_get_session_db", lambda: None)
    elif failure == "read":
        monkeypatch.setattr(db, "get_meta", fail)
    elif failure == "write":
        monkeypatch.setattr(db, "_execute_write", fail)
    else:
        monkeypatch.setattr(goals, "run_gate" if failure == "gate" else "judge_goal", fail)
    try:
        if failure in {"gate", "judge"}:
            with pytest.raises(OSError, match="disk unavailable"):
                manager.evaluate_after_turn("answer")
        else:
            decision = manager.evaluate_after_turn("answer")
            assert decision["should_continue"] is False
            assert decision["verdict"] == "persistence_failed"
        assert manager.state.to_json() == before
        assert read_meta("goal:session") == before
    finally:
        handle.close()


def test_superseded_snapshot_adopts_durable_winner(tmp_path, monkeypatch):
    from copy import deepcopy
    from hermes_cli.lifecycle_snapshot import commit_and_publish_snapshot
    handle = open_persistence(profile_scope(home=tmp_path))
    monkeypatch.setattr(goals, "_get_session_db", lambda: handle)
    raw_holder(handle)
    try:
        manager = goals.GoalManager("snapshot-winner")
        staged = deepcopy(manager.set("original task"))
        winner = goals.GoalManager(manager.session_id).set("replacement task")

        def read():
            # Reentrant publication changes the memory identity while the durable
            # snapshot is being read. The durable replacement must still be adopted.
            manager._state = deepcopy(staged)
            return goals.load_goal(manager.session_id)

        assert commit_and_publish_snapshot(manager, staged, lambda: None, read) is False
        assert manager.state is not None
        assert manager.state.to_json() == winner.to_json()
    finally:
        handle.close()


def test_superseded_goal_evaluation_suppresses_stale_preserved_notice(tmp_path, monkeypatch):
    from hermes_cli.goals import manager as goals
    from hermes_cli import goals_evaluation

    handle = open_persistence(profile_scope(home=tmp_path))
    monkeypatch.setattr(goals, "_get_session_db", lambda: handle)
    raw_holder(handle)
    manager = goals.GoalManager("superseded-notice")
    manager.set("finish the task")
    monkeypatch.setattr(goals, "judge_goal", lambda *args, **kwargs: ("done", "finished", False, None, False))
    monkeypatch.setattr(goals_evaluation, "commit_and_publish_snapshot", lambda *args, **kwargs: False)
    try:
        decision = goals_evaluation.evaluate_goal_snapshot(manager, "answer")
        assert decision["message"] == ""
    finally:
        handle.close()