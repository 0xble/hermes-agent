"""Live subagents hold /goal deterministically.

In a fan-out run 4 of 5 /goal nudges fired 6-153 s after a turn that had said "waiting on workers,
nothing to dispatch"; each bought a status recap (19 API calls, ~$4.9). A judge WAIT branch only
lowered the odds. Now the manager itself holds the goal (no judge call, no turn counted) while the
session owes a subagent result, and the turn that delivers the last result resumes it.
"""
from unittest.mock import patch

from hermes_cli.goals import manager as goals


def _hold_home(tmp_path, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes")); (tmp_path / ".hermes").mkdir()
    goals._DB_CACHE.clear()


def test_live_subagents_hold_the_goal_until_the_last_result_is_delivered(tmp_path, monkeypatch):
    from agent.subagents import background as ad

    _hold_home(tmp_path, monkeypatch)
    mgr = goals.GoalManager(session_id="root-hold", default_max_turns=5)
    mgr.set("integrate the workers' output")
    rec = {"status": "running", "parent_session_id": "root-hold", "session_key": "", "origin_ui_session_id": ""}
    judge = patch.object(goals, "judge_goal", return_value=("continue", "more to do", False, None, False))
    with patch.object(ad, "_records", {"d1": rec}), judge as j:
        # The caller passing 0 (a surface that counted nothing) cannot defeat the hold.
        for _ in range(3):
            held = mgr.evaluate_after_turn("Waiting on workers; nothing to dispatch.", active_delegations=0)
            assert (held["should_continue"], held["verdict"], held["continuation_prompt"]) == (False, "subagents", None)
        assert j.call_count == 0 and mgr.state.turns_used == 0
        # The last unit finalizes: its result is on the parent's queue while the record still reads
        # "finalizing". The delivery turn must resume the goal, not wait for a wake already spent.
        rec["status"] = "finalizing"
        ad._records["d1"]["_result_published"] = False
        assert mgr.evaluate_after_turn("still waiting")["verdict"] == "subagents"
        ad._mark_result_published("d1")
        resumed = mgr.evaluate_after_turn("Got the last worker's result.")
        assert (resumed["should_continue"], resumed["verdict"]) == (True, "continue")
        assert j.call_count == 1 and mgr.state.turns_used == 1
    goals._DB_CACHE.clear()


def test_an_explicit_wait_still_wins_over_the_subagent_hold(tmp_path, monkeypatch):
    _hold_home(tmp_path, monkeypatch)
    mgr = goals.GoalManager(session_id="root-explicit")
    mgr.set("g")
    mgr.wait_for_seconds(600, reason="user asked")
    with patch.object(goals, "count_active_delegations", return_value=2):
        assert mgr.evaluate_after_turn("r")["verdict"] == "waiting"
    goals._DB_CACHE.clear()


def test_count_active_delegations_is_scoped_to_the_spawning_session():
    from agent.subagents import background as ad

    fake = {
        "a": {"status": "running", "parent_session_id": "root", "session_key": "", "origin_ui_session_id": ""},
        "b": {"status": "completed", "parent_session_id": "root", "session_key": "", "origin_ui_session_id": ""},
        "c": {"status": "running", "parent_session_id": "other", "session_key": "", "origin_ui_session_id": ""},
    }
    with patch.object(ad, "_records", fake):
        assert goals.count_active_delegations("root") == 1
        assert goals.count_active_delegations("other") == 1
        assert goals.count_active_delegations(None) == 0


def test_a_delegation_wait_lifts_when_a_batch_returns_not_only_when_the_timer_runs_out(tmp_path, monkeypatch):
    """Independent-review witness: results arrived with 1,199 s left on a 1,200 s WAIT and nothing
    re-judged; integration sat unfinished until the timer ran out."""
    from pathlib import Path
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes")); (tmp_path / ".hermes").mkdir()
    goals._DB_CACHE.clear()
    mgr = goals.GoalManager(session_id="root-wait")
    mgr.set("integrate the rounds")
    with patch.object(goals, "count_active_delegations", return_value=4):
        mgr.wait_for_seconds(1200, reason="4 batches running", on_delegations=4)
        assert mgr.is_waiting() is True                     # all four still live: parked
    with patch.object(goals, "count_active_delegations", return_value=3):
        assert mgr.is_waiting() is False                    # one returned: barrier is observably lifted
    assert mgr.state.waiting_until != 0.0                    # is_waiting is read-only
    assert mgr.stop_waiting() is True
    assert mgr.state.waiting_until == 0.0 and mgr.state.waiting_on_delegations == 0
    # a plain timed wait (no delegations) is unaffected by the delegation count
    mgr.wait_for_seconds(1200, reason="cooldown")
    with patch.object(goals, "count_active_delegations", return_value=0):
        assert mgr.is_waiting() is True
    goals._DB_CACHE.clear()


def test_expired_delegation_wait_still_obeys_automatic_floor_until_batch_returns(tmp_path, monkeypatch):
    """Timer expiry with unchanged live delegations must not bypass the 15-minute floor."""
    from pathlib import Path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes")); (tmp_path / ".hermes").mkdir()
    goals._DB_CACHE.clear()
    monkeypatch.setattr(goals.time, "time", lambda: 10_020.0)
    mgr = goals.GoalManager(session_id="delegation-floor")
    mgr.set("integrate the rounds")
    assert mgr.state is not None
    with patch.object(goals, "count_active_delegations", return_value=2):
        mgr.wait_for_seconds(60, reason="waiting on workers", on_delegations=2)
        mgr.state.waiting_until = 10_019.0
        mgr.state.last_automatic_continuation_at = 10_000.0
        mgr._save()
        assert mgr.lifted_barrier_prompt() is None


def test_delegation_count_drop_pierces_automatic_floor(tmp_path, monkeypatch):
    """A delegation completion remains an immediate wake even inside the floor."""
    from pathlib import Path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes")); (tmp_path / ".hermes").mkdir()
    goals._DB_CACHE.clear()
    monkeypatch.setattr(goals.time, "time", lambda: 10_020.0)
    mgr = goals.GoalManager(session_id="delegation-wake")
    mgr.set("integrate the rounds")
    assert mgr.state is not None
    with patch.object(goals, "count_active_delegations", return_value=1):
        mgr.wait_for_seconds(60, reason="waiting on workers", on_delegations=2)
        mgr.state.waiting_until = 10_019.0
        mgr.state.last_automatic_continuation_at = 10_000.0
        mgr._save()
        prompt = mgr.lifted_barrier_prompt()

    assert prompt is not None
    goals._DB_CACHE.clear()
