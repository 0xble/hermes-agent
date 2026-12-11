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
    # A raw pin never logs a default: it is the explicit escape hatch, not a legacy card.
    assert km.dispatch_mapping(None, "some-model", {**CONFIG, "kanban": {}}) == (None, False)
    with pytest.raises(km.MappingError, match="kanban.default_mapping is not set"):
        km.dispatch_mapping(None, None, {**CONFIG, "kanban": {}})
    assert km.dispatch_mapping(None, None, {}) == (None, False)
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
        # The static schema never requires it: an install without roles must still create cards.
        assert "mapping" not in kanban_tools.KANBAN_CREATE_SCHEMA["parameters"]["required"]
        cfg.load_config_readonly = dict
        overrides = kanban_tools._create_schema_overrides()
        assert overrides is not None
        params = overrides["parameters"]
        assert "mapping" not in params["properties"] and "mapping" not in params["required"]
    finally:
        cfg.load_config_readonly = original


def test_redirect_chain_and_guide_formatting():
    chained = {**CONFIG, "delegation": {"backends": {"model_map": {
        **CONFIG["delegation"]["backends"]["model_map"],
        "redirects": {"old": "coder", "coder": "coding"}}}}}
    assert km.canonical_mapping("old", chained) == "coding"
    looping = {**CONFIG, "delegation": {"backends": {"model_map": {
        **CONFIG["delegation"]["backends"]["model_map"],
        "redirects": {"a": "b", "b": "a"}}}}}
    with pytest.raises(km.MappingError):
        km.canonical_mapping("a", looping)
    assert km.mapping_guide({**CONFIG, "delegation": {"backends": {"model_map": {"options": [
        {"name": "bare", "model": "astra"}]}}}}) == "bare"


def test_decomposed_child_inherits_root_then_default():
    assert km.decomposed_mapping("capacity", "coding", CONFIG) == ("capacity", False)
    assert km.decomposed_mapping(None, "coding", CONFIG) == ("coding", False)
    assert km.decomposed_mapping(None, None, CONFIG) == ("capacity", True)
    assert km.decomposed_mapping(None, None, {}) == (None, False)
    with pytest.raises(km.MappingError, match="mapping is required"):
        km.decomposed_mapping(None, None, {**CONFIG, "kanban": {}})
    with pytest.raises(km.MappingError, match="unknown mapping 'gone'"):
        km.decomposed_mapping(None, "gone", CONFIG)


def test_decomposed_children_never_insert_a_card_without_a_mapping(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import config as cfg
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.kanban_db_graph import decompose_triage_task
    monkeypatch.setattr(cfg, "load_config_readonly", lambda: CONFIG)
    conn = connect(tmp_path / "kanban.db")
    root = kb.create_task(conn, title="root", assignee="default", triage=True, mapping="coding")
    child_ids = decompose_triage_task(conn, root, root_assignee="default", children=[{"title": "child"}], author="t")
    assert child_ids and kb.get_task(conn, child_ids[0]).mapping == "coding"
    # A root from before mappings were required leaves its children on the configured default.
    conn.execute("UPDATE tasks SET mapping = NULL WHERE id = ?", (root,))
    conn.execute("UPDATE tasks SET status = 'triage' WHERE id = ?", (root,))
    conn.execute("DELETE FROM task_events WHERE kind = 'decomposed'")
    conn.commit()
    legacy_ids = decompose_triage_task(conn, root, root_assignee="default", children=[{"title": "legacy child"}], author="t")
    assert legacy_ids and kb.get_task(conn, legacy_ids[0]).mapping == "capacity"
    kinds = [e.kind for e in kb.list_events(conn, legacy_ids[0])]
    assert "mapping_defaulted" in kinds
    # A role the config dropped aborts the fan-out instead of inserting an undispatchable card.
    conn.execute("UPDATE tasks SET mapping = 'gone' WHERE id = ?", (root,))
    conn.execute("UPDATE tasks SET status = 'triage' WHERE id = ?", (root,))
    conn.execute("DELETE FROM task_events WHERE kind = 'decomposed'")
    conn.commit()
    with pytest.raises(km.MappingError):
        decompose_triage_task(conn, root, root_assignee="default", children=[{"title": "orphan"}], author="t")
    assert not [r[0] for r in conn.execute("SELECT id FROM tasks WHERE title = 'orphan'")]


def test_dispatch_without_mappings_runs_the_subagent_route():
    chain = [{"provider": "custom:openai-proxy", "model": "gpt-6.2-sol", "reasoning_effort": "high"}]
    config = {"model_aliases": CONFIG["model_aliases"],
              "delegation": {"model": "opus", "reasoning_effort": "high", "fallback_providers": chain}}
    route, defaulted = km.dispatch_mapping(None, None, config)
    assert defaulted is False
    assert route == km.MappingRoute(name="delegation", model="@opus", provider=None,
                                    reasoning_effort="high", fallback_providers=chain)
    raw = km.dispatch_mapping(None, None, {"delegation": {"model": "claude-sonnet-5-5",
                                                          "provider": "custom:claude-proxy"}})[0]
    assert (raw.model, raw.provider, raw.fallback_providers) == ("claude-sonnet-5-5", "custom:claude-proxy", None)
    assert km.dispatch_mapping(None, "some-model", config) == (None, False)
    assert km.dispatch_mapping(None, None, {"delegation": {"model": ""}}) == (None, False)
