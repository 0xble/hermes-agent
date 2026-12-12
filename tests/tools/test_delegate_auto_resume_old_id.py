"""A child stopped by a restart or limit and resumed by ``delegation.auto_resume`` keeps answering to the ids it was
reported under: the ledger pruner leaves its rows alone while it waits, is claimed or runs, ``action='resume'`` on an
old id names the live run instead of "No durable record remains", and the resumed run's notice names the old ids.

Only the model is scripted; the child build, registry, SessionDB, async ledger, durable records, pruner and the
scheduler's own tick are real, against a temp HERMES_HOME.
"""
import json
import threading
from unittest.mock import patch

from tests.tools.test_delegate_auto_resume import _AlwaysLimited, _enable, _repo, _scheduler, _settled
from tests.tools.test_delegate_auto_resume_silent import _events, _silent_stop
from tests.tools.test_delegate_continue import _completion, _parent, _ScriptedModel
from tests.tools.test_delegate_resumable import _db_rows
from tests.waiting import wait_until


def _unit_rows():
    from tools.async_delegation import _DB_LOCK, _transaction
    with _DB_LOCK, _transaction() as conn:
        return {row[0] for row in conn.execute("SELECT delegation_id FROM async_delegations")}


def _prune_everything_ordinary(monkeypatch):
    """The ordinary history cap at 0: every row not protected by a retention rule is deleted."""
    import tools.async_delegation as ad
    monkeypatch.setattr(ad, "_MAX_RETAINED_COMPLETED", 0)
    ad._prune_durable_records()


class _Held(_ScriptedModel):
    """The resumed run: it starts, then waits to be released, then finishes normally."""

    def __init__(self):
        super().__init__()
        self.started, self.release = threading.Event(), threading.Event()

    def __call__(self, **kw):
        child = super().__call__(**kw)
        ok = child.run_conversation.side_effect

        def run_conversation(user_message, conversation_history=None, **rest):
            self.started.set()
            self.release.wait(20)
            return ok(user_message, conversation_history=conversation_history, **rest)
        child.run_conversation.side_effect = run_conversation
        return child


def _resume(parent, delegation_id):
    from tools.delegate_tool import delegate_task
    return json.loads(delegate_task(action="resume", subagent_id=delegation_id, parent_agent=parent))


def test_pruning_skips_a_delegation_whose_child_is_waiting_claimed_or_running_an_automatic_resume(tmp_path, monkeypatch):
    from tools.delegate_tool_auto_resume import _claim, tick

    _enable()
    parent, dispatched = _parent(), []
    sid, unit = _silent_stop(tmp_path, parent)

    _prune_everything_ordinary(monkeypatch)
    assert unit in _unit_rows()  # waiting: kept

    record = _db_rows(parent)[sid][2]
    claimed, _ = _claim({**record, "subagent_id": sid}, "parent-sess")
    assert claimed is not None and _db_rows(parent)[sid][0] == "claimed"
    _prune_everything_ordinary(monkeypatch)
    assert unit in _unit_rows()  # claimed, resume not yet started: kept (the 2026-12-09 window)

    held = _Held()
    from tools.delegate_tool_resumable import release
    release(parent, sid, {**record, "state": "resumable", "auto_promised": True})
    with patch("run_agent.AIAgent", side_effect=held):
        assert tick(_scheduler(parent, dispatched), capacity=3) == [sid]
        assert held.started.wait(20)
        _prune_everything_ordinary(monkeypatch)
        assert unit in _unit_rows()  # running again under a new delegation id: the old row is kept too
        assert dispatched[0] in _unit_rows()
        held.release.set()
        _completion(dispatched[0])


def test_resume_by_the_old_id_names_the_live_child_not_no_durable_record(tmp_path, monkeypatch):
    from tools.delegate_tool_auto_resume import tick

    _enable()
    parent, dispatched = _parent(), []
    sid, unit = _silent_stop(tmp_path, parent)

    waiting = _resume(parent, unit)  # before the resume starts
    assert waiting["status"] == "resumed_waiting_to_resume" and waiting["subagent_id"] == sid, waiting
    assert "Do not re-dispatch" in waiting["note"] and "No durable record" not in json.dumps(waiting)

    held = _Held()
    with patch("run_agent.AIAgent", side_effect=held):
        assert tick(_scheduler(parent, dispatched), capacity=3) == [sid]
        assert held.started.wait(20)
        live_unit = dispatched[0]
        _prune_everything_ordinary(monkeypatch)
        for old in (unit, sid):  # by its old delegation id, and by its subagent id
            out = _resume(parent, old)
            assert out["status"] == "resumed_running" and out["resumed_as"] == live_unit, out
            assert out["subagent_id"] == sid and live_unit in out["note"], out
        assert _resume(parent, live_unit)["resumed_as"] == live_unit  # and by the live id itself
        held.release.set()
        done = _completion(live_unit)

    # Its resumed run's completion names the old id, so the parent does not look for it.
    from tools.process_registry_notifications import _format_async_delegation
    assert done is not None
    text = _format_async_delegation(done)
    assert f"continued it as delegation {live_unit}" in text and unit in text, text
    # Once it has stopped, the old id still says where its work went.
    _prune_everything_ordinary(monkeypatch)
    after = _resume(parent, unit)
    assert after["status"] == "resumed_finished" and after["resumed_as"] == live_unit, after


def test_pruning_keeps_every_earlier_id_while_a_resumed_child_waits_on_another_automatic_resume(tmp_path,
                                                                                              monkeypatch):
    """A resumed run that stops again and is promised one more automatic resume is waiting, not finished: the
    earlier unit ids it answers to must survive the ordinary cap for as long as it waits."""
    from tools.delegate_tool_auto_resume import tick

    _enable()
    parent, dispatched = _parent(), []
    sid, unit = _silent_stop(tmp_path, parent)

    with patch("run_agent.AIAgent", side_effect=_AlwaysLimited()):  # the resumed run hits the limit again
        assert tick(_scheduler(parent, dispatched), capacity=3) == [sid]
        again = dispatched[0]
        _settled(again)

    state, _pinned, record = _db_rows(parent)[sid]
    assert (state, record.get("auto_promised")) == ("resumable", True), (state, record)
    assert unit in (record.get("prior_unit_ids") or ()), record
    _prune_everything_ordinary(monkeypatch)
    assert {unit, again} <= _unit_rows()  # both the earlier id and the id it stopped under are kept


def test_a_stopped_automatic_run_answers_by_its_earlier_ids_but_leaves_its_own_id_to_the_recovery_claims(tmp_path,
                                                                                                    monkeypatch):
    """Once the automatic run stops, the ids the child moved on from still name where its work went. The stopped
    run's own id is the one its failure notice says to resume, so it reaches the retry and recovery claims."""
    from tools.delegate_tool_auto_resume import tick

    _enable()
    parent, dispatched = _parent(), []
    sid, unit = _silent_stop(tmp_path, parent)

    held = _Held()
    with patch("run_agent.AIAgent", side_effect=held):
        assert tick(_scheduler(parent, dispatched), capacity=3) == [sid]
        assert held.started.wait(20)
        live_unit = dispatched[0]
        held.release.set()
        _completion(live_unit)

    _prune_everything_ordinary(monkeypatch)
    for old in (unit, sid):
        out = _resume(parent, old)
        assert out["status"] == "resumed_finished" and out["resumed_as"] == live_unit, (old, out)
        assert "No durable record" not in json.dumps(out), out
    assert _resume(parent, live_unit).get("status") != "resumed_finished"


def test_an_id_answers_with_the_live_run_after_the_child_gave_up_following_an_automatic_attempt(tmp_path, monkeypatch):
    """A child that ran an automatic resume and then gave up still has a run behind its earlier ids."""
    from tools.delegate_tool_auto_resume import MAX_AUTO_ATTEMPTS, tick

    _enable()
    parent, dispatched = _parent(), []
    sid, unit = _silent_stop(tmp_path, parent)

    with patch("run_agent.AIAgent", side_effect=_AlwaysLimited()):
        for _ in range(MAX_AUTO_ATTEMPTS + 2):
            before = len(dispatched)
            tick(_scheduler(parent, dispatched), capacity=3)
            if len(dispatched) > before:
                _settled(dispatched[-1])

    _state, _pinned, record = _db_rows(parent)[sid]
    assert record.get("auto_gave_up") and record.get("run_origin") == "auto", record
    _prune_everything_ordinary(monkeypatch)
    out = _resume(parent, unit)
    assert out["status"] == "resumed_finished" and out["resumed_as"] == dispatched[-1], out
    assert "No durable record" not in json.dumps(out), out
    # The give-up failure is delivered on the live run's id, and its notice says to resume that id: not answered
    # with "do not re-dispatch".
    assert _resume(parent, dispatched[-1]).get("status") != "resumed_finished"


def test_an_id_that_never_resumed_still_says_no_durable_record_with_the_way_to_check(tmp_path):
    _enable()
    parent = _parent()
    out = _resume_error(parent, "deleg_never_existed")
    assert "No durable record remains for delegation 'deleg_never_existed'" in out
    assert "action='list'" in out and "running under a newer id" in out


def _resume_error(parent, delegation_id):
    from tools.delegate_tool import delegate_task
    return json.loads(delegate_task(action="resume", subagent_id=delegation_id, parent_agent=parent))["error"]
