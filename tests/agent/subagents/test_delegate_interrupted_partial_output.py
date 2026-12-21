"""An interrupted child reports real partial output, not a synthetic transcript closer.

The legacy closing row ``Operation interrupted.`` remains readable; newer rows
use an internal marker. Neither is a child reply. See #114456.
"""
from types import SimpleNamespace

import pytest

from agent.subagents.child_run import _SchemaOutcome, _build_result_entry

@pytest.mark.parametrize("placeholder", [
    "Operation interrupted.",
    "[No reply: this turn was interrupted before completion. Do not repeat this internal marker.]",
])
def test_interrupted_child_entry_carries_its_partial_output(placeholder):
    messages = [
        {"role": "user", "content": "kickoff"},
        {"role": "assistant", "content": [{"type": "text", "text": "Audited 3 of 7 modules; two findings so far."}],
         "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "[Command interrupted]"},
        {"role": "assistant", "content": placeholder},
    ]
    result = {"final_response": placeholder, "messages": messages, "api_calls": 2,
              "completed": False, "interrupted": True}
    child = SimpleNamespace(model="m", session_estimated_cost_usd=0.0, session_cost_status="unknown",
                            session_prompt_tokens=1, session_completion_tokens=1, _delegate_role="leaf")

    entry = _build_result_entry(child, result, 0, 12.5, _SchemaOutcome(None, None, [], 0))

    assert entry["status"] == entry["exit_reason"] == "interrupted"
    assert entry["summary"] == "Audited 3 of 7 modules; two findings so far."
    if placeholder == "Operation interrupted.":
        assert entry["error"] == placeholder
    else:
        assert "error" not in entry


def test_interrupted_child_with_only_internal_marker_has_no_output():
    marker = "[No reply: this turn was interrupted before completion. Do not repeat this internal marker.]"
    messages = [{"role": "tool", "content": "ok"}, {"role": "assistant", "content": marker}]
    result = {"final_response": "Operation interrupted.", "messages": messages, "interrupted": True}
    child = SimpleNamespace(model="m", session_estimated_cost_usd=0.0, session_cost_status="unknown",
                            session_prompt_tokens=0, session_completion_tokens=0, _delegate_role="leaf")
    entry = _build_result_entry(child, result, 0, 1.0, _SchemaOutcome(None, None, [], 0))
    assert entry["status"] == "interrupted"
    assert entry["summary"] == "Operation interrupted."
    assert marker not in entry["summary"]

    result["final_response"] = marker
    entry = _build_result_entry(child, result, 0, 1.0, _SchemaOutcome(None, None, [], 0))
    assert entry["status"] == "interrupted"
    assert entry["summary"] == ""


def test_interruption_retains_the_latest_real_reply():
    from agent.subagents.child_run import _result_outcome
    messages = [{"role": "assistant", "content": "early"}, {"role": "assistant", "content": "latest"}]
    summary, _, status, _, note = _result_outcome({"interrupted": True, "final_response": "latest", "messages": messages})
    assert (summary, status, note) == ("latest", "interrupted", "")


def test_a_continue_stopped_before_its_turn_does_not_report_the_earlier_answer():
    """A continued child stopped before its turn started returns its saved transcript untouched; the answer
    in it belongs to the earlier run, so it must not come back as this continue's summary."""
    from agent.turn_facade_lease import _lease_not_acquired_result
    history = [{"role": "user", "content": "first task"}, {"role": "assistant", "content": "first answer"}]
    child = SimpleNamespace(model="m", session_estimated_cost_usd=0.0, session_cost_status="unknown",
                            session_prompt_tokens=0, session_completion_tokens=0, _delegate_role="leaf",
                            _delegate_continue_history=history, _interrupt_requested=True,
                            _hard_interrupt_requested=None, _interrupt_message=None, clear_interrupt=lambda: None)
    result = _lease_not_acquired_result(child, "child-session", history, waited=False)

    entry = _build_result_entry(child, result, 0, 0.03, _SchemaOutcome(None, None, [], 0))

    assert entry["status"] == "interrupted" and entry["api_calls"] == 0
    assert "first answer" not in entry["summary"], entry
    assert entry["summary"] == "Stopped before this turn started. Your message was not processed."

    # Compaction changed the saved prefix. Only the continuation can supply partial text.
    result["messages"] = [history[1], {"role": "user", "content": "continue"}]
    result["current_turn_user_idx"] = 1
    result["final_response"] = "Operation interrupted."

    def summary():
        return _build_result_entry(child, result, 0, 0.03, _SchemaOutcome(None, None, [], 0))["summary"]

    assert summary() == "Operation interrupted."
    result["messages"].append({"role": "assistant", "content": "new partial"})
    assert summary() == "new partial"
    del result["current_turn_user_idx"]
    assert summary() == "Operation interrupted."
