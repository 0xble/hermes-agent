"""One failed background child gets one recovery: a promised automatic resume owns it, not the retry notice."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from agent.subagents import background as ad
from tools import delegation_resume as dr


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(ad, "_db_path", lambda: tmp_path / "state.db")
    ad._reset_for_tests()
    monkeypatch.setattr("agent.subagents.auto_resume.enabled", lambda: True)
    yield
    ad._reset_for_tests()


def _failed_unit(did, entry, *, is_batch):
    now = time.time()
    ad._persist_dispatch({
        "delegation_id": did, "goal": "g", "goals": ["g"], "is_batch": is_batch, "context": "c", "toolsets": None,
        "role": "leaf", "model": "m", "session_key": "agent:main:telegram:dm:1", "origin_ui_session_id": "",
        "origin_session_id": "", "parent_session_id": "sess-owner", "dispatched_at": now - 600})
    result = {"results": [entry], "error": None} if is_batch else dict(entry)
    event = {"type": "async_delegation", "delegation_id": did, "status": "error", "error": None}
    with ad._DB_LOCK, ad._transaction() as conn:
        conn.execute("UPDATE async_delegations SET state='error', completed_at=?, updated_at=?, event_json=?, "
                     "result_json=?, delivery_state='delivered' WHERE delegation_id=?",
                     (now, now, json.dumps(event), json.dumps(result), did))
    return now


def _timeout(**extra):
    return {"task_index": 0, "status": "failed", "failure_reason": "timeout", "subagent_id": "sa-0-aaaa1111",
            "error": "provider timed out on any of 4 attempts", **extra}


PROMISE = {"at": time.time() + 5, "attempt": 1, "gives_up_at": time.time() + 3600}


def _resumable_child(did, sid, *, live=None, state="resumable"):
    from agent.subagents.resumable import _upsert, _write
    record = {
        "subagent_id": sid,
        "delegation_id": live or did,
        "unit_id": live or did,
        "prior_unit_ids": [did] if live else [],
        "owners": ["sess-owner"],
        "run_origin": "auto" if live else "spawn",
        "auto_promised": state == "resumable",
    }
    assert _write(ad._db_path(), lambda ledger: _upsert(
        ledger, sid, record, state=state, pinned=True, expires_at=time.time() + 3600, expected=None))


def _resume(did):
    from agent.subagents.registry import _handle_resume_action
    parent = SimpleNamespace(session_id="sess-owner", _session_db=None)
    return json.loads(_handle_resume_action(did, parent))


@pytest.mark.parametrize("is_batch", [True, False])
def test_promised_auto_resume_suppresses_retry_notice(is_batch):
    now = _failed_unit("deleg_promised", _timeout(auto_resume=PROMISE), is_batch=is_batch)
    assert dr.schedule_retry("deleg_promised", now=now) is None
    assert dr.retry_status("deleg_promised")["retry_state"] == dr.RETRY_NONE


@pytest.mark.parametrize("is_batch", [True, False])
def test_unpromised_failure_still_retries(is_batch):
    now = _failed_unit("deleg_plain", _timeout(), is_batch=is_batch)
    plan = dr.schedule_retry("deleg_plain", now=now)
    assert plan["retry_state"] == dr.RETRY_SCHEDULED


@pytest.mark.parametrize("is_batch", [True, False])
def test_a_lapsed_promise_is_still_owned_by_the_scheduler(is_batch):
    # Past its deadline the scheduler delivers the one give-up failure itself; a retry notice would double it.
    lapsed = {"at": time.time() - 60, "attempt": 1, "gives_up_at": time.time() - 1}
    now = _failed_unit("deleg_lapsed", _timeout(auto_resume=lapsed), is_batch=is_batch)
    assert dr.schedule_retry("deleg_lapsed", now=now) is None
    assert dr.retry_status("deleg_lapsed")["retry_state"] == dr.RETRY_NONE


def test_auto_resume_turned_off_after_the_stop_is_still_owned_by_the_scheduler():
    import agent.subagents.auto_resume as ar
    now = _failed_unit("deleg_off", _timeout(auto_resume=PROMISE), is_batch=False)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ar, "enabled", lambda: False)  # the next tick gives up with its one report
        assert dr.schedule_retry("deleg_off", now=now) is None


@pytest.mark.parametrize("marker", [{"waiting_to_resume": ["sa-0-aaaa1111"]}, {"unstarted_auto": True}])
def test_every_scheduler_owned_marker_suppresses_the_retry_notice(marker):
    now = _failed_unit("deleg_marker", _timeout(**marker), is_batch=False)
    assert dr.schedule_retry("deleg_marker", now=now) is None


def test_a_mixed_unit_with_an_unpromised_failure_still_retries():
    now = _failed_unit("deleg_mixed", _timeout(auto_resume=PROMISE), is_batch=True)
    with ad._DB_LOCK, ad._transaction() as conn:
        raw = conn.execute("SELECT result_json FROM async_delegations WHERE delegation_id='deleg_mixed'").fetchone()[0]
        body = json.loads(raw)
        body["results"].append({**_timeout(), "task_index": 1, "subagent_id": "sa-1-bbbb2222"})
        conn.execute("UPDATE async_delegations SET result_json=? WHERE delegation_id='deleg_mixed'", (json.dumps(body),))
    assert dr.schedule_retry("deleg_mixed", now=now)["retry_state"] == dr.RETRY_SCHEDULED


def test_resume_of_a_mixed_unit_claims_the_unpromised_sibling_before_naming_the_live_child():
    now = time.time()
    ad._persist_dispatch({
        "delegation_id": "deleg_mixed", "goal": "g0", "goals": ["g0", "g1", "g2"], "is_batch": True,
        "context": "c", "toolsets": None, "role": "leaf", "model": "m",
        "session_key": "agent:main:telegram:dm:1", "origin_ui_session_id": "", "origin_session_id": "",
        "parent_session_id": "sess-owner", "dispatched_at": now - 600})
    results = [{"task_index": 0, "status": "completed", "summary": "done", "subagent_id": "sa-0-done0000"},
               {**_timeout(auto_resume=PROMISE), "task_index": 1, "subagent_id": "sa-1-aaaa1111"}]
    with ad._DB_LOCK, ad._transaction() as conn:
        conn.execute("UPDATE async_delegations SET state='interrupted', completed_at=?, updated_at=?, event_json='{}', "
                     "result_json=?, delivery_state='delivered' WHERE delegation_id='deleg_mixed'",
                     (now, now, json.dumps({"results": results, "error": None})))
    _resumable_child("deleg_mixed", "sa-1-aaaa1111")
    plan = dr.schedule_retry("deleg_mixed", now=now)
    assert plan["retry_state"] == dr.RETRY_SCHEDULED, plan

    out = _resume("deleg_mixed")

    assert out["status"] == "retry_claimed", out
    assert [task["goal"] for task in out["tasks"]] == ["g2"], out
    assert [child["subagent_id"] for child in out["resumed_children"]] == ["sa-1-aaaa1111"], out


def test_resume_of_a_shared_old_unit_lists_every_live_resumed_child():
    _resumable_child("deleg_shared", "sa-0-aaaa1111", live="deleg_live_0", state="running")
    _resumable_child("deleg_shared", "sa-1-bbbb2222", live="deleg_live_1", state="running")

    out = _resume("deleg_shared")

    assert out["status"] == "resumed_multiple", out
    assert [(child["subagent_id"], child["resumed_as"]) for child in out["resumed_children"]] == [
        ("sa-0-aaaa1111", "deleg_live_0"),
        ("sa-1-bbbb2222", "deleg_live_1"),
    ]


def _restart_interrupted_unit(did, *, is_batch):
    """A gateway restart stopped the unit's one child with a promised automatic resume."""
    now = _failed_unit(did, _timeout(status="interrupted", failure_reason="interrupted", auto_resume=PROMISE),
                       is_batch=is_batch)
    with ad._DB_LOCK, ad._transaction() as conn:
        conn.execute("UPDATE async_delegations SET state='interrupted' WHERE delegation_id=?", (did,))
    assert dr.schedule_retry(did, now=now) is None
    assert dr.retry_status(did)["retry_state"] == dr.RETRY_NONE


@pytest.mark.parametrize("is_batch", [True, False])
@pytest.mark.parametrize(("child_state", "status"), [("running", "resumed_running"), ("claimed", "resumed_resuming")])
def test_resume_of_a_restart_interrupted_unit_names_its_auto_resumed_child_and_keeps_the_claim(
        is_batch, child_state, status):
    _restart_interrupted_unit("deleg_restart", is_batch=is_batch)
    _resumable_child("deleg_restart", "sa-0-aaaa1111", live="deleg_live", state=child_state)

    out = _resume("deleg_restart")

    assert out["status"] == status, out
    assert out["resumed_as"] == "deleg_live", out
    record, _ = dr.inspect_resumable("deleg_restart")
    assert record["resume_attempts"] == 0, record


def test_resume_of_a_restart_interrupted_unit_without_its_child_record_refuses_a_recovery_brief():
    _restart_interrupted_unit("deleg_restart", is_batch=True)

    out = _resume("deleg_restart")

    assert "automatic resume" in out["error"], out
    record, reason = dr.inspect_resumable("deleg_restart")
    assert (reason, record["resume_attempts"]) == (dr.INELIGIBLE_AUTO_RESUME, 0), record


def _two_goal_unit(did, second, *, state="error"):
    now = time.time()
    ad._persist_dispatch({
        "delegation_id": did, "goal": "g0", "goals": ["g0", "g1"], "is_batch": True, "context": "c", "toolsets": None,
        "role": "leaf", "model": "m", "session_key": "agent:main:telegram:dm:1", "origin_ui_session_id": "",
        "origin_session_id": "", "parent_session_id": "sess-owner", "dispatched_at": now - 600})
    ok = {"task_index": 0, "status": "completed", "summary": "done", "subagent_id": "sa-0-aaaa1111"}
    body = {"results": [ok, second], "error": None}
    with ad._DB_LOCK, ad._transaction() as conn:
        conn.execute("UPDATE async_delegations SET state=?, completed_at=?, updated_at=?, event_json='{}', "
                     "result_json=?, delivery_state='delivered' WHERE delegation_id=?",
                     (state, now, now, json.dumps(body), did))
    return now


@pytest.mark.parametrize("state", ["error", "interrupted"])
def test_a_finished_sibling_beside_a_promised_child_gets_no_second_recovery(state):
    # One child finished, the other waits on its promised auto-resume: neither a notice nor a re-dispatch claim.
    second = {**_timeout(auto_resume=PROMISE), "task_index": 1, "subagent_id": "sa-1-bbbb2222"}
    now = _two_goal_unit("deleg_sibling", second, state=state)
    assert dr.schedule_retry("deleg_sibling", now=now) is None
    assert dr.retry_status("deleg_sibling")["retry_state"] == dr.RETRY_NONE


def test_a_lost_owner_batch_claims_only_the_unpromised_child():
    # Child 1 is scheduler-owned, child 2 has no promise: only child 2 may be re-dispatched.
    now = time.time()
    ad._persist_dispatch({
        "delegation_id": "deleg_lost", "goal": "g0", "goals": ["g0", "g1", "g2"], "is_batch": True, "context": "c",
        "toolsets": None, "role": "leaf", "model": "m", "session_key": "agent:main:telegram:dm:1",
        "origin_ui_session_id": "", "origin_session_id": "", "parent_session_id": "sess-owner",
        "dispatched_at": now - 600})
    results = [{"task_index": 0, "status": "completed", "summary": "done"},
               {**_timeout(auto_resume=PROMISE), "task_index": 1, "subagent_id": "sa-1-bbbb2222"}]
    with ad._DB_LOCK, ad._transaction() as conn:
        conn.execute("UPDATE async_delegations SET state='interrupted', completed_at=?, updated_at=?, event_json='{}', "
                     "result_json=?, delivery_state='delivered' WHERE delegation_id='deleg_lost'",
                     (now, now, json.dumps({"results": results, "error": None})))
    assert dr.schedule_retry("deleg_lost", now=now)["retry_state"] == dr.RETRY_SCHEDULED
    record, reason = dr.claim_retry_dispatch("deleg_lost")
    assert reason is None
    assert [t["goal"] for t in record["recovery_tasks"]] == ["g2"]
