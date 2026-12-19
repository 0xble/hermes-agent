"""Durable work routes to Kanban cards in model-facing tool guidance (fork patch ``durable-work-cards``)."""

from tools.delegate_task_tool import _build_top_level_description
from tools.kanban_tools_schemas import KANBAN_CREATE_SCHEMA


def _kanban_create_description() -> str:
    schema = KANBAN_CREATE_SCHEMA
    return schema.get("description") or schema["function"]["description"]


def test_delegate_guidance_sends_durable_work_to_a_task_keyed_card():
    for independent in (False, True):
        text = _build_top_level_description(independent_completions=independent)
        assert "Keep bounded changes with the current owner" in text
        assert "background process" in text
        assert "independent owner" in text
        assert "kanban_create" in text
        assert "after checking for an existing card or task" in text
        assert "goal_mode=true" in text
        assert "cronjob or terminal(background" not in text
        assert "a scheduled job -> cronjob" in text


def test_kanban_create_guidance_invites_any_session_to_start_durable_work():
    text = _kanban_create_description()
    assert "Any session" in text
    assert "instead of a background delegate" in text
    assert "priority queue" in text
    assert "bounded changes" in text and "verify" in text
    assert "independent owner" in text
    # Check for existing work first and use card-only idempotency keys.
    assert "First check for existing work" in text and "kanban_list" in text
    assert "idempotency_key of `card:<key>`" in text
    assert "tasks query" not in text
    assert "kanban-task-bridge" not in text
    assert "task:<" not in text
    assert "Done when:" in text and "Proof:" in text
    assert "Orchestrator workers also use it" in text
    # The install's creation gates refuse these, so the description states them up front (#7201).
    for rule in ("`card:<key>`", "priority is a level", "P1 Urgent 150", "`Workspace project: ~/Workspace/projects/<slug>`", "`Workspace project: none`"):
        assert rule in text
    # The description names the body line a reason becomes, not the parameter: priority_reason is documented
    # on its own property, where the handler's unknown-key check reads it.
    assert "`Priority reason: ...`" in text and "priority_reason" not in text


def test_tool_pin_is_keyed_by_the_running_commit(monkeypatch):
    """A deploy of new code must re-derive pinned tool definitions, so guidance changes reach live sessions."""
    import hermes_cli.version_info as version_info
    import agent.tool_snapshot as mcp_tool_agent

    monkeypatch.setattr(version_info, "get_code_identity", lambda refresh=False: {"sha": "a" * 40, "version": "0.0.0"})
    assert mcp_tool_agent.tool_pin_version() == "a" * 40


def test_kanban_create_schema_requires_what_creation_refuses_without():
    """2026-12-08: the schema listed idempotency_key as optional while the creation gates refused without
    it, so a first call could not succeed. The gates also refuse a body with no Done when, Proof or
    Workspace project line, and a priority that is not a level."""
    schema = KANBAN_CREATE_SCHEMA["parameters"]
    # What the projects pre-tool gate refuses a create without.
    assert set(schema["required"]) == {"title", "assignee", "idempotency_key", "priority"}
    for name in ("idempotency_key", "priority"):
        assert schema["properties"][name]["description"].startswith("Required."), name
    assert "card:<key>" in schema["properties"]["idempotency_key"]["description"]
    body = schema["properties"]["body"]["description"]
    assert all(line in body for line in ("Done when:", "Proof:", "Workspace project: ~/Workspace/projects/<slug>",
                                         "Workspace project: none"))
    # The handler's unknown-key check reads this schema, so a reason passed as an argument is accepted.
    assert "priority_reason" in schema["properties"]
    text = _kanban_create_description()
    assert all(rule in text for rule in ("idempotency_key is `card:<key>`", "assignee is set",
                                         "priority is a level", "`Priority reason: ...`",
                                         "Workspace project: none"))
    assert "task:<" not in schema["properties"]["idempotency_key"]["description"]
