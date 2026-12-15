"""Owner-side kanban workers retry a failed turn in place, proven from the bound frame's claim."""
import json
import os

import pytest

from agent import kanban_turn_recovery as rec
from gateway import session_kanban
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.runtime_provider import frozen_runtime_config

FAILED = {"failed": True, "failure_retryable": True, "failure_reason": "timeout",
          "error": "stream died", "messages": [{"role": "user", "content": "first"}]}


def _proxy_config():
    return frozen_runtime_config({
        "providers": {"openai-proxy": {
            "api": "https://proxy.example.test/v1", "hermes_request_class": True,
        }},
    })


class _Agent:
    session_id = "s1"

    def __init__(self, results):
        self.results, self.calls, self.authors, self.classes = list(results), [], [], []
        self.cards = []
        self._session_db = self

    def get_messages_as_conversation(self, _sid):
        return [{"role": "user", "content": "from-store"}]

    def run_conversation(self, message, conversation_history=None, turn_author=None):
        from agent.proxy_request_class import HEADER, apply_turn_request_class
        from gateway.session_context import bound_turn_origin

        self.calls.append((message, conversation_history))
        self.authors.append(turn_author)
        self._turn_provenance = bound_turn_origin()
        self.api_mode = "chat_completions"
        self.provider = "custom:openai-proxy"
        self.base_url = "https://proxy.example.test/v1"
        headers = apply_turn_request_class(self, {})["extra_headers"]
        self.classes.append(headers[HEADER])
        self.cards.append(headers.get("X-Hermes-Kanban-Card"))
        return self.results.pop(0)


def _claimed_frame(tmp_path, monkeypatch, *, expired=False, goal_mode=False, background=False, card=True):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TURN_RECOVERY", raising=False)
    # The owner/gateway process carries a FOREIGN (stale) env carrier: the proof must ignore it.
    for key, value in (("HERMES_KANBAN_TASK", "t_foreign"), ("HERMES_KANBAN_DB", str(tmp_path / "nope.db")),
                       ("HERMES_KANBAN_RUN_ID", "999"), ("HERMES_KANBAN_CLAIM_LOCK", "foreign")):
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(rec, "RECOVERY_DELAYS_SECONDS", (0.0,))
    monkeypatch.setattr("agent.skill_commands.build_preloaded_skills_prompt", lambda *a, **k: ("", [], []))
    kb.init_db()
    path = kb.kanban_db_path()
    with connect_closing(path) as conn:
        task_id = kb.create_task(conn, title="recover", assignee="default")
        task = kb.claim_task(conn, task_id, claimer="private-host:owner")
        assert task is not None
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, "worker_bound", {"pid": os.getpid(), "claim_lock": task.claim_lock},
                             run_id=task.current_run_id)
            if expired:  # lease lapsed but not yet reaped: status/run/lock all still match
                conn.execute("UPDATE tasks SET claim_expires = 1 WHERE id = ?", (task_id,))
                conn.execute("UPDATE task_runs SET claim_expires = 1 WHERE id = ?", (task.current_run_id,))
    context = {"db": str(path), "task_id": task_id, "run_id": task.current_run_id, "claim_lock": task.claim_lock,
               "skills": [], "context": "", "goal_mode": goal_mode, "goal_text": "g", "goal_max_turns": 2}
    if background:
        context["background_request_class"] = True
    request = {"kanban_card_v1": True} if card else {}
    return path, context, {"text": "work", "policy": {"kanban_json": json.dumps(context),
                                                      "request_json": json.dumps(request)}}


def test_failed_turn_retries_in_place_from_frame_carrier(tmp_path, monkeypatch):
    path, context, frame = _claimed_frame(tmp_path, monkeypatch, background=True)
    agent = _Agent([dict(FAILED), {"completed": True, "final_response": "done"}])

    with _proxy_config():
        result = session_kanban.run_worker_turns(agent, frame, [])

    assert result["final_response"] == "done" and len(agent.calls) == 2
    nudge, history = agent.calls[1]
    assert context["task_id"] in nudge and "t_foreign" not in nudge
    assert history == FAILED["messages"]  # same session context, not a cold restart
    assert session_kanban.worker_exit_code(path, context) == 0
    # Both the first turn and the in-place retry are the dispatcher's, never the operator's (#137406).
    assert agent.authors == [{"id": "kanban:dispatcher", "name": "Kanban dispatcher", "is_bot": True}] * 2
    assert agent.classes == ["background", "background"]


def test_request_class_for_kanban_goal_turns_does_not_leak(tmp_path, monkeypatch):
    from gateway.session_context import bound_turn_origin

    _, _, frame = _claimed_frame(tmp_path, monkeypatch, goal_mode=True, background=True)
    monkeypatch.setattr("hermes_cli.goals.run_kanban_goal_loop", lambda **kw: kw["run_turn"]("continue"))
    agent = _Agent([{"completed": True, "final_response": "next"}] * 2)

    with _proxy_config():
        session_kanban.run_worker_turns(agent, frame, [])

    assert agent.classes == ["background", "background"]
    assert bound_turn_origin() == "unknown"


def test_goal_judge_outage_is_a_transient_requeue_not_a_clean_exit(tmp_path, monkeypatch):
    path, context, frame = _claimed_frame(tmp_path, monkeypatch, goal_mode=True)
    monkeypatch.setattr("hermes_cli.goals.run_kanban_goal_loop", lambda **kw: {
        "outcome": "stopped", "reason": "judge transport failure", "turns": 1,
    })
    agent = _Agent([{"completed": True, "final_response": "the next run can complete this"}])

    with _proxy_config():
        result = session_kanban.run_worker_turns(agent, frame, [])

    assert result["failed"] is True
    assert result["failure_reason"] == "judge_unavailable"
    assert session_kanban.worker_exit_code(path, context) == kb.KANBAN_RATE_LIMIT_EXIT_CODE


def test_operator_prompt_on_a_live_card_session_stays_interactive(tmp_path, monkeypatch):
    # An attached operator's prompt reaches the worker with the same frozen opt-in, but no
    # dispatcher marker: a person is waiting on it, so it must not be paced as background.
    _, _, frame = _claimed_frame(tmp_path, monkeypatch, background=True, card=False)
    agent = _Agent([{"completed": True, "final_response": "ok"}])

    with _proxy_config():
        session_kanban.run_worker_turns(agent, frame, [])

    assert agent.classes == ["interactive"]


def test_unprovable_claim_denies_retry_and_goal_continuation(tmp_path, monkeypatch):
    path, context, frame = _claimed_frame(tmp_path, monkeypatch, expired=True, goal_mode=True)
    goal_calls = []
    monkeypatch.setattr("hermes_cli.goals.run_kanban_goal_loop", lambda **kw: goal_calls.append(kw))
    agent = _Agent([dict(FAILED)])

    with _proxy_config():
        result = session_kanban.run_worker_turns(agent, frame, [])

    assert result["failed"] and len(agent.calls) == 1 and goal_calls == []
    assert agent.classes == ["interactive"]  # pacing is off
    assert agent.cards == [context["task_id"]]  # card work stays under the proxy floor even unpaced
    assert session_kanban.worker_exit_code(path, context) == kb.KANBAN_RATE_LIMIT_EXIT_CODE


def test_a_goal_continuation_that_fails_to_save_records_the_storage_failure(tmp_path, monkeypatch):
    """The goal loop swallows a continuation's exception; a failed save after the first turn's
    effects must still reach the attempt's result, not the first turn's clean exit."""
    import pytest
    from agent.runtime_session_store import WorkerPersistenceError
    from hermes_cli import goals

    path, context, frame = _claimed_frame(tmp_path, monkeypatch, goal_mode=True)
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("continue", "more", False, False, False))
    agent = _Agent([{"completed": True, "final_response": "first"}])
    first = agent.run_conversation

    def run_conversation(message, conversation_history=None, turn_author=None):
        if agent.calls:
            raise WorkerPersistenceError("storage_unavailable")
        return first(message, conversation_history, turn_author)
    agent.run_conversation = run_conversation

    with _proxy_config(), pytest.raises(WorkerPersistenceError):
        session_kanban.run_worker_turns(agent, frame, [])

    result = session_kanban.worker_result(path, context)
    assert result["exit_code"] == 1 and result["terminal_storage_failure"] is True


def test_a_watcher_already_past_its_wait_never_ends_an_interpreter_writing_its_result(tmp_path, monkeypatch):
    """The submitter dies while the watcher is mid-check and the turn starts recording its result:
    the watcher must not exit the interpreter, or the result never lands and the run is replayed."""
    import threading
    from pathlib import Path
    from hermes_cli import kanban_db_dispatch

    path, context, _frame = _claimed_frame(tmp_path, monkeypatch)
    with connect_closing(path) as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET worker_pid = ? WHERE id = ?", (os.getpid() + 999_999, context["run_id"]))
    checking, resume, exits = threading.Event(), threading.Event(), []

    def paused_probe(pid, started_at=None):
        checking.set()
        resume.wait(5)
        return False
    monkeypatch.setattr(kanban_db_dispatch, "_worker_alive", paused_probe)
    monkeypatch.setattr(session_kanban, "_TURNS_DONE", threading.Event())
    monkeypatch.setattr(os, "_exit", exits.append)
    session_kanban._watch_submitter(Path(path), context["run_id"])
    assert checking.wait(5)
    watcher = next(t for t in threading.enumerate() if t.name == "kanban-submitter-watch")
    session_kanban._record_worker_result(context, 1, "", storage_failure=True)
    resume.set()
    watcher.join(5)
    assert not watcher.is_alive() and exits == [] and session_kanban.worker_result(path, context)["terminal_storage_failure"] is True


@pytest.mark.parametrize("paced", [False, True])
def test_card_turns_carry_the_card_with_pacing_off_or_on(tmp_path, monkeypatch, paced):
    # The proxy's Kanban reserve keys on the card header, so every dispatcher-admitted card turn
    # carries it. Pacing (the background class) stays the operator's opt-in.
    _, context, frame = _claimed_frame(tmp_path, monkeypatch, background=paced)
    agent = _Agent([dict(FAILED), {"completed": True, "final_response": "done"}])

    with _proxy_config():
        session_kanban.run_worker_turns(agent, frame, [])

    assert agent.classes == ["background" if paced else "interactive"] * 2
    assert agent.cards == [context["task_id"]] * 2


def test_operator_prompt_without_pacing_opt_in_stays_interactive(tmp_path, monkeypatch):
    _, _, frame = _claimed_frame(tmp_path, monkeypatch, background=False, card=False)
    agent = _Agent([{"completed": True, "final_response": "ok"}])

    with _proxy_config():
        session_kanban.run_worker_turns(agent, frame, [])

    assert agent.classes == ["interactive"]
