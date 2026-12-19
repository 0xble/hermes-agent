"""delegate_task warns the parent when a brief tells a child to create a Kanban card.

Children have no kanban_create tool and `hermes kanban create` refuses in child contexts, so such a
brief burns a child run and returns no card. The warning is advisory: the dispatch still proceeds.
"""
from __future__ import annotations

import json
import threading
from unittest.mock import MagicMock, patch

import pytest

from agent.subagents.spawn import delegate_task
from tools.delegate_task_tool import _build_top_level_description
from tools.delegate_tool_tasks import kanban_create_warning


def _parent():
    parent = MagicMock()
    parent.base_url = "https://openrouter.ai/api/v1"
    parent.api_key = "test-key"
    parent.provider = "openrouter"
    parent.api_mode = "chat_completions"
    parent.model = "anthropic/claude-sonnet-4"
    parent.platform = "cli"
    parent.providers_allowed = parent.providers_ignored = parent.providers_order = parent.provider_sort = None
    parent._session_db = None
    parent._delegate_depth = 0
    parent._active_children = []
    parent._active_children_lock = threading.Lock()
    parent._print_fn = None
    parent.tool_progress_callback = None
    parent.thinking_callback = None
    return parent


def _completed():
    return {"task_index": 0, "status": "completed", "summary": "ok", "api_calls": 1,
            "duration_seconds": 1.0, "_child_role": None}


def _run(**kwargs):
    with patch("agent.subagents.spawn._run_single_child", return_value=_completed()):
        return json.loads(delegate_task(parent_agent=_parent(), **kwargs))


@pytest.mark.parametrize("brief", [
    "Research the cause, then create a Kanban card for the fix and send the relay.",
    "Run `hermes kanban create --title x` once you have the findings.",
    "Open a kanban ticket for this when done.",
    "Call kanban_create with the summary.",
])
def test_goal_asking_for_a_card_warns_and_still_runs(brief):
    result = _run(goal=brief)
    assert "cannot create or edit Kanban cards" in result["warning"]
    assert "yourself" in result["warning"]
    assert result["results"][0]["status"] == "completed"


def test_context_asking_for_a_card_warns_and_names_the_task():
    result = _run(tasks=[
        {"goal": "Summarize the failing deploy logs for the team"},
        {"goal": "Investigate the stale cache", "context": "When done, run kanban create for the follow-up."},
    ])
    assert "task 1" in result["warning"] and "task 0" not in result["warning"]


@pytest.mark.parametrize("brief", [
    "Research the cause and return findings; do not create a Kanban card, the parent does that.",
    "Summarize the Kanban card thread. Never run kanban create.",
    "Read the kanban task body and report what it asks for.",
    "Report findings without creating a Kanban card.",
    "Do not open a kanban ticket for this.",
])
def test_briefs_that_do_not_ask_for_a_card_get_no_warning(brief):
    assert "warning" not in _run(goal=brief)


@pytest.mark.parametrize("brief", [
    # A bare "no"/"not" earlier in the clause must not veto the affirmative instruction.
    "If there is no existing card, create a Kanban card for the follow-up.",
    "If no card exists yet, run kanban create with the findings.",
    "There is not an owner for this yet, so open a kanban ticket.",
    # Inflected verbs still tell the child to create a card.
    "Finish by creating a Kanban card for the fix.",
    "Once the research is done, the child creates a Kanban card and returns the ID.",
])
def test_affirmative_briefs_survive_a_nearby_bare_negation_and_inflected_verbs(brief):
    result = _run(goal=brief)
    assert "cannot create or edit Kanban cards" in result["warning"]
    assert result["results"][0]["status"] == "completed"


def test_warning_helper_is_none_without_a_hit():
    assert kanban_create_warning([{"goal": "Fix the parser", "context": None}]) is None


def test_background_dispatch_result_carries_the_warning():
    parent = _parent()
    with patch("agent.subagents.spawn._run_batch", return_value=json.dumps({"status": "dispatched", "mode": "background"})):
        result = json.loads(delegate_task(goal="Then create a Kanban card for it.", parent_agent=parent))
    assert result["status"] == "dispatched"
    assert "cannot create or edit Kanban cards" in result["warning"]


def test_description_tells_parent_children_cannot_create_or_edit_kanban_cards():
    assert "cannot create, edit or close Kanban cards" in _build_top_level_description()
