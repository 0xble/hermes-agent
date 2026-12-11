"""Durable work routes to Kanban cards in model-facing tool guidance (fork patch ``durable-work-cards``)."""

from tools.delegate_tool import _build_top_level_description
from tools.kanban_tools_schemas import KANBAN_CREATE_SCHEMA


def _kanban_create_description() -> str:
    schema = KANBAN_CREATE_SCHEMA
    return schema.get("description") or schema["function"]["description"]


def test_delegate_guidance_sends_durable_work_to_a_task_keyed_card():
    for independent in (False, True):
        text = _build_top_level_description(independent_completions=independent)
        assert "kanban_create" in text
        assert "after checking for an existing card or task" in text
        assert "goal_mode=true" in text
        assert "cronjob or terminal(background" not in text
        assert "a scheduled job -> cronjob" in text


def test_kanban_create_guidance_invites_any_session_to_start_durable_work():
    text = _kanban_create_description()
    assert "Any session" in text
    assert "instead of a background delegate" in text
    # Check for existing work first, and key to a task only when the card delivers all of it
    # (2026-11-29: a card was created without a check and keyed task:vps-preswitch-qa-20261129).
    assert "First check for existing work" in text and "kanban_list" in text and "is:open" in text
    assert "task:<that task's uuid>" in text and "otherwise `card:<key>`" in text
    assert "Done when:" in text and "Proof:" in text
    assert "Orchestrator workers also use it" in text


def test_tool_pin_is_keyed_by_the_running_commit(monkeypatch):
    """A deploy of new code must re-derive pinned tool definitions, so guidance changes reach live sessions."""
    import hermes_cli.version_info as version_info
    from tools import mcp_tool_agent

    monkeypatch.setattr(version_info, "get_code_identity", lambda refresh=False: {"sha": "a" * 40, "version": "0.0.0"})
    assert mcp_tool_agent.tool_pin_version() == "a" * 40


def test_kanban_create_schema_requires_what_creation_refuses_without():
    """2026-12-08: the schema listed idempotency_key as optional while creation refused without it, so a
    first call could not succeed. Creation also refuses a body with no Done when, Proof or Workspace project line."""
    schema = KANBAN_CREATE_SCHEMA["parameters"]
    assert set(schema["required"]) == {"title", "assignee", "idempotency_key", "priority"}
    for name in ("idempotency_key", "priority"):
        assert schema["properties"][name]["description"].startswith("Required."), name
    assert "card:<key>" in schema["properties"]["idempotency_key"]["description"]
    body = schema["properties"]["body"]["description"]
    assert all(line in body for line in ("Done when:", "Proof:", "Workspace project: ~/Workspace/projects/<slug>",
                                         "Workspace project: none"))
    text = _kanban_create_description()
    assert all(rule in text for rule in ("idempotency_key is required", "assignee is required", "priority_reason",
                                         "Workspace project: none"))
