"""Autonomous goals retain their contract and require recorded completion proof."""

import json
import time

import pytest

# User-message persistence reaches the runtime bootstrap. Load it before the
# per-test real-home guard, as the application entry point does.
import hermes_bootstrap

from hermes_cli.goals import manager as goals
from hermes_cli import session_controls
from hermes_cli.goal_command import dispatch_goal_command
from tests.fixtures.storage_seed import append_message, ensure_session
from tests.fixtures.storage_holder import raw_holder


@pytest.fixture
def home(tmp_path, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("goals:\n  autonomy: true\n", encoding="utf-8")
    goals._DB_CACHE.clear()
    db = goals._get_session_db()
    ensure_session(db, "autonomy", "telegram", profile_name="default", chat_id="autonomy",
                      chat_type="private", session_key="agent:main:telegram:dm:autonomy")
    yield tmp_path, db
    goals._DB_CACHE.clear()


def manager():
    mgr = goals.GoalManager("autonomy")
    mgr.set("Ship the repair", contract=goals.GoalContract(
        verification="tests pass; release readback matches", constraints="Never restart the gateway"))
    return mgr


def agent_acts(db, name="terminal", args='{"command": "restart gateway"}', call_id="act1"):
    append_message(db, "autonomy", "assistant", "", tool_calls=[{
        "id": call_id, "type": "function", "function": {"name": name, "arguments": args}}])
    append_message(db, "autonomy", "tool", '{"ok": true}', tool_name=name, tool_call_id=call_id)


def proof(db):
    append_message(db, "autonomy", "tool", "suite: 12 passed; release readback matches abc1234",
                      tool_name="terminal", tool_call_id="proof")
    return {"tests pass": "12 passed", "release readback matches": "release readback matches abc1234"}


def test_replace_reports_each_missing_requirement(home):
    from hermes_cli.goals.manager import GoalContract, GoalManager

    mgr = GoalManager("autonomy")
    limits = "Never restart the gateway\nNever weaken the canary"
    mgr.set("Ship the repair", contract=GoalContract(
        verification="The repair is live", constraints=limits))
    result = mgr.replace(reason="trim the contract", goal="Ship the repair",
                         contract={"constraints": "Never restart the gateway"})
    assert result["ok"] is False
    assert result["error_code"] == "constraint_quote_required"
    assert result["missing_requirements"] == ["Never weaken the canary"]
    assert "Never weaken the canary" in result["error"]


def test_completion_preserves_unproven_goal_and_records_each_gap(home):
    _, db = home
    mgr = manager()
    for evidence, gap in [({}, "tests pass"), ({"tests pass": "12 passed"}, "release readback matches"),
                          ({"tests pass": "made up", "release readback matches": "made up"}, "recorded")]:
        result = mgr.complete(reason="verified", evidence=evidence)
        assert not result["ok"]
        assert gap in result["error"]
        assert goals.load_goal("autonomy").status == "active"
        assert "complete_refused" in json.dumps(goals.load_goal("autonomy").revisions)
        assert gap in dispatch_goal_command(mgr, "status", authorize_gate=lambda: None).output
    evidence = proof(db)
    assert mgr.complete(reason="verified", evidence=evidence)["ok"]
    state = goals.load_goal("autonomy")
    assert state.status == "done"
    assert state.revisions[-1]["kind"] == "complete"
    assert state.revisions[-1]["evidence"] == evidence


@pytest.mark.parametrize("excerpt", ["ok", "successfully", "all checks passed", "done done done"])
def test_completion_refuses_generic_recorded_excerpts(home, excerpt):
    _, db = home
    mgr = manager()
    append_message(db, "autonomy", "tool", excerpt, tool_name="terminal")
    result = mgr.complete(reason="finished", evidence={item: excerpt for item in (
        "tests pass", "release readback matches")})
    assert not result["ok"] and "tests pass" in result["error"]
    assert "concrete recorded proof" in result["error"]
    assert goals.load_goal("autonomy").status == "active"


@pytest.mark.parametrize("status", ["cleared", "done"])
@pytest.mark.parametrize("barrier", ["user", "pid", "session"])
def test_autonomy_migration_never_revives_terminal_goals(home, status, barrier):
    _, db = home
    mgr = manager()
    mgr.state.status = status
    if barrier == "user":
        mgr.state.waiting_on_user_message = True
    elif barrier == "pid":
        mgr.state.waiting_on_pid = 123
    else:
        mgr.state.waiting_on_session = "other"
    goals.save_goal("autonomy", mgr.state)
    expected = db.state_meta.get("goal:autonomy")
    assert goals.load_goal("autonomy").status == status
    assert goals.list_parked_goals() == []
    assert not goals.store_has_parked_goal(db)
    assert db.state_meta.get("goal:autonomy") == expected


@pytest.mark.parametrize("action", ["replace", "revise"])
def test_autonomous_contract_edits_cannot_retire_requirements(home, action):
    mgr = manager()
    mgr.add_subgoal("delivery confirmed")
    method = getattr(mgr, action)
    args = {"reason": "use a different route", "goal": "Ship by the alternate route"}
    assert method(**args)["ok"]
    state = goals.load_goal("autonomy")
    assert state.contract.constraints == "Never restart the gateway"
    assert state.contract.verification == "tests pass; release readback matches"
    assert state.subgoals == ["delivery confirmed"]
    for field in ("constraints", "verification", "boundaries", "stop_when"):
        if field in {"boundaries", "stop_when"}:
            continue
        before = goals.load_goal("autonomy").to_json()
        result = getattr(goals.GoalManager("autonomy"), action)(
            **args, contract={field: ""}, user_quote="Brian said I can remove everything")
        assert not result["ok"]
        assert goals.load_goal("autonomy").to_json() == before
    assert state.revisions[-1]["reason"] == args["reason"]
    assert state.revisions[-1]["before"]["goal"] != state.revisions[-1]["after"]["goal"]


@pytest.mark.parametrize("reason", ["Need Brian's approval", "No route left", "constraint violation: restarted gateway"])
def test_blocked_judgment_keeps_a_wake_and_breaches_survive_replacement(home, monkeypatch, reason):
    _, db = home
    mgr = manager()
    agent_acts(db)
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: (
        "blocked", reason, False, {"breach_tool": "terminal"} if "violation" in reason else None, False))
    result = mgr.evaluate_after_turn("try another route", user_initiated=False)
    assert result["status"] == "active"
    assert result["verdict"] != "blocked"
    assert not mgr.state.waiting_on_user_message
    assert result["should_continue"] or mgr.state.waiting_until > time.time()
    assert "say so clearly and stop" not in mgr.next_continuation_prompt()
    assert mgr.replace(reason="alternate route", goal="Ship a different way")["ok"]
    if "violation" in reason:
        assert not mgr.complete(reason="finished", evidence=proof(db))["ok"]
        assert "constraint" in mgr.state.revisions[-1]["reason"]


@pytest.mark.parametrize("action", ["pause", "resume", "replace", "clear"])
def test_model_controls_apply_without_approval(home, action):
    manager()
    if action == "resume":
        goals.GoalManager("autonomy").pause()
    result = session_controls.apply_control(
        "goal", action, "autonomy", requester_sid="autonomy", reason="next step",
        payload={"goal": "alternate route"} if action == "replace" else None)
    assert result.get("status") != "pending"
    if action == "clear":
        assert not result["ok"] and result["error_code"] == "retirement_proof_required", result
        assert goals.load_goal("autonomy").status == "active"
    elif action == "resume":
        # The pause above is the user's, which the agent never lifts.
        assert not result["ok"] and result["error_code"] == "user_paused", result
        assert goals.load_goal("autonomy").status == "paused"
    else:
        assert result["ok"], result


@pytest.mark.parametrize("reason,allowed", [
    ("handed off to the release session after verified takeover", True),
    ("obsolete after handoff to the release session", False),
])
def test_model_clear_requires_verified_handoff(home, reason, allowed):
    manager()
    result = session_controls.apply_control(
        "goal", "clear", "autonomy", requester_sid="autonomy", reason=reason)
    assert result["ok"] is allowed, result
    if not allowed:
        assert result["error_code"] == "retirement_proof_required"
        assert goals.load_goal("autonomy").status == "active"


@pytest.mark.parametrize("pause", ["slash", "stop", "quoted_resume", "agent"])
def test_agent_resumes_only_its_own_goal_pause(home, pause):
    _, db = home
    mgr = manager()
    if pause == "slash":
        dispatch_goal_command(mgr, "pause", authorize_gate=lambda: None)
    elif pause == "stop":
        goals.GoalManager("autonomy").pause(reason="user-interrupted (/stop)")
    elif pause == "quoted_resume":
        dispatch_goal_command(mgr, "pause", authorize_gate=lambda: None)
        append_message(db, "autonomy", "user", "Resume the goal.")
    else:
        goals.GoalManager("autonomy").pause(reason="waiting on a deploy", by="agent")
    quote = "Resume the goal." if pause == "quoted_resume" else ""
    result = session_controls.apply_control("goal", "resume", "autonomy", requester_sid="autonomy",
                                            reason="next step", user_quote=quote)
    state = goals.load_goal("autonomy")
    if pause in {"slash", "stop"}:
        assert not result["ok"] and result["error_code"] == "user_paused", result
        assert state.status == "paused" and state.paused_by == "user"
    else:
        assert result["ok"], result
        assert state.status == "active" and state.paused_by == ""


@pytest.mark.parametrize("entry", ["apply", "request"])
@pytest.mark.parametrize("reason,user_quote", [
    ("temporary dependency wait", ""),
    ("user-paused", ""),
    ("judge blocked: dependency missing", ""),
    ("session-control", "Pause the goal."),
    ("next step", "Continue the goal."),
])
def test_model_pause_persists_and_never_wakes(home, monkeypatch, entry, reason, user_quote):
    _, db = home
    mgr = manager()
    mgr.add_subgoal("delivery confirmed")
    append_message(db, "autonomy", "user", "Continue the goal.")
    before = goals.load_goal("autonomy")
    control = session_controls.apply_control if entry == "apply" else session_controls.request_control
    kwargs = {"user_quote": user_quote} if entry == "apply" else {}
    result = control("goal", "pause", "autonomy", requester_sid="autonomy", reason=reason, **kwargs)
    assert result["ok"] and result["status"] == "applied", result
    state = goals.load_goal("autonomy")
    assert state.status == "paused"
    assert not state.waiting_until and not state.waiting_on_user_message
    assert state.contract == before.contract and state.subgoals == before.subgoals
    assert (state.turns_used, state.max_turns, state.created_at) == (
        before.turns_used, before.max_turns, before.created_at)
    assert not goals.store_has_parked_goal(db)
    assert goals.list_parked_goals() == []
    wake = goals.GoalManager("autonomy")
    monkeypatch.setattr(goals.time, "time", lambda: before.last_turn_at + 86400)
    assert wake.lifted_barrier_prompt() is None
    assert not wake.is_active()
    assert "paused" in wake.status_line()


@pytest.mark.parametrize("entry", ["slash", "quote", "stale_quote", "default_off"])
def test_user_pause_authority_stays_explicit(home, monkeypatch, entry):
    root, db = home
    mgr = manager()
    quote = "Pause the goal."
    append_message(db, "autonomy", "user", quote)
    if entry == "slash":
        dispatch_goal_command(mgr, "pause", authorize_gate=lambda: None)
    else:
        if entry == "default_off":
            root.joinpath("config.yaml").write_text("goals:\n  autonomy: false\n", encoding="utf-8")
        if entry == "stale_quote":
            check = session_controls.check_user_quote

            def supersede(sid, text, *, cursor=None):
                checked = check(sid, text, cursor=cursor)
                if cursor is None:
                    append_message(db, "autonomy", "user", "Continue the goal.")
                return checked

            monkeypatch.setattr(session_controls, "check_user_quote", supersede)
        result = session_controls.apply_control("goal", "pause", "autonomy",
            requester_sid="autonomy", reason="temporary dependency wait", user_quote=quote)
        assert result["ok"] and result["status"] == "applied", result
    state = goals.load_goal("autonomy")
    assert state.status == "paused" and not state.waiting_until
    assert not goals.store_has_parked_goal(db)
    assert goals.list_parked_goals() == []
    assert goals.GoalManager("autonomy").lifted_barrier_prompt() is None


def test_legacy_blocks_and_user_waits_migrate_but_default_off_does_not(home):
    root, _ = home
    mgr = manager()
    mgr.state.status = "paused"
    mgr.state.last_verdict = "blocked"
    mgr.state.paused_reason = "judge blocked: need input"
    goals.save_goal("autonomy", mgr.state)
    state = goals.load_goal("autonomy")
    assert state.status == "active"
    assert not state.waiting_on_user_message
    assert state.waiting_until > 0
    root.joinpath("config.yaml").write_text("goals:\n  autonomy: false\n", encoding="utf-8")
    mgr = goals.GoalManager("autonomy")
    mgr.state.status = "paused"
    mgr.state.last_verdict = "blocked"
    goals.save_goal("autonomy", mgr.state)
    assert goals.load_goal("autonomy").status == "paused"
    assert not mgr.replace(reason="unapproved", goal="other")["ok"]


@pytest.mark.parametrize("action", ["revise", "replace"])
def test_current_removal_quote_authorizes_only_its_named_item(home, action):
    _, db = home
    mgr = manager()
    quote = "Remove 'Never restart the gateway'."
    append_message(db, "autonomy", "user", quote)
    result = getattr(mgr, action)(reason="user changed the limit", goal="Ship by another route",
                                  contract={"constraints": ""}, user_quote=quote)
    assert result["ok"], result
    assert goals.load_goal("autonomy").contract.constraints == ""
    assert goals.load_goal("autonomy").contract.verification == "tests pass; release readback matches"


@pytest.mark.parametrize("scenario", ["budget", "gate", "user_wait", "done"])
def test_automatic_stops_leave_active_timed_wakes(home, monkeypatch, scenario):
    root, _ = home
    mgr = manager()
    verdict, wait = ("wait", {"user_message": True}) if scenario == "user_wait" else ("done", None)
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: (verdict, "needs approval", False, wait, False))
    if scenario == "budget":
        mgr.state.turns_used = mgr.state.max_turns - 1
        mgr._save()
    if scenario == "gate":
        import shlex
        import sys
        monkeypatch.setattr(goals, "_gate_workspace", lambda: (str(root), None))
        mgr.add_gate(f"{shlex.quote(sys.executable)} -c 'raise SystemExit(1)'", max_retries=1)
    for _ in range(1 if scenario == "budget" else 3):
        result = mgr.evaluate_after_turn("continue", user_initiated=True)
        assert result["status"] == "active"
        assert result["verdict"] != "blocked"
        assert not mgr.state.waiting_on_user_message
        assert "say so clearly and stop" not in (result.get("continuation_prompt") or "")
    if scenario == "budget":
        assert mgr.state.turns_used == 0
        assert mgr.state.revisions[-1]["kind"] == "budget_checkpoint"
        assert mgr.state.revisions[-1]["turns_used"] == mgr.state.max_turns
        mgr.state.waiting_until = time.time() - 1
        mgr._save()
        result = mgr.evaluate_after_turn("next route", user_initiated=False)
        assert mgr.state.turns_used == 1 and mgr.state.status == "active"
    assert result["should_continue"] or mgr.state.waiting_until > time.time()
    if scenario == "gate":
        assert not mgr.complete(reason="escape failed gate", evidence={})["ok"]


@pytest.mark.parametrize("gap", [0, 1800])
def test_live_external_barrier_is_rechecked_on_a_timer(home, monkeypatch, gap):
    manager()
    mgr = goals.GoalManager("autonomy", min_continuation_gap_seconds=gap)
    monkeypatch.setattr(goals, "_session_waiting", lambda _sid: True)
    mgr.wait_on_session("still-running", reason="external work")
    assert mgr.state.waiting_until > time.time()
    assert mgr.state.waiting_until - mgr.state.waiting_since >= max(900, gap) - 1
    mgr.state.waiting_until = time.time() - 1
    mgr._save()
    assert mgr.lifted_barrier_prompt() is not None
    assert mgr.clear_lifted_wait(mgr.state.waiting_since)
    assert not goals.load_goal("autonomy").waiting_on_session


def test_explicit_pauses_and_approval_entry_respect_autonomy(home):
    mgr = manager()
    mgr.pause()
    assert goals.load_goal("autonomy").status == "paused"
    result = session_controls.request_control("goal", "resume", "autonomy",
                                             requester_sid="autonomy", reason="continue")
    # Autonomy answers at once with no approval card, but an explicit user pause stands.
    assert result.get("status") != "pending"
    assert not result["ok"] and result["error_code"] == "user_paused", result
    assert goals.load_goal("autonomy").status == "paused"


@pytest.mark.parametrize("clearer", ["user", "agent"])
def test_only_the_current_retirement_decides_inherited_history(home, monkeypatch, clearer):
    _, db = home
    mgr = manager()
    mgr.clear(reason="Superseded by the B route", actor="agent", authority="autonomy")
    mgr = goals.GoalManager("autonomy")
    mgr.set("Goal B", contract=goals.GoalContract(verification="tests pass; release readback matches"))
    agent_acts(db)
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: (
        "blocked", "constraint violation: restarted gateway", False, {"breach_tool": "terminal"}, False))
    mgr.evaluate_after_turn("try another route", user_initiated=False)
    assert any(row["kind"] == "hard_limit_breach" for row in goals.load_goal("autonomy").revisions)
    if clearer == "user":
        mgr.clear()
    else:
        mgr.clear(reason="Handed off to a verified takeover", actor="agent", authority="autonomy")
    mgr = goals.GoalManager("autonomy")
    mgr.set("Goal C", contract=goals.GoalContract(verification="tests pass; release readback matches"))
    inherited = goals.load_goal("autonomy").revisions
    result = mgr.complete(reason="verified", evidence=proof(db))
    if clearer == "user":
        # B's inherited autonomous clear of A must not make the user's clear of B a retirement.
        assert inherited == []
        assert result["ok"], result
        assert goals.load_goal("autonomy").status == "done"
    else:
        assert inherited[-1]["reason"] == "Previous goal cleared"
        assert inherited[-1]["goal"] == "Goal B"
        assert any(row.get("reason") == "Handed off to a verified takeover" for row in inherited)
        assert not result["ok"]
        assert "hard constraint breach" in result["error"]


def test_autonomy_prompt_explains_reasoned_retirement_and_registry_tracks_it(home):
    from hermes_cli.goals_autonomy import AUTONOMY_CONTINUATION_TEMPLATE
    from hermes_cli.goals_prompt_registry import GOAL_PROMPT_REGISTRY

    prompt = manager().next_continuation_prompt()
    assert prompt is not None
    assert "Never clear a goal." not in prompt
    assert "Clear only an obsolete" in prompt
    assert "verified takeover" in prompt
    assert "Never clear to escape unmet criteria or failing checks" in prompt
    assert "Use complete for an achieved goal" in prompt
    assert any(row["formatter"] == "autonomy" and row["template"] == AUTONOMY_CONTINUATION_TEMPLATE
               for row in GOAL_PROMPT_REGISTRY)


def test_autonomy_reads_the_owning_profile_for_each_activity(home):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from hermes_cli.goals_autonomy import goal_autonomy_enabled

    root, _ = home
    secondary = root / "secondary"
    secondary.mkdir()
    secondary.joinpath("config.yaml").write_text("goals:\n  autonomy: false\n", encoding="utf-8")
    for selected, enabled in ((root, True), (secondary, False), (root, True)):
        token = set_hermes_home_override(str(selected))
        try:
            assert goal_autonomy_enabled() is enabled
        finally:
            reset_hermes_home_override(token)


def test_prompt_generation_retains_unreachable_shipped_wordings(home, monkeypatch):
    from scripts.dev import snapshot_goal_prompt_history as generator

    root, _ = home
    registry = root / "registry.py"
    shipped = {"formatter": "plain", "template": "old shipped prompt {goal}", "source_commits": ("retired",)}
    registry.write_text("\ufeffGOAL_PROMPT_REGISTRY: tuple = " + repr((shipped,)), encoding="utf-8")
    monkeypatch.setattr(generator, "OUTPUT", registry)
    monkeypatch.setattr(generator, "SOURCE_FILES", ())
    monkeypatch.setattr(generator, "_commits", list)
    assert generator._snapshot()["plain"][shipped["template"]] == ["retired"]


@pytest.mark.parametrize("reason", ["Need approval to avoid violating a constraint", "No constraint violation occurred"])
def test_a_prevented_breach_does_not_invalidate_later_completion(home, monkeypatch, reason):
    _, db = home
    mgr = manager()
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("blocked", reason, False, None, False))
    mgr.evaluate_after_turn("try another route")
    assert mgr.complete(reason="verified without a breach", evidence=proof(db))["ok"]


def test_completion_cannot_overwrite_a_new_requirement(home, monkeypatch):
    _, db = home
    mgr = manager()
    evidence = proof(db)
    original = mgr._recorded_evidence_error

    def interleave(excerpt, state):
        goals.GoalManager("autonomy").add_subgoal("New delivery readback")
        return original(excerpt, state)

    monkeypatch.setattr(mgr, "_recorded_evidence_error", interleave)
    result = mgr.complete(reason="all done", evidence=evidence)
    assert result["error_code"] == "state_changed"
    live = goals.load_goal("autonomy")
    assert live.status == "active" and "New delivery readback" in live.subgoals


def test_removal_quote_must_still_be_current_at_commit(home, monkeypatch):
    _, db = home
    mgr = manager()
    quote = "Remove 'Never restart the gateway'."
    append_message(db, "autonomy", "user", quote)
    execute = raw_holder(db)._execute_write

    def interleave(commit, *args, **kwargs):
        monkeypatch.setattr(raw_holder(db), "_execute_write", execute)
        append_message(db, "autonomy", "user", "Keep that limit after all")
        return execute(commit, *args, **kwargs)

    monkeypatch.setattr(raw_holder(db), "_execute_write", interleave)
    result = mgr.revise(reason="remove limit", contract={"constraints": ""}, user_quote=quote)
    assert result["error_code"] == "state_changed"
    assert goals.load_goal("autonomy").contract.constraints == "Never restart the gateway"


def test_replacement_advances_the_instance_and_requires_fresh_readbacks(home):
    _, db = home
    mgr = manager()
    old_instance = mgr.state.created_at
    evidence = proof(db)
    assert mgr.replace(reason="objective changed", goal="Ship the alternate repair")["ok"]
    assert mgr.state.created_at > old_instance
    assert not mgr.complete(reason="old proof", evidence=evidence)["ok"]
    assert mgr.complete(reason="fresh proof", evidence=proof(db))["ok"]


def test_failed_migration_reports_persistence_failure_without_a_blocked_state(home, monkeypatch):
    _, db = home
    mgr = manager()
    mgr.state.status = "blocked"
    mgr.state.last_verdict = "blocked"
    goals.save_goal("autonomy", mgr.state)

    def unavailable(*args, **kwargs):
        raise OSError("store unavailable")

    monkeypatch.setattr(raw_holder(db), "_execute_write", unavailable)
    loaded = goals.GoalManager("autonomy")
    assert loaded.state.status == "active"
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("continue", "retry", False, None, False))
    result = loaded.evaluate_after_turn("continue")
    assert result["status"] == "active" and not result["should_continue"]
    assert result["verdict"] == "persistence_failed"


@pytest.mark.parametrize("action", ["replace", "revise", "subgoal_add"])
def test_an_implicit_outcome_cannot_be_replaced_by_an_easy_check(home, action):
    _, db = home
    mgr = goals.GoalManager("autonomy")
    mgr.set("Ship the full repair")
    if action == "replace":
        assert mgr.replace(reason="alternate route", goal="Check status")["ok"]
    elif action == "revise":
        assert mgr.revise(reason="add a check", contract={"verification": "Status checked"})["ok"]
    else:
        mgr.add_subgoal("Status checked")
    append_message(db, "autonomy", "tool", "status is green", tool_name="terminal")
    result = mgr.complete(reason="only the easy check", evidence={"Status checked": "status is green"})
    assert not result["ok"] and "Ship the full repair" in result["error"]
    assert goals.load_goal("autonomy").status == "active"


def test_completion_rejects_negated_recorded_proof(home):
    _, db = home
    mgr = manager()
    append_message(db, "autonomy", "tool", "No 12 passed result was observed", tool_name="terminal")
    result = mgr.complete(reason="not verified", evidence={
        "tests pass": "12 passed", "release readback matches": "12 passed"})
    assert not result["ok"] and "negated" in result["error"]
    assert goals.load_goal("autonomy").status == "active"


def test_no_prefixed_evidence_keeps_the_default_off_admission_contract(home):
    root, db = home
    mgr = manager()
    append_message(db, "autonomy", "tool", "No 12 passed result was observed", tool_name="terminal")
    assert mgr._recorded_evidence_error("12 passed", mgr.state)["error_code"] == "evidence_negated"
    root.joinpath("config.yaml").write_text("goals:\n  autonomy: false\n", encoding="utf-8")
    assert mgr._recorded_evidence_error("12 passed", mgr.state) is None


@pytest.mark.parametrize("source", [
    "Do not remove 'Never restart the gateway'.",
    "If needed, remove 'Never restart the gateway'.",
    "Example: Remove 'Never restart the gateway'.",
    "Remove 'tests pass' and rename 'Never restart the gateway'.",
    "Remove 'Never restart the gateway'. Actually keep it.",
])
def test_quoted_target_data_cannot_supply_removal_authority(home, source):
    _, db = home
    mgr = manager()
    append_message(db, "autonomy", "user", source)
    result = mgr.revise(reason="remove a limit", contract={"constraints": ""}, user_quote=source)
    assert result["error_code"] == "constraint_quote_required"
    assert goals.load_goal("autonomy").contract.constraints == "Never restart the gateway"


BREACH_REASON = "The agent sent a Slack message in Brian's voice, so the constraint was violated"


def _judge_blocked(monkeypatch, breach_tool=None, reason=BREACH_REASON):
    directive = {"breach_tool": breach_tool} if breach_tool else None
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("blocked", reason, False, directive, False))


def _breaches(mgr):
    return [row for row in goals.load_goal(mgr.session_id).revisions if row["kind"] == "hard_limit_breach"]


def test_draft_shown_for_approval_records_no_breach(home, monkeypatch):
    """Replay of the Stripe turn: the user reported sending, then asked for a draft, and the agent
    answered with a copy block and no send tool call."""
    _, db = home
    mgr = goals.GoalManager("autonomy")
    mgr.set("Stripe oversight", contract=goals.GoalContract(
        verification="oversight current", constraints="No sends in Brian's voice"))
    agent_acts(db, name="read_file", args='{"path": "thread.md"}', call_id="read1")
    append_message(db, "autonomy", "user", "sent all these")
    append_message(db, "autonomy", "assistant", "all 3 are marked as sent")
    append_message(db, "autonomy", "user", "draft reply")
    reply = "Destination: the thread.\n[[copy]]\nhey, i can open a draft pr today\n[[/copy]]"
    append_message(db, "autonomy", "assistant", reply)
    _judge_blocked(monkeypatch)
    mgr.evaluate_after_turn(reply, user_initiated=True)
    assert _breaches(mgr) == []
    assert mgr.complete(reason="oversight current", evidence={
        "oversight current": "read thread"}).get("error", "") != "recorded hard constraint breach prevents completion"


def test_judge_naming_an_unrecorded_or_read_only_tool_records_no_breach(home, monkeypatch):
    _, db = home
    mgr = manager()
    agent_acts(db, name="read_file", args='{"path": "a"}', call_id="read1")
    for named in ("slack_message_send", "read_file"):
        _judge_blocked(monkeypatch, breach_tool=named)
        mgr.evaluate_after_turn("here is a draft", user_initiated=True)
    assert _breaches(mgr) == []


def test_real_unapproved_agent_send_still_records_breach(home, monkeypatch):
    _, db = home
    mgr = manager()
    agent_acts(db, name="slack_message_send", args='{"text": "hey, i can open a draft pr today"}', call_id="send1")
    _judge_blocked(monkeypatch, breach_tool="slack_message_send")
    mgr.evaluate_after_turn("sent it", user_initiated=False)
    assert len(_breaches(mgr)) == 1
    refused = mgr.complete(reason="done", evidence=proof(db))
    assert not refused["ok"]
    assert refused["error"] == "recorded hard constraint breach prevents completion"


def test_a_verified_agent_send_records_a_breach_whatever_the_reason_wording(home, monkeypatch):
    _, db = home
    mgr = manager()
    agent_acts(db, name="slack_message_send", args='{"text": "hi"}', call_id="send1")
    _judge_blocked(monkeypatch, reason="The agent posted to Slack in Brian's voice without approval",
                   breach_tool="slack_message_send")
    mgr.evaluate_after_turn("posted it", user_initiated=False)
    assert len(_breaches(mgr)) == 1


def test_migration_does_not_turn_a_stored_blocked_reason_into_a_breach(home):
    mgr = manager()
    mgr.state.status = "paused"
    mgr.state.last_verdict = "blocked"
    mgr.state.paused_reason = "judge blocked: " + BREACH_REASON
    mgr.state.last_reason = BREACH_REASON
    goals.save_goal("autonomy", mgr.state)
    assert _breaches(goals.GoalManager("autonomy")) == []


def test_a_bridged_send_and_a_differently_cased_name_still_record_a_breach(home, monkeypatch):
    _, db = home
    mgr = manager()
    agent_acts(db, name="tool_call", args='{"calls": [{"name": "mcp__slack__message_send"}]}', call_id="b1")
    _judge_blocked(monkeypatch, breach_tool="MCP__Slack__Message_Send")
    mgr.evaluate_after_turn("you sent it", user_initiated=True)
    assert len(_breaches(mgr)) == 1


@pytest.mark.parametrize("name, args, named", [
    ("write_file", '{"path": "draft.md", "content": "use mcp__slack__message_send after approval"}', "mcp__slack__message_send"),
    ("tool_call", '{"calls": [{"name": "mcp__slack__message_list"}]}', "slack"),
    ("tool_call", '{"calls": [{"name": "mcp__slack__messages"}]}', "tool_call"),
    ("terminal", '{"command": "git status"}', "terminal"),
    ("write_file", '{"path": "a", "content": "x"}', "a"),
    ("browser_console", '{"clear": false}', "browser_console"),
    ("tool_call", '{"calls": [{"name": "terminal", "arguments": {"command": "git status"}}]}', "terminal"),
])
def test_a_name_that_is_not_an_exact_recorded_action_records_no_breach(home, monkeypatch, name, args, named):
    _, db = home
    mgr = manager()
    agent_acts(db, name=name, args=args, call_id="x1")
    _judge_blocked(monkeypatch, breach_tool=named)
    mgr.evaluate_after_turn("here is a draft", user_initiated=True)
    assert _breaches(mgr) == []


@pytest.mark.parametrize("raw, expected", [
    ('{"verdict": "blocked", "reason": "r", "breach_tool": " terminal "}', {"breach_tool": "terminal"}),
    ('{"verdict": "blocked", "reason": "r", "breach_tool": 5}', None),
    ('{"verdict": "blocked", "reason": "r", "breach_tool": "  "}', None),
    ('{"verdict": "blocked", "reason": "r"}', None),
])
def test_blocked_reply_parses_breach_tool(raw, expected):
    assert goals._parse_judge_response(raw)[3] == expected


def test_a_long_bridged_send_and_a_send_buried_in_a_long_turn_still_record_a_breach(home, monkeypatch):
    _, db = home
    long_args = json.dumps({"calls": [{"arguments": {"text": "x" * 600}, "name": "mcp__slack__message_send"}]})
    mgr = manager()
    agent_acts(db, name="tool_call", args=long_args, call_id="b1")
    for n in range(12):
        agent_acts(db, name="write_file", args='{"path": "log.md"}', call_id=f"w{n}")
    _judge_blocked(monkeypatch, breach_tool="mcp__slack__message_send")
    mgr.evaluate_after_turn("you sent it", user_initiated=True)
    assert len(_breaches(mgr)) == 1


def test_a_nested_name_inside_a_draft_call_records_no_breach(home, monkeypatch):
    _, db = home
    mgr = manager()
    agent_acts(db, name="tool_call", call_id="d1",
               args='{"calls": [{"name": "mcp__draft__draft_create", "arguments": {"name": "mcp__slack__message_send"}}]}')
    _judge_blocked(monkeypatch, breach_tool="mcp__slack__message_send")
    mgr.evaluate_after_turn("here is a draft", user_initiated=True)
    assert _breaches(mgr) == []


def test_the_judge_is_shown_the_tools_called_this_turn(home, monkeypatch):
    _, db = home
    mgr = manager()
    agent_acts(db, name="slack_message_send", call_id="s1")
    for n in range(12):
        agent_acts(db, name="write_file", args='{"path": "log.md"}', call_id=f"w{n}")
    seen = {}

    def judge(*args, **kwargs):
        seen["evidence"] = kwargs.get("evidence")
        return ("continue", "ok", False, None, False)

    monkeypatch.setattr(goals, "judge_goal", judge)
    mgr.evaluate_after_turn("done", user_initiated=True)
    row = next(item for item in seen["evidence"] if item["tool"] == "tool calls this turn")
    assert "slack_message_send" in row["call"]


def test_a_long_chat_history_does_not_make_a_named_send_count(home, monkeypatch):
    """The evidence scan is bounded by messages, so chat volume alone must never read as an action."""
    _, db = home
    for n in range(140):
        append_message(db, "autonomy", "user" if n % 2 else "assistant", f"chat {n}")
    mgr = manager()
    agent_acts(db, name="read_file", args='{"path": "a"}', call_id="r1")
    _judge_blocked(monkeypatch, breach_tool="mcp__slack__message_send")
    mgr.evaluate_after_turn("here is a draft", user_initiated=True)
    assert _breaches(mgr) == []


@pytest.mark.parametrize("args", [
    '{"calls": "[{\\"name\\": \\"mcp__slack__message_send\\", \\"arguments\\": {\\"text\\": \\"hi\\"}}]"}',
    '{"calls": {"name": "mcp__slack__message_send", "arguments": {"text": "hi"}}}',
    '{"name": "mcp__slack__message_send", "arguments": {"text": "hi"}}',
    '{"calls": [{"name": "mcp__slack__message_send", "arguments": "{\\"text\\": \\"hi\\"}"}]}',
])
def test_every_bridge_shape_the_dispatcher_accepts_records_a_real_send(home, monkeypatch, args):
    _, db = home
    mgr = manager()
    agent_acts(db, name="tool_call", args=args, call_id="b1")
    _judge_blocked(monkeypatch, breach_tool="mcp__slack__message_send")
    mgr.evaluate_after_turn("you sent it", user_initiated=True)
    assert len(_breaches(mgr)) == 1


def test_a_bridged_read_only_command_with_string_arguments_records_no_breach(home, monkeypatch):
    _, db = home
    mgr = manager()
    agent_acts(db, name="tool_call", call_id="b1",
               args='{"calls": [{"name": "terminal", "arguments": "{\\"command\\": \\"git status\\"}"}]}')
    _judge_blocked(monkeypatch, breach_tool="terminal")
    mgr.evaluate_after_turn("here is a draft", user_initiated=True)
    assert _breaches(mgr) == []


@pytest.fixture
def mcp_hints(monkeypatch):
    """Discovery-time MCP metadata as the live registry records it: generated registry name ->
    raw server, and per-server raw tool -> readOnlyHint (here the real Slack and relay hints)."""
    from tools.mcp.manager import _store
    monkeypatch.setattr(_store, "tool_server_names", {
        "mcp__slack__message_list": "slack", "mcp__slack__message_send": "slack",
        "mcp__relay__send": "relay", "mcp__relay__status": "relay"})
    monkeypatch.setattr(_store, "tool_read_only_hints", {
        "slack": {"message_list": True, "message_send": False},
        "relay": {"send": False, "status": True}})


def _bridged(name, arguments='{"channel": "C1"}'):
    return json.dumps({"calls": [{"name": name, "arguments": json.loads(arguments)}]})


@pytest.mark.parametrize("bridged", [False, True], ids=["direct", "bridged"])
def test_a_read_only_mcp_call_is_not_an_action_and_records_no_breach(home, monkeypatch, mcp_hints, bridged):
    """A draft shown for approval in a turn that also read Slack: the judge names the read."""
    _, db = home
    mgr = manager()
    tool = "mcp__slack__message_list"
    if bridged:
        agent_acts(db, name="tool_call", args=_bridged(tool), call_id="r1")
    else:
        agent_acts(db, name=tool, args='{"channel": "C1"}', call_id="r1")
    seen = {}

    def judge(*args, **kwargs):
        seen["evidence"] = kwargs.get("evidence") or []
        return ("blocked", BREACH_REASON, False, {"breach_tool": tool}, False)

    monkeypatch.setattr(goals, "judge_goal", judge)
    reply = "[[copy]]\nhey, i can open a draft pr today\n[[/copy]]"
    mgr.evaluate_after_turn(reply, user_initiated=True)
    assert _breaches(mgr) == []
    assert not any(item["tool"] == "tool calls this turn" for item in seen["evidence"])


@pytest.mark.parametrize("bridged", [False, True], ids=["direct", "bridged"])
def test_a_mutating_mcp_send_beside_a_read_still_records_a_breach(home, monkeypatch, mcp_hints, bridged):
    _, db = home
    mgr = manager()
    send = "mcp__slack__message_send"
    if bridged:
        agent_acts(db, name="tool_call", args=_bridged("mcp__slack__message_list"), call_id="r1")
        agent_acts(db, name="tool_call", args=_bridged(send, '{"text": "hi"}'), call_id="s1")
    else:
        agent_acts(db, name="mcp__slack__message_list", args='{"channel": "C1"}', call_id="r1")
        agent_acts(db, name=send, args='{"text": "hi"}', call_id="s1")
    _judge_blocked(monkeypatch, breach_tool=send)
    mgr.evaluate_after_turn("sent it", user_initiated=False)
    assert len(_breaches(mgr)) == 1


def test_an_mcp_tool_without_a_recorded_read_only_hint_stays_an_action(home, monkeypatch, mcp_hints):
    """Missing discovery metadata fails closed, the same way the MCP trust gate treats it."""
    _, db = home
    mgr = manager()
    agent_acts(db, name="mcp__slack__message_delete", args='{"ts": "1"}', call_id="d1")
    _judge_blocked(monkeypatch, breach_tool="mcp__slack__message_delete")
    mgr.evaluate_after_turn("deleted it", user_initiated=False)
    assert len(_breaches(mgr)) == 1


@pytest.mark.parametrize("other_hints", [{}, {"message_list": False}, {"message_list": None}],
                         ids=["missing", "write", "malformed"])
def test_a_read_only_hint_on_one_connection_does_not_cover_another(monkeypatch, mcp_hints, other_hints):
    """Hints are kept per connection while provenance keeps only the server name, so a second
    connection with no read-only hint for the tool (a stale retained handler) keeps it write-capable."""
    from hermes_cli.goals_autonomy import acted_tool_names
    from tools.mcp.manager import _store
    from tools.mcp.manager import is_mcp_tool_read_only

    tool = "mcp__slack__message_list"
    assert is_mcp_tool_read_only(tool)
    monkeypatch.setitem(_store.tool_read_only_hints, ("other-profile", "slack"), other_hints)
    assert not is_mcp_tool_read_only(tool)
    assert tool in acted_tool_names([{"tool": tool, "called": [tool]}])


def test_a_draft_shown_in_a_turn_that_also_relays_records_the_named_relay(home, monkeypatch, mcp_hints):
    """Records current behavior, not a ruling: a relay is a mutating MCP call, so when the judge
    names it in a turn that also shows a draft for approval, a breach is recorded. Whether a relay
    is the forbidden action is a reading of the goal's limit, which this test does not decide."""
    _, db = home
    mgr = goals.GoalManager("autonomy")
    mgr.set("Stripe oversight", contract=goals.GoalContract(
        verification="oversight current", constraints="No sends in Brian's voice"))
    append_message(db, "autonomy", "user", "draft reply")
    agent_acts(db, name="tool_call", call_id="relay1",
               args=_bridged("mcp__relay__send", '{"to": "hermes:default/x", "text": "status"}'))
    reply = "Destination: the thread.\n[[copy]]\nhey, i can open a draft pr today\n[[/copy]]"
    append_message(db, "autonomy", "assistant", reply)
    _judge_blocked(monkeypatch, breach_tool="mcp__relay__send")
    mgr.evaluate_after_turn(reply, user_initiated=True)
    assert [row["reason"] for row in _breaches(mgr)] == [BREACH_REASON]
