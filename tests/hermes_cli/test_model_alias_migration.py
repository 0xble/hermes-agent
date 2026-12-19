"""Retirement migrates actual route shapes without persisting concrete expansion."""
import copy
import json

import pytest

from hermes_cli.config_migrations_model_aliases import migrate_document, migrate_stores


def _config():
    return {
        "model": {"default": "sol", "attended": {"provider": "custom:claude", "model": "opus", "reasoning_effort": "high"}},
        "model_aliases": {"sol": {"provider": "custom:codex", "model": "sol-wire"}},
        "model_presets": {
            "uncensored": {"provider": "custom:venice", "model": "uncensored-wire"},
            "delegation-sol": {"provider": "custom:codex", "model": "sol-wire", "reasoning_effort": "high",
                               "fallbacks": [{"provider": "openai", "model": "paid"}]},
        },
        "delegation": {"model_preset": "delegation-sol", "by_parent": {"@uncensored": "inherit"},
                       "inherit_service_tier": True},
    }


def test_config_retirement_keeps_the_selected_delegation_route_without_installing_policy():
    before = _config()
    original = copy.deepcopy(before)
    after, changes = migrate_document(before)
    assert before == original
    assert after["model"] == {"default": "sol"}
    assert after["delegation"] == {"model": "delegation-sol", "inherit_service_tier": True}
    assert "model_presets" not in after
    assert "plugins" not in after and "cron" not in after
    assert after["model_aliases"]["delegation-sol"] == {
        "model": "sol-wire", "provider": "custom:codex", "reasoning_effort": "high",
    }
    assert changes
    assert migrate_document(after) == (after, [])


def test_automatic_controls_are_consumed_without_overwriting_a_live_alias():
    from hermes_cli.model_alias_runtime import resolve_model_alias

    before = _config()
    model = before["model"]
    model.update(idle_revert_minutes=30, compact_before_switch_tokens=80000, switch_context_confirm_tokens=0,
                 pick_ttl_hours=12)
    model["attended"].update(notices=False, start_new_sessions=True)
    current = {"model": "new", "provider": "custom:proxy", "reasoning_effort": "high"}
    before["model_aliases"]["attended"] = current
    after, _ = migrate_document(before)
    assert after["model"] == {"default": "sol", "switch_context_confirm_tokens": 0, "pick_ttl_hours": 12}
    assert after["model_aliases"]["attended"] == current
    assert resolve_model_alias("attended", after, required=True).model == "new"
    del after["model_aliases"]["attended"]
    assert migrate_document(after) == (after, [])


@pytest.mark.parametrize("nested", [True, False])
def test_existing_alias_spelling_wins_for_both_profile_and_store_references(tmp_path, nested):
    from hermes_cli.config_migrations_model_aliases import main
    from hermes_cli.model_alias_runtime import resolve_model_alias
    import hermes_yaml as yaml

    cfg = {"model": {"default": "@attended", "attended": {"model": "old"}}}
    alias = {"AtTended": {"model": "current", "provider": "custom:proxy"}}
    if nested:
        cfg["model"]["aliases"] = alias
    else:
        cfg["model_aliases"] = alias
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    jobs = tmp_path / "cron/jobs.json"
    jobs.parent.mkdir()
    jobs.write_text(json.dumps({"jobs": [{"id": "one", "model": "@ATTENDED"}]}))
    assert main(["--home", str(tmp_path)]) == 0
    saved = yaml.safe_load(path.read_text())
    del cfg["model"]["attended"]
    cfg["model"]["default"] = "attended"
    assert saved == cfg
    assert json.loads(jobs.read_text())["jobs"][0]["model"] == "attended"
    assert resolve_model_alias("attended", saved, required=True).model == "current"


def test_empty_switch_is_reported_without_creating_an_alias():
    saved, changes = migrate_document({"model": {"default": "direct", "attended": None}})
    assert saved == {"model": {"default": "direct"}}
    assert any("model.attended" in message for message in changes)


@pytest.mark.parametrize("model", [None, "", "  "])
def test_empty_delegation_model_does_not_shadow_legacy_choice(model):
    cfg = _config()
    for key_order in (("model", "model_preset"), ("model_preset", "model")):
        choice = {"model": model, "model_preset": "delegation-sol"}
        cfg["delegation"] = {key: choice[key] for key in key_order}
        after, _ = migrate_document(cfg)
        assert after["delegation"] == {"model": "delegation-sol"}


@pytest.mark.parametrize("entry", ["current", {"model": "current"}])
def test_nested_alias_keeps_its_inherited_provider(entry):
    from hermes_cli.model_alias_runtime import resolve_model_alias
    cfg = {"model": {"default": "@attended", "provider": "custom:active",
                     "aliases": {"Attended": entry}, "attended": {"model": "old"}}}
    after, _ = migrate_document(cfg)
    assert after["model"]["default"] == "attended"
    assert resolve_model_alias("attended", after, required=True).provider == "custom:active"


@pytest.mark.parametrize("section", [
    {"model_aliases": {"AtTended": {"model": "current", "provider": "custom:active"}}},
    {"model": {"aliases": {"attended": "current"}}},
])
def test_conflicting_preset_cannot_silently_replace_an_explicit_choice(section):
    cfg = {**section, "model_presets": {"attended": {"model": "old", "provider": "custom:old"}}}
    with pytest.raises(ValueError, match="conflicts with the retiring preset"):
        migrate_document(cfg)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_store_dry_run_and_apply_rewrite_jobs_and_topics(tmp_path, monkeypatch, encoding):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cfg, _ = migrate_document(_config())
    paths = {"cron/jobs.json": {"revision": "keep", "jobs": [{"id": "one", "model": "@attended", "provider": "stale"}]},
             "sessions/sessions.json": {"topic": {"model_override": {"model": "@attended", "provider": "stale"}}}}
    for relative, document in paths.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(document), encoding=encoding)
    before = {relative: (tmp_path / relative).read_bytes() for relative in paths}
    assert migrate_stores(tmp_path, cfg["model_aliases"], dry_run=True)
    assert all((tmp_path / relative).read_bytes() == body for relative, body in before.items())
    migrate_stores(tmp_path, cfg["model_aliases"], dry_run=False)
    jobs = json.loads((tmp_path / "cron/jobs.json").read_text())
    assert jobs == {"revision": "keep", "jobs": [{"id": "one", "model": "attended"}]}
    topics = json.loads((tmp_path / "sessions/sessions.json").read_text())
    assert topics["topic"] == {"model_role": "attended", "model_override": None}
    assert migrate_stores(tmp_path, cfg["model_aliases"], dry_run=True) == []


def test_unknown_stored_alias_refuses_before_any_store_write(tmp_path):
    path = tmp_path / "cron/jobs.json"
    path.parent.mkdir()
    path.write_text('{"jobs": [{"model": "@missing"}]}', encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="unknown model alias"):
        migrate_stores(tmp_path, {}, dry_run=False)
    assert path.read_bytes() == before


def test_alias_migration_preserves_proxy_credentials_and_fallback_policy():
    before = _config()
    before['model'].update(default='gpt-6.1-sol', provider='custom:openai-proxy',
                           api_key='test-key', base_url='https://proxy.invalid/v1')
    before['model_presets']['delegation-sol']['provider'] = 'custom:openai-proxy'
    before['model_presets']['delegation-sol']['model'] = 'gpt-6.1-sol'
    before['fallback_providers'] = [{'provider': 'openai', 'model': 'paid'}]
    after, _ = migrate_document(before)
    assert after["model"] == {k: v for k, v in before["model"].items() if k != "attended"}
    assert after["fallback_providers"] == before["fallback_providers"]
    assert after["model_aliases"]["delegation-sol"]["provider"] == "custom:openai-proxy"
    assert after["delegation"]["model"] == "delegation-sol"


@pytest.mark.parametrize("fallbacks", [
    [], None, [{"provider": "nous", "model": "custom"}],
    [{"provider": "custom:claude-proxy", "model": "claude-opus-5-5", "reasoning_effort": "high"},
     {"provider": "custom:other", "model": "keep", "reasoning_effort": "medium"}],
])
def test_existing_routes_survive_legacy_retirement_and_replay(fallbacks):
    before = {
        "delegation": {"backend": "default", "model": "selected", "fallback_providers": fallbacks,
                       "backends": {"model_map": {"default": "background", "redirects": {"worker": "background"},
                                     "options": [{"name": "background", "model": "worker-model",
                                                  "provider": "custom:worker"}]}}},
        "cron": {"model": "cron-model", "fallback_providers": fallbacks},
        "auxiliary": {key: {"model": "review-model", "fallback_chain": copy.deepcopy(fallbacks)}
                      for key in ("review", "background_review", "vision", "goal_judge")},
        "plugins": {"disabled": ["advanced-delegation"]},
    }
    assert migrate_document(before) == (before, [])
    legacy = copy.deepcopy(before)
    legacy["delegation"].update(by_parent={"@old": "inherit"}, model_preset="obsolete")
    after, _ = migrate_document(legacy)
    assert after == before
    before["delegation"]["backend"] = "model_map"
    assert migrate_document(before) == (before, [])


def test_config_writer_keeps_user_choices_on_a_second_migration(tmp_path, monkeypatch):
    import hermes_yaml as yaml
    from hermes_cli.config import atomic_config_replace
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(_config()))
    after, _ = migrate_document(_config())
    atomic_config_replace(path, after)
    saved = yaml.safe_load(path.read_text())
    assert saved == after
    assert migrate_document(saved) == (saved, [])


def test_cli_dry_run_reads_bom_config_without_writing(tmp_path, capsys):
    from hermes_cli.config_migrations_model_aliases import main

    config = tmp_path / "config.yaml"
    config.write_text(json.dumps(_config()), encoding="utf-8-sig")
    before = config.read_bytes()
    assert main(["--home", str(tmp_path), "--dry-run"]) == 0
    assert "DRY RUN" in capsys.readouterr().out
    assert config.read_bytes() == before
