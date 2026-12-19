"""Translate legacy model references without choosing routes for the profile.

The public module command supports a read-only dry run against a selected home.
The config registry uses the same transformation during an authorized update.
Only the selected home's mutable routing rows are changed. Transcripts are untouched.
"""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import re
from typing import Any

from hermes_cli.model_switch_providers import user_alias_table

_REFERENCE = re.compile(r"\A@([A-Za-z0-9_-]+)\Z")
_ALIAS_FIELDS = ("model", "provider", "base_url", "api_key", "key_env", "reasoning_effort", "service_tier")


def rewrite_references(value: Any, aliases: dict, changes: list[str], path: str = "") -> Any:
    """Rewrite exact old route references, leaving prompts and unrelated text alone."""
    if isinstance(value, list):
        result = copy.deepcopy(value)
        for i, item in enumerate(value):
            result[i] = rewrite_references(item, aliases, changes, f"{path}[{i}]")
        return result
    if not isinstance(value, dict):
        return value
    result = copy.deepcopy(value)
    for key, item in value.items():
        here = f"{path}.{key}" if path else key
        if key == "model_preset":
            name = str(item).strip().lower()
            if name not in aliases:
                raise ValueError(f"{here}: unknown model alias {name!r}")
            result.pop(key)
            result["model"] = name
            changes.append(f"{here} -> model: {name}")
        elif key in {"model", "default", "model_role"} and isinstance(item, str) and (m := _REFERENCE.fullmatch(item)):
            name = m[1].lower()
            if name not in aliases:
                raise ValueError(f"{here}: unknown model alias {name!r}")
            result[key] = name
            changes.append(f"{here}: {item} -> {name}")
        else:
            result[key] = rewrite_references(item, aliases, changes, here)
    if any(isinstance(value.get(k), str) and _REFERENCE.fullmatch(value[k]) for k in ("model", "default")):
        # Nested model.aliases can inherit model.provider, including aliases
        # other than the selected default. A stored job has no such readers.
        if path != "model" or not value.get("aliases"):
            result.pop("provider", None)
        for key in ("base_url", "api_key", "api_mode"):
            result.pop(key, None)
    # Topic roles already store a bare name. Promote old expanded overrides into that same owner.
    override = value.get("model_override")
    if isinstance(override, dict) and isinstance(override.get("model"), str):
        m = _REFERENCE.fullmatch(override["model"])
        if m:
            result["model_role"] = m[1].lower()
            result["model_override"] = None
            changes.append(f"{path}.model_override -> model_role: {m[1].lower()} (resolve on each request)")
    return result


def _alias_routes(cfg: dict) -> dict:
    """Use the runtime's case and section precedence, preserving each raw route."""
    return {key: entry for key, (_, entry) in user_alias_table(cfg).items()}


def _migrate_aliases(cfg: dict, changes: list[str]) -> dict:
    presets = cfg.pop("model_presets", {}) or {}
    # Only attach model_aliases once a route lands in it, so a config with nothing to retire is never rewritten.
    aliases = cfg.get("model_aliases")
    aliases = {} if aliases is None else aliases
    if not isinstance(aliases, dict) or not isinstance(presets, dict):
        raise ValueError("model_aliases and the retiring model_presets must be mappings")
    existing = _alias_routes(cfg)
    for name, entry in presets.items():
        name = name.strip().lower()
        if not isinstance(entry, dict) or not entry.get("model"):
            raise ValueError(f"model_presets.{name} has no model")
        route = {k: copy.deepcopy(entry[k]) for k in _ALIAS_FIELDS if k in entry}
        if name in existing:
            current = existing[name]
            if not isinstance(current, dict) or any(current.get(k) != route.get(k) for k in ("provider", "model")):
                raise ValueError(f"model_aliases.{name} conflicts with the retiring preset")
            changes.append(f"model_presets.{name}: kept existing alias")
            continue
        aliases[name] = existing[name] = route
        changes.append(f"model_presets.{name} -> model_aliases.{name}")
    model = cfg.get("model")
    if isinstance(model, dict):
        # Old topic and cron pins can live outside this document. Keep their route
        # as a plain alias once, without overriding a newer explicit definition.
        if "attended" in model:
            attended = model.pop("attended")
            if isinstance(attended, dict) and attended.get("model") and "attended" not in existing:
                aliases["attended"] = {k: attended[k] for k in _ALIAS_FIELDS if k in attended}
                changes.append("model.attended -> model_aliases.attended (stored references)")
            else:
                changes.append("model.attended: removed automatic switching")
        for key in ("idle_revert_minutes", "compact_before_switch_tokens"):
            if key in model:
                del model[key]
                changes.append(f"model.{key}: removed automatic switching")
    return aliases


def _migrate_delegation(delegation: dict, changes: list[str]) -> bool:
    retired = "model_preset" in delegation
    for key in ("by_parent", "inherit_parent_aliases"):
        if key in delegation:
            delegation.pop(key)
            changes.append(f"delegation.{key}: removed without replacement")
            retired = True
    if delegation.get("subagents"):
        raise ValueError("Named custom subagents need explicit model_map descriptions before migration")
    delegation.pop("subagents", None)
    # A current selection wins. Otherwise rewrite_references translates the
    # original preset into the same bare alias the default backend resolves.
    if "model_preset" in delegation:
        if str(delegation.get("model") or "").strip() or not str(delegation["model_preset"] or "").strip():
            del delegation["model_preset"]
            changes.append("delegation.model_preset: removed unused preset")
        else:
            delegation.pop("model", None)
    return retired


def migrate_document(config: dict) -> tuple[dict, list[str]]:
    cfg = copy.deepcopy(config)
    changes: list[str] = []
    aliases = _migrate_aliases(cfg, changes)
    delegation = cfg.get("delegation") or {}
    if not isinstance(delegation, dict):
        raise ValueError("delegation must be a mapping")
    retired = _migrate_delegation(delegation, changes)
    if delegation or retired:
        cfg["delegation"] = delegation
    if aliases:
        cfg["model_aliases"] = aliases
    cfg = rewrite_references(cfg, _alias_routes(cfg), changes)
    settings = (cfg.get("delegation") or {}).get("backends", {}).get("model_map", {})
    if retired and settings.get("options"):
        from hermes_cli.config_value_checks import _validate_model_map_options
        issues = []
        _validate_model_map_options(settings["options"], issues, "delegation.backends.model_map", cfg)
        changes.extend(f"delegation: your model_map is kept as written, but {issue.message}. {issue.hint}"
                       for issue in issues)
    return cfg, changes


def migrate_stores(home: Path, aliases: dict, *, dry_run: bool) -> list[str]:
    from utils import atomic_json_write
    changes = []
    pending = []
    for relative in ("cron/jobs.json", "sessions/sessions.json"):
        path = home / relative
        if not path.is_file():
            continue
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        updated = rewrite_references(raw, aliases, changes, relative)
        if updated != raw:
            pending.append((path, updated))
    from hermes_cli.config_migrations_alias_routing import plan_routing_migration, apply_routing_migration
    routing = plan_routing_migration(home, aliases, changes)
    if not dry_run:
        apply_routing_migration(home, routing)
        for path, updated in pending:
            if path.name == "jobs.json":
                from cron.jobs import save_jobs_document, use_cron_store
                with use_cron_store(home):
                    save_jobs_document(updated)
            else:
                atomic_json_write(path, updated)
    return changes


def migrate_model_aliases(config: dict, results: dict, quiet: bool) -> None:
    from hermes_cli.config_migrations import _PLAN_INPUTS, _keep, _local_files_allowed, _print
    from hermes_constants import get_hermes_home

    after, changes = migrate_document(config)
    if _PLAN_INPUTS.get() is None and _local_files_allowed():
        home = Path(get_hermes_home())
        aliases = _alias_routes(after)
        # Stored routes are part of this step. Deferred effects are best effort, so
        # deferring this write could advance the stamp past a failed migration.
        # migrate_stores validates every document before its first idempotent write.
        results["config_added"].extend(migrate_stores(home, aliases, dry_run=False))
    if config != after:
        config.clear()
        config.update(after)
        _keep()
    results["config_added"].extend(changes)
    if changes and not quiet:
        _print("  Migrated legacy model settings to native aliases.")


def main(argv=None) -> int:
    from hermes_constants import get_hermes_home, set_hermes_home_override, reset_hermes_home_override
    from hermes_cli.config import atomic_config_replace
    from hermes_cli.config_backend import read_config_doc
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=Path(get_hermes_home()))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    token = set_hermes_home_override(str(args.home.resolve()))
    try:
        path = args.home / "config.yaml"
        before = read_config_doc(path) or {}
        after, changes = migrate_document(before)
        changes += migrate_stores(args.home, _alias_routes(after), dry_run=args.dry_run)
        if not args.dry_run and before != after:
            atomic_config_replace(path, after)
        print("DRY RUN" if args.dry_run else "APPLIED")
        print("\n".join(changes) if changes else "No changes.")
        return 0
    finally:
        reset_hermes_home_override(token)


if __name__ == "__main__":
    raise SystemExit(main())
