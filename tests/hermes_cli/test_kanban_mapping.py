"""Kanban card mappings: required at creation, resolved at dispatch (hermes_cli/kanban_mapping.py)."""

import pytest

from hermes_cli import kanban_mapping as km

CONFIG = {
    "model_aliases": {
        "astra": {"model": "gpt-6.2-astra", "provider": "custom:openai-proxy"},
        "opus": {"model": "claude-opus-5-5", "provider": "custom:claude-proxy"},
    },
    "delegation": {"backends": {"model_map": {
        "options": [
            {"name": "coding", "description": "Implement and debug code.", "model": "astra",
             "reasoning_effort": "high", "fallback_providers": [{"model": "opus", "reasoning_effort": "high"}]},
            {"name": "capacity", "description": "Routine mechanical work.", "model": "raw-model",
             "provider": "custom:x", "reasoning_effort": "low"},
            {"name": "", "model": "astra"},
            {"name": "coder", "description": "Legacy name for coding.", "model": "astra"},
        ],
        "redirects": {"coder": "coding"},
    }}},
    "kanban": {"default_mapping": "capacity"},
}


def test_required_mapping_rejects_missing_and_unknown_with_valid_names():
    with pytest.raises(km.MappingError, match="mapping is required") as missing:
        km.required_mapping(None, CONFIG)
    assert "coding: Implement and debug code." in str(missing.value)
    with pytest.raises(km.MappingError, match="Pick one of: coding, capacity"):
        km.required_mapping("nope", CONFIG)


def test_required_mapping_follows_redirect_and_is_optional_without_options():
    assert km.required_mapping("coder", CONFIG) == "coding"
    assert km.required_mapping(None, {}) is None
    with pytest.raises(km.MappingError, match="no mappings are configured"):
        km.required_mapping("coding", {})


def test_mapping_route_uses_alias_effort_and_chain():
    route = km.mapping_route("coding", CONFIG)
    assert (route.model, route.provider, route.reasoning_effort) == ("@astra", None, "high")
    assert route.fallback_providers == [{"model": "opus", "reasoning_effort": "high"}]
    raw = km.mapping_route("capacity", CONFIG)
    assert (raw.model, raw.provider, raw.fallback_providers) == ("raw-model", "custom:x", None)


def test_dispatch_mapping_default_override_and_removed():
    assert km.dispatch_mapping("coding", None, CONFIG)[1] is False
    route, defaulted = km.dispatch_mapping(None, None, CONFIG)
    assert route is not None and (route.name, defaulted) == ("capacity", True)
    assert km.dispatch_mapping(None, "some-model", CONFIG) == (None, False)
    assert km.dispatch_mapping(None, None, {**CONFIG, "kanban": {}}) == (None, False)
    with pytest.raises(km.MappingError, match="unknown mapping 'gone'"):
        km.dispatch_mapping("gone", None, CONFIG)


def test_create_task_stores_canonical_mapping_and_rejects_missing(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import config as cfg
    from hermes_cli.kanban_db_connect import connect
    monkeypatch.setattr(cfg, "load_config_readonly", lambda: CONFIG)
    conn = connect(tmp_path / "kanban.db")
    with pytest.raises(km.MappingError):
        kb.create_task(conn, title="t", assignee="default")
    tid = kb.create_task(conn, title="t", assignee="default", mapping="coder")
    task = kb.get_task(conn, tid)
    assert task is not None and task.mapping == "coding"
    assert kb.set_mapping(conn, tid, "capacity")
    task = kb.get_task(conn, tid)
    assert task is not None and task.mapping == "capacity"
    with pytest.raises(km.MappingError):
        kb.set_mapping(conn, tid, "gone")


def test_kanban_create_schema_lists_roles():
    from hermes_cli import config as cfg
    from tools import kanban_tools
    original = cfg.load_config_readonly
    try:
        cfg.load_config_readonly = lambda: CONFIG
        overrides = kanban_tools._create_schema_overrides()
        assert overrides is not None
        params = overrides["parameters"]
        assert params["properties"]["mapping"]["enum"] == ["coding", "capacity"]
        assert "capacity: Routine mechanical work." in params["properties"]["mapping"]["description"]
        assert "mapping" in params["required"]
        cfg.load_config_readonly = lambda: {}
        overrides = kanban_tools._create_schema_overrides()
        assert overrides is not None
        params = overrides["parameters"]
        assert "mapping" not in params["properties"] and "mapping" not in params["required"]
    finally:
        cfg.load_config_readonly = original
