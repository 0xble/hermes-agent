"""A messaging reply that promises a later update must leave something that will wake the agent."""
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent import turn_stop_gates
from agent.promise_stop import PROMISE_STOP_BLOCKER
from agent.turn_finalizer import _drop_verification_continuation_scaffolding
from gateway.session_context import clear_session_vars, set_session_vars

# Verbatim Everguide Slack reply that lapsed on 2026-12-03: the turn ended, nothing was scheduled.
IO_DEC3_PROMISE = (
    "I'm checking what the No-Show workflow would send Joe and the other link-less contacts, and why "
    "the 6 'success' contacts aren't in Demio. I'll post both answers here."
)


def _agent():
    return SimpleNamespace(
        platform="slack", session_id="s", _emit_interim_assistant_message=MagicMock(),
        _flush_messages_to_session_db=MagicMock(), _emit_diagnostic_status=MagicMock(),
        _interim_content_was_streamed=lambda text: False, _turn_file_mutation_paths=set(),
    )


def _turn(*tool_rounds):
    messages: list[dict] = [{"role": "user", "content": "can you check the no-show workflow for Joe?"}]
    for i, (name, args, result) in enumerate(tool_rounds):
        messages.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
        messages.append({"role": "tool", "name": name, "tool_call_id": f"c{i}", "content": json.dumps(result)})
    return messages


def _gate(agent, messages, text):
    return turn_stop_gates.apply_stop_gates(
        agent, {"role": "assistant", "content": text}, final_response=text, messages=messages,
        conversation_history=[], pending_verification_response=None,
        pending_verification_response_previewed=False,
    )


@pytest.fixture(autouse=True)
def _slack_session(monkeypatch):
    monkeypatch.setattr(turn_stop_gates, "_late_lsp_verdicts", lambda agent: None)
    monkeypatch.setattr(turn_stop_gates, "_verify_on_stop_nudge", lambda agent: None)
    monkeypatch.setattr(turn_stop_gates, "_kanban_stop_nudge", lambda agent, messages: None)
    monkeypatch.delenv("HERMES_PLATFORM", raising=False)
    from cron import jobs

    now = datetime(2026, 12, 4, 1, 0, tzinfo=UTC)
    monkeypatch.setattr(jobs, "_hermes_now", lambda: now)
    monkeypatch.setattr("hermes_cli.cron._builtin_gateway_liveness", lambda: True)
    tokens = set_session_vars(platform="slack", chat_id="C0BN2V5734G", thread_id="1733000000.000001", session_id="s")
    yield
    clear_session_vars(tokens)


def test_io_dec3_unbacked_followup_promise_is_held_then_replaced(monkeypatch):
    agent, messages = _agent(), _turn(("terminal", {}, {"output": "ok", "exit_code": 0}))
    late_lsp = MagicMock(return_value=None)
    monkeypatch.setattr(turn_stop_gates, "_late_lsp_verdicts", late_lsp)
    held = _gate(agent, messages, IO_DEC3_PROMISE)
    assert held.continue_turn and held.final_response is None
    assert held.pending_verification_response == PROMISE_STOP_BLOCKER
    assert messages[-1]["_promise_stop_synthetic"] and "not sent" in messages[-1]["content"]
    late_lsp.assert_not_called()
    agent._emit_interim_assistant_message.assert_not_called()

    retried = _gate(agent, messages, IO_DEC3_PROMISE)
    assert not retried.continue_turn and retried.final_response.endswith(PROMISE_STOP_BLOCKER)
    assert "I'm checking" in retried.final_response
    _drop_verification_continuation_scaffolding(messages)
    assert all(not row.get("_promise_stop_synthetic") for row in messages)


@pytest.mark.parametrize("handle", [
    ("loop_set", {"action": "replace"}, {"success": True, "action": "replace", "persisted": True, "state": {"status": "active"}}),
    ("loop_set", {"action": "set"}, {"success": True, "action": "set", "persisted": True, "state": {"status": "active"}}),
    ("goal_set", {"action": "set"}, {"success": True, "action": "set", "persisted": True, "state": {"status": "active"}}),
    ("goal_set", {"action": "wait"}, {"success": True, "action": "wait", "persisted": True, "state": {"status": "active"}}),
])
def test_io_dec3_promise_backed_by_a_same_turn_scheduled_wake_passes(handle):
    messages = _turn(handle)
    # Stop-gate rows aren't new human turns. A real user turn ends the handle window.
    messages.append({"role": "user", "_late_lsp_note": True, "content": "Check your edits."})
    assert not _gate(_agent(), messages, IO_DEC3_PROMISE).continue_turn
    messages.append({"role": "user", "content": "What about a different workflow?"})
    assert _gate(_agent(), messages, IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("handle", [
    ("kanban_create", {}, {"ok": True, "task_id": "t_1", "subscribed": False}),
    ("kanban_create", {}, {"ok": False, "error": "unknown assignee"}),
    ("loop_set", {"action": "status"}, {"success": True, "action": "status", "state": {"status": "active"}}),
    ("loop_set", {"action": "set"}, {"success": True, "action": "set", "persisted": False}),
    ("loop_set", {"action": "set"}, {"success": True, "persisted": True}),
    ("goal_set", {"action": "resume", "target": "hermes:default/other"}, {"success": True, "persisted": True, "state": {"status": "active"}}),
    ("goal_set", {"action": "complete"}, {"success": True, "action": "complete", "persisted": True, "state": {"status": "done"}}),
    ("goal_set", {"action": "set"}, {"success": True, "action": "set", "persisted": True, "state": {"status": "paused"}}),
])
def test_kanban_goal_loop_results_without_a_live_wake_are_not_handles(handle):
    assert _gate(_agent(), _turn(handle), IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("text", [
    "Joe's link is missing because the form never fired.",
    "I'll report the status: the form never fired.",
    "I'll share what I found: the form never fired.",
    "I'll get back the deleted rows.",
    "I'll let you know the form never fired.",
    "I'll report back what I found: the form never fired.",
    'Suggested reply: "I’ll post the answers here."',
    "I'll share the full list here:\n1. Joe\n2. Ana",
    "We'll send Joe the replay link once he's tagged.",
])
def test_ordinary_replies_are_unchanged(text):
    verdict = _gate(_agent(), _turn(), text)
    assert not verdict.continue_turn and verdict.final_response == text


@pytest.mark.parametrize("text,matched", [
    ("I'll get back to you tomorrow.", True),
    ("I'll let you know once the export finishes.", True),
    ("I'll report back when the import lands.", True),
    ("I'll follow up on your second question now: the job exited at noon.", False),
])
def test_promise_detection_distinguishes_later_commitments_from_immediate_answers(text, matched):
    from agent.promise_stop import reply_promises_followup
    assert reply_promises_followup(text) is matched


@pytest.mark.parametrize("deliver,thread,times,enabled,allowed", [
    ("origin", "1733000000.000001", 1, True, True),
    ("slack:C0BN2V5734G:1733000000.000001", "other", 1, True, True),
    ("origin", "other", 1, True, False),
    ("origin", "1733000000.000001", 2, True, False),
    ("origin", "1733000000.000001", 1, False, False),
    ("local", "1733000000.000001", 1, True, False),
])
def test_deferred_cron_requires_a_one_shot_readback_in_this_thread(monkeypatch, deliver, thread, times, enabled, allowed):
    from cron import jobs

    readback = MagicMock(return_value={
        "deliver": deliver, "origin": {"platform": "slack", "chat_id": "C0BN2V5734G", "thread_id": thread},
        "id": "j1", "schedule": {"kind": "once"}, "enabled": enabled,
        "next_run_at": "2026-12-04T01:06:00Z", "repeat": {"times": times, "completed": 0},
    })
    monkeypatch.setattr(jobs, "get_raw_job", readback)
    args = {"calls": json.dumps({"name": "cronjob_manage", "arguments": {"action": "create"}})}
    handle = ("tool_call", args, {"success": True, "job_id": "j1"})
    assert _gate(_agent(), _turn(handle), IO_DEC3_PROMISE).continue_turn is not allowed
    readback.assert_called_once_with("j1")


@pytest.mark.parametrize("callback", [
    ("delegate_task", {}, {"status": "dispatched", "mode": "background", "delegation_id": "d1"}),
    ("delegate_task", {}, {"status": "queued", "mode": "background", "delegation_id": "d2"}),
    ("delegate_task", {}, {"status": "partial", "mode": "background", "units": [{"delegation_id": "d3"}], "error": "capacity"}),
    ("cronjob_manage", {"action": "run"}, {"success": True, "job": {"execution_mode": "background", "delegation_id": "d4"}}),
    ("terminal", {}, {"session_id": "p1", "notify_on_complete": True}),
    ("kanban_create", {"title": "check"}, {"ok": True, "task_id": "t_1", "status": "running", "subscribed": True}),
])
def test_completion_alone_cannot_find_a_stall(callback, monkeypatch):
    from agent import promise_stop
    monkeypatch.setattr(promise_stop, "_cron_job_delivers_here", lambda job: job == "here")
    check = ("cronjob_manage", {"action": "create"}, {"success": True, "job_id": "here"})
    elsewhere = ("cronjob_manage", {"action": "create"}, {"success": True, "job_id": "other"})
    for rounds in [(callback,), (callback, elsewhere), (elsewhere, callback)]:
        assert _gate(_agent(), _turn(*rounds), IO_DEC3_PROMISE).continue_turn
    for rounds in [(check, callback), (callback, check)]:
        assert not _gate(_agent(), _turn(*rounds), IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("action", ["resume", "update"])
def test_reused_cron_uses_persisted_destination_not_requested_name(monkeypatch, action):
    from agent import promise_stop
    readback = MagicMock(return_value=True)
    monkeypatch.setattr(promise_stop, "_cron_job_delivers_here", readback)
    handle = ("cronjob_manage", {"action": action, "job_id": "name"},
              {"success": True, "job": {"job_id": "resolved"}})
    assert not _gate(_agent(), _turn(handle), IO_DEC3_PROMISE).continue_turn
    readback.assert_called_once_with("resolved")


@pytest.mark.parametrize("name", ["loop_set", "goal_set"])
@pytest.mark.parametrize("state", [None, {"status": "paused"}, {"status": "done"}])
def test_inactive_readback_only_invalidates_older_local_evidence(name, state):
    active = {"success": True, "persisted": True, "state": {"status": "active"}}
    start = (name, {"action": "set"}, active)
    other = ("loop_set" if name == "goal_set" else "goal_set", {"action": "set"}, active)
    read = (name, {"action": "status"}, {"success": True, "action": "status", "state": state})
    current = (name, read[1], {**read[2], "state": active["state"]})
    assert _gate(_agent(), _turn(start, read), IO_DEC3_PROMISE).continue_turn
    assert not _gate(_agent(), _turn(read, start), IO_DEC3_PROMISE).continue_turn
    assert not _gate(_agent(), _turn(other, start, read), IO_DEC3_PROMISE).continue_turn
    assert not _gate(_agent(), _turn(start, current), IO_DEC3_PROMISE).continue_turn
    assert _gate(_agent(), _turn(current), IO_DEC3_PROMISE).continue_turn
    assert not _gate(_agent(), _turn(start, (name, {**read[1], "target": "elsewhere"}, read[2])),
                     IO_DEC3_PROMISE).continue_turn


@pytest.fixture
def listed_origin(monkeypatch):
    from cron import jobs

    job = {"id": "listed", "schedule": {"kind": "once"}, "enabled": True, "deliver": "origin",
           "origin": {"platform": "slack", "chat_id": "C0BN2V5734G", "thread_id": "1733000000.000001"},
           "next_run_at": "2026-12-04T01:06:00Z", "repeat": {"times": 1, "completed": 0}}
    monkeypatch.setattr(jobs, "get_raw_job", {job["id"]: job}.get)
    check = ("cronjob_manage", {"action": "list", "job_id": job["id"]},
             {"success": True, "jobs": [{"job_id": job["id"]}]})
    return job, check


@pytest.mark.parametrize("saved", [None, "2026-12-04T00:59:59Z", "2026-12-04T01:06:00Z"])
def test_manual_run_before_claim_is_not_a_scheduled_wake(listed_origin, saved):
    from cron import extra_fire, jobs

    job, check = listed_origin
    now = jobs._hermes_now().isoformat()
    job.update(manual_run_at=now, next_run_at=now)
    job[extra_fire.RESTORE_KEY] = saved
    assert _gate(_agent(), _turn(check), IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("relay,extra,attach,blocked", [
    (False, {"cron_continuable_surface": "in_channel"}, False, True),
    (True, {"slack": {"cron_continuable_surface": "in_channel"}}, False, True),
    (False, {"cron_fresh_thread_per_run": True}, True, True),
    (False, {"cron_fresh_thread_per_run": True}, False, False),
    (False, {"cron_continuable_surface": "thread"}, True, False),
])
def test_exact_id_requires_stable_delivery_surface(monkeypatch, listed_origin, relay, extra, attach, blocked):
    from gateway.config import GatewayConfig, Platform, PlatformConfig

    job, check = listed_origin
    job["attach_to_session"] = attach
    config = GatewayConfig(platforms={Platform.RELAY if relay else Platform.SLACK:
                                      PlatformConfig(enabled=True, extra=extra)})
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: config)
    monkeypatch.setattr("gateway.relay.relay_fronted_platforms", lambda: {"slack"} if relay else set())
    assert _gate(_agent(), _turn(check), IO_DEC3_PROMISE).continue_turn is blocked


@pytest.mark.parametrize("origin_type,chat_id,blocked", [
    (None, "C0BN2V5734G", False), (None, "D1234567890", True),
    ("dm", "C0BN2V5734G", False), ("group", "D1234567890", True),
])
def test_mirrored_explicit_thread_needs_a_seed_to_flatten(monkeypatch, listed_origin, origin_type, chat_id, blocked):
    from cron.scheduler_delivery import _prepare_target_delivery, _resolve_delivery_targets
    from gateway.config import GatewayConfig, Platform, PlatformConfig

    job, check = listed_origin
    thread = job.pop("origin")["thread_id"]
    if origin_type:
        job["origin"] = {"platform": "slack", "chat_type": origin_type, "user_id": "U123",
                         "chat_id": "D9999999999" if origin_type == "dm" else "C9999999999"}
    job.update(deliver=f"slack:{chat_id}:{thread}", attach_to_session=True)
    config = GatewayConfig(platforms={Platform.SLACK: PlatformConfig(
        enabled=True, extra={"cron_continuable_surface": "in_channel"})})
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: config)
    target, = _resolve_delivery_targets(job)
    delivery = _prepare_target_delivery(
        job, target, adapters={Platform.SLACK: SimpleNamespace(supports_inchannel_continuable=True)},
        loop=SimpleNamespace(is_running=lambda: True), config=config, notify_delivery=True,
        mirror_enabled=True, mirror_text="", delivery_errors=[])
    assert delivery is not None and delivery.origin_user_id is None
    assert delivery.thread_id == (None if blocked else thread)
    tokens = set_session_vars(platform="slack", chat_id=chat_id, thread_id=thread, session_id="s")
    try:
        assert _gate(_agent(), _turn(check), IO_DEC3_PROMISE).continue_turn is blocked
    finally:
        clear_session_vars(tokens)


@pytest.mark.parametrize("claim", ["fire_claim", "run_claim"])
def test_claimed_one_shot_cannot_cover_its_own_dispatch(monkeypatch, claim):
    from cron import jobs

    pending = {"id": "backup", "schedule": {"kind": "once"}, "deliver": "origin", "enabled": True, "next_run_at": "2026-12-04T01:06:00Z",
               "origin": {"platform": "slack", "chat_id": "C0BN2V5734G", "thread_id": "1733000000.000001"},
               "repeat": {"times": 1, "completed": 0}}
    claimed = {**pending, "id": "running", claim: {"at": pending["next_run_at"], "by": "worker"}}
    monkeypatch.setattr(jobs, "get_raw_job", {"running": claimed, "backup": pending}.get)
    resume = ("cronjob_manage", {"action": "resume"}, {"success": True, "job": {"job_id": "running"}})
    run = ("cronjob_manage", {"action": "run"}, {"success": True, "job": {"job_id": "running"}})
    backup = ("cronjob_manage", {"action": "create"}, {"success": True, "job_id": "backup"})
    assert _gate(_agent(), _turn(resume, run), IO_DEC3_PROMISE).continue_turn
    assert not _gate(_agent(), _turn(backup, resume, run), IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("name,action", [("loop_set", "pause"), ("loop_set", "finish"),
                                         ("goal_set", "pause"), ("goal_set", "complete")])
def test_only_the_surviving_local_lifecycle_can_cover_a_promise(name, action):
    active = {"success": True, "persisted": True, "state": {"status": "active"}}
    start = (name, {"action": "set"}, active)
    other = ("loop_set" if name == "goal_set" else "goal_set", {"action": "set"}, active)
    end = (name, {"action": action}, {"success": True, "action": action, "status": "applied"})
    if action == "complete":
        end[2].update(persisted=True, state={"status": "done"})
    assert _gate(_agent(), _turn(start, end), IO_DEC3_PROMISE).continue_turn
    assert not _gate(_agent(), _turn(other, start, end), IO_DEC3_PROMISE).continue_turn
    assert not _gate(_agent(), _turn(start, end, start), IO_DEC3_PROMISE).continue_turn
    for ignored in [(name, end[1], {"success": False}), (name, {**end[1], "target": "elsewhere"}, end[2]),
                    (name, end[1], {"success": True, "status": "approval_requested"})]:
        assert not _gate(_agent(), _turn(start, ignored), IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("name,action", [("goal_set", "pause"), ("loop_set", "pause"), ("loop_set", "stop")])
@pytest.mark.parametrize("with_record", [True, False])
@pytest.mark.parametrize("target", ["s", "hermes:default/s", "hermes:default/elsewhere"])
def test_applied_controls_use_resolved_session_identity(name, action, with_record, target):
    active = (name, {"action": "set"}, {"success": True, "persisted": True, "state": {"status": "active"}})
    sid = target.split("/")[-1]
    result = {"success": True, "action": action, "status": "applied"}
    if with_record:
        result["record"] = {"target_session_id": sid, "requester_session_id": "s"}
    control = (name, {"action": action, "target": target}, result)
    assert _gate(_agent(), _turn(active, control), IO_DEC3_PROMISE).continue_turn is (sid == "s")


@pytest.mark.parametrize("late,override,accepted", [
    (120, None, True), (121, None, False), (180, 180, True), (181, 180, False), (None, None, False),
])
def test_listed_one_shot_must_still_be_dispatchable(monkeypatch, late, override, accepted):
    from cron import jobs

    now = jobs._hermes_now()
    backup = {"id": "backup", "deliver": "origin", "enabled": True, "next_run_at": (now + timedelta(minutes=5)).isoformat(),
              "origin": {"platform": "slack", "chat_id": "C0BN2V5734G", "thread_id": "1733000000.000001"},
              "schedule": {"kind": "once"}, "repeat": {"times": 1, "completed": 0}}
    due = (now - timedelta(seconds=late)).isoformat() if late is not None else "invalid"
    listed = {**backup, "id": "old", "next_run_at": due, "max_catch_up_lateness_seconds": override}
    monkeypatch.setattr(jobs, "get_raw_job", {"old": listed, "backup": backup}.get)
    check = ("cronjob_manage", {"action": "list", "job_id": "old"},
             {"success": True, "jobs": [{"job_id": "old"}]})
    create = ("cronjob_manage", {"action": "create"}, {"success": True, "job_id": "backup"})
    assert _gate(_agent(), _turn(check), IO_DEC3_PROMISE).continue_turn is not accepted
    assert not _gate(_agent(), _turn(create, check), IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("schedule", [
    {"kind": "cron", "expr": "0 9 * * *"}, {"kind": "interval", "minutes": 60}, {}, None,
])
def test_one_run_budget_does_not_prove_a_one_shot(monkeypatch, schedule):
    from cron import jobs

    due = (jobs._hermes_now() - timedelta(seconds=1)).isoformat()
    listed = {"id": "daily", "deliver": "origin", "enabled": True, "next_run_at": due,
              "origin": {"platform": "slack", "chat_id": "C0BN2V5734G", "thread_id": "1733000000.000001"},
              "schedule": schedule, "repeat": {"times": 1, "completed": 0}, "max_catch_up_lateness_seconds": 0}
    backup = {**listed, "id": "backup", "schedule": {"kind": "once", "run_at": due}}
    monkeypatch.setattr(jobs, "get_raw_job", {"daily": listed, "backup": backup}.get)
    check = ("cronjob_manage", {"action": "list", "job_id": "daily"},
             {"success": True, "jobs": [{"job_id": "daily"}]})
    create = ("cronjob_manage", {"action": "create"}, {"success": True, "job_id": "backup"})
    assert _gate(_agent(), _turn(check), IO_DEC3_PROMISE).continue_turn
    assert not _gate(_agent(), _turn(create, check), IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("state", ["completed", "missed", "error", "started"])
def test_consumed_or_terminal_arm_cannot_back_a_promise(monkeypatch, state):
    from cron import jobs, jobs_oneshot

    job = {"id": "once", "schedule": {"kind": "once"}, "enabled": True, "state": "scheduled",
           "next_run_at": jobs._hermes_now().isoformat(), "repeat": {"times": 1, "completed": 0},
           "deliver": "origin", "origin": {"platform": "slack", "chat_id": "C0BN2V5734G", "thread_id": "1733000000.000001"}}
    if state != "started":
        job["state"] = state
    monkeypatch.setattr(jobs, "get_raw_job", lambda job_id: job)
    monkeypatch.setattr(jobs_oneshot, "occurrence_started", lambda job, *, now: state == "started")
    check = ("cronjob_manage", {"action": "resume"}, {"success": True, "job": {"job_id": "once"}})
    assert _gate(_agent(), _turn(check), IO_DEC3_PROMISE).continue_turn


def _scheduled_check(job_id):
    return {
        "id": job_id, "schedule": {"kind": "once"}, "enabled": True, "state": "scheduled",
        "next_run_at": "2026-12-04T01:06:00Z", "repeat": {"times": 1, "completed": 0},
        "deliver": "origin", "origin": {"platform": "slack", "chat_id": "C0BN2V5734G",
                                        "thread_id": "1733000000.000001"},
    }


@pytest.mark.parametrize("marker", [{"state": "paused"}, {"paused_at": "2026-12-04T00:59:00Z"}])
def test_pause_marker_is_checked_before_display_normalization(monkeypatch, marker):
    from cron import jobs

    paused = {**_scheduled_check("paused"), **marker}
    monkeypatch.setattr(jobs, "load_jobs", lambda: [paused.copy(), _scheduled_check("backup")])
    displayed = jobs.get_job("paused")
    assert displayed is not None and displayed["state"] == "scheduled"
    assert not jobs.is_job_runnable(paused)
    check = ("cronjob_manage", {"action": "list", "job_id": "paused"},
             {"success": True, "jobs": [{"job_id": "paused"}]})
    backup = ("cronjob_manage", {"action": "create"}, {"success": True, "job_id": "backup"})
    assert _gate(_agent(), _turn(check), IO_DEC3_PROMISE).continue_turn
    assert not _gate(_agent(), _turn(backup, check), IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("action", ["create", "resume", "update", "list"])
@pytest.mark.parametrize("readiness,reported,accepted", [
    (False, True, False), (None, False, False), (None, None, True), (True, True, True), (True, False, True),
])
def test_final_scheduler_readiness_applies_across_cron_receipts(monkeypatch, action, readiness, reported, accepted):
    from cron import jobs
    from hermes_cli import cron

    monkeypatch.setattr(jobs, "load_jobs", lambda: [_scheduled_check("check")])
    monkeypatch.setattr(cron, "_builtin_gateway_liveness", lambda: readiness)
    ref = {"job_id": "check"}
    result = {"create": ref, "resume": {"job": ref}, "update": {"job": ref}, "list": {"jobs": [ref]}}[action]
    earlier = ("cronjob_manage", {"action": action, **ref}, {"success": True, **result})
    listed = ("cronjob_manage", {"action": "list", **ref},
              {"success": True, "jobs": [ref], "gateway_running": reported})
    local = ("goal_set", {"action": "set"}, {"success": True, "persisted": True, "state": {"status": "active"}})
    assert _gate(_agent(), _turn(earlier, listed), IO_DEC3_PROMISE).continue_turn is not accepted
    assert _gate(_agent(), _turn(listed, earlier), IO_DEC3_PROMISE).continue_turn is not accepted
    assert not _gate(_agent(), _turn(local, earlier, listed), IO_DEC3_PROMISE).continue_turn
    if readiness is False:
        assert _gate(_agent(), _turn(earlier), IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("provider", ["builtin", "external"])
def test_saved_job_does_not_prove_registration(monkeypatch, provider):
    from cron import jobs
    from cron.scheduler import CronSchedulerRegistrationError
    from hermes_cli import cron

    monkeypatch.setattr(cron, "_active_cron_provider_name", lambda: provider)
    monkeypatch.setattr(jobs, "load_jobs", lambda: [_scheduled_check("saved"), _scheduled_check("backup")])
    failure = CronSchedulerRegistrationError(_scheduled_check("saved"), RuntimeError()).to_dict()
    failed = ("cronjob_manage", {"action": "create"}, {"success": False, **failure})
    ref = {"job_id": "saved"}
    listed = ("cronjob_manage", {"action": "list", **ref}, {"success": True, "jobs": [ref], "gateway_running": True})
    backup = ("cronjob_manage", {"action": "create"},
              {"success": True, "job_id": "backup", "job": {"job_id": "backup", "enabled": True}})
    assert _gate(_agent(), _turn(failed, listed), IO_DEC3_PROMISE).continue_turn
    for rounds in [(backup, failed, listed), (failed, listed, backup)]:
        assert not _gate(_agent(), _turn(*rounds), IO_DEC3_PROMISE).continue_turn
    # A successful local edit only sends a best-effort notification to the provider.
    edit = ("cronjob_manage", {"action": "update", **ref}, {"success": True, "job": ref})
    assert _gate(_agent(), _turn(failed, edit, listed), IO_DEC3_PROMISE).continue_turn
    confirmed = ("cronjob_manage", edit[1], {**edit[2], "scheduler_registered": True})
    assert not _gate(_agent(), _turn(failed, confirmed, listed), IO_DEC3_PROMISE).continue_turn
    assert _gate(_agent(), _turn(confirmed, failed, listed), IO_DEC3_PROMISE).continue_turn


@pytest.mark.parametrize("action", ["list", "resume", "update"])
def test_external_trigger_requires_positive_evidence_for_current_schedule(monkeypatch, action):
    from cron import jobs
    from hermes_cli import cron

    monkeypatch.setattr(cron, "_active_cron_provider_name", lambda: "external")
    monkeypatch.setattr(jobs, "load_jobs", lambda: [_scheduled_check("check")])
    ref = {"job_id": "check"}
    view = {"jobs": [ref]} if action == "list" else {"job": ref}
    local = ("cronjob_manage", {"action": action, **ref}, {"success": True, **view})
    created = ("cronjob_manage", {"action": "create"}, {"success": True, **ref, "job": {**ref, "enabled": True}})
    paused = ("cronjob_manage", {"action": "create", "paused": True},
              {"success": True, **ref, "job": {**ref, "enabled": False}})
    assert _gate(_agent(), _turn(local), IO_DEC3_PROMISE).continue_turn
    assert _gate(_agent(), _turn(paused, local), IO_DEC3_PROMISE).continue_turn
    assert _gate(_agent(), _turn(created, local), IO_DEC3_PROMISE).continue_turn is (action != "list")


def test_local_controls_supersede_earlier_calls_in_the_same_batch():
    from agent.promise_stop import turn_has_wake_handle

    entries = [{"name": "loop_set", "arguments": {"action": action}} for action in ("set", "finish")]
    replies = [{"success": True, "persisted": True, "state": {"status": "active"}},
               {"success": True, "status": "applied", "loop_status": "finished"}]
    batch = {"results": [{"index": i, "name": "loop_set", "response": reply} for i, reply in enumerate(replies)]}
    assert not turn_has_wake_handle(_turn(("tool_call", {"calls": entries}, batch)))
    rows = _turn(*[(entry["name"], entry["arguments"], reply) for entry, reply in zip(entries, replies)])
    rows[1]["tool_calls"].extend(rows.pop(3)["tool_calls"])
    assert not turn_has_wake_handle(rows)


def test_only_explicitly_verified_existing_job_counts(monkeypatch):
    from agent import promise_stop

    readback = MagicMock(return_value=True)
    monkeypatch.setattr(promise_stop, "_cron_job_delivers_here", readback)
    listed = {"success": True, "jobs": [{"job_id": "backup"}]}
    for args in ({}, {"job_id": "missing"}):
        handle = ("cronjob_manage", {"action": "list", **args}, listed)
        assert _gate(_agent(), _turn(handle), IO_DEC3_PROMISE).continue_turn
    readback.assert_not_called()
    check = ("cronjob_manage", {"action": "list", "job_id": "backup"}, listed)
    assert not _gate(_agent(), _turn(check), IO_DEC3_PROMISE).continue_turn
    readback.assert_called_once_with("backup")
    readback.return_value = False
    assert _gate(_agent(), _turn(check), IO_DEC3_PROMISE).continue_turn


def test_failed_or_unrelated_tool_result_is_not_a_handle():
    failed = ("tool_call", {"name": "cronjob_manage", "arguments": {"action": "create"}}, {"error": "denied"})
    unrelated = ("terminal", {}, {"session_id": "p1", "output": '{"notify_on_complete":true}'})
    assert _gate(_agent(), _turn(failed, unrelated), IO_DEC3_PROMISE).continue_turn


def test_anchored_turn_ignores_an_earlier_turn_handle_behind_scaffolding_text():
    messages = _turn(("loop_set", {"action": "set"}, {"success": True, "persisted": True, "state": {"status": "active"}}))
    messages.append({"role": "user", "content": "[IMPORTANT: Background process proc_x finished. Any update?]"})
    agent = _agent()
    agent._persist_user_message_idx = len(messages) - 1
    assert _gate(agent, messages, IO_DEC3_PROMISE).continue_turn


def test_compression_reanchor_past_the_user_row_keeps_this_turns_handle():
    messages = _turn(("loop_set", {"action": "set"}, {"success": True, "persisted": True, "state": {"status": "active"}}))
    agent = _agent()
    # Mid-turn compression adopts a durable parent and re-anchors at the tail, not at a user row.
    agent._persist_user_message_idx = len(messages) - 1
    assert not _gate(agent, messages, IO_DEC3_PROMISE).continue_turn


def test_withdrawn_promise_keeps_the_real_results():
    from agent.promise_stop import withdraw_promise

    text = "Joe's form never fired, so he has no link. I'll post the Demio answer here later."
    assert withdraw_promise(text) == f"Joe's form never fired, so he has no link.\n\n{PROMISE_STOP_BLOCKER}"
    assert withdraw_promise(IO_DEC3_PROMISE).startswith("I'm checking what the No-Show workflow")
    assert withdraw_promise("I'll post both answers here.") == PROMISE_STOP_BLOCKER


def test_consumed_background_completion_is_not_a_wake(monkeypatch):
    from terminal_backends.process_registry import process_registry
    handle = ("terminal", {}, {"session_id": "proc_consumed", "notify_on_complete": True})
    monkeypatch.setattr(process_registry, "is_completion_consumed", lambda sid: sid == "proc_consumed")
    assert _gate(_agent(), _turn(handle), IO_DEC3_PROMISE).continue_turn


def test_unreadable_cron_store_takes_the_bounded_recovery_path(monkeypatch):
    from cron import jobs

    def broken(job_id):
        raise RuntimeError("Cron database corrupted and unrepairable")

    monkeypatch.setattr(jobs, "get_raw_job", broken)
    handle = ("cronjob_manage", {"action": "create"}, {"success": True, "job_id": "j1"})
    assert _gate(_agent(), _turn(handle), IO_DEC3_PROMISE).continue_turn


def test_cron_route_uses_the_scheduler_resolved_destination(monkeypatch):
    from cron import jobs, scheduler_delivery

    monkeypatch.setattr(jobs, "get_raw_job", lambda job_id: {
        "deliver": "origin", "origin": {"platform": "slack", "chat_id": "C0BN2V5734G", "thread_id": "1733000000.000001"},
        "id": job_id, "schedule": {"kind": "once"}, "enabled": True,
        "next_run_at": "2026-12-04T01:06:00Z", "repeat": {"times": 1, "completed": 0},
    })
    # Slack home-channel origins are redirected to the home thread (or top level).
    monkeypatch.setattr(scheduler_delivery, "_get_home_target_chat_id", lambda platform: "C0BN2V5734G")
    monkeypatch.setattr(scheduler_delivery, "_get_home_target_thread_id", lambda platform: None)
    handle = ("cronjob_manage", {"action": "create"}, {"success": True, "job_id": "j1"})
    assert _gate(_agent(), _turn(handle), IO_DEC3_PROMISE).continue_turn


def test_codex_app_server_reply_is_guarded(monkeypatch):
    from agent import codex_runtime

    turn = SimpleNamespace(final_text=IO_DEC3_PROMISE, interrupted=False, projected_messages=[
        {"role": "assistant", "content": IO_DEC3_PROMISE}])
    agent = _agent()
    agent._hold_stream = False
    monkeypatch.setattr("agent.turn_finalizer.apply_llm_output_transform", lambda a, text, **kw: (text, False, None))
    reply = codex_runtime._transform_codex_reply(agent, turn, "t1")
    assert reply["final_response"].endswith(PROMISE_STOP_BLOCKER)
    assert "I'm checking" in turn.projected_messages[0]["content"]
