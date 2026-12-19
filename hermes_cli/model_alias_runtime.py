"""Live references to upstream model_aliases at persisted route boundaries."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping


def user_alias_table(cfg: Any, reserved: Any = ()) -> dict[str, tuple[str, Any]]:
    """``{lowercased name: (section, raw entry)}`` for the user's direct aliases, in the ONE precedence
    every reader uses (``model_switch._load_direct_aliases`` for the live pick, ``alias_credential_on_disk``
    for persistence): a ``model_aliases`` entry with a ``model`` overrides a *reserved* (built-in) name and
    a case-variant spelling listed before it; a ``model.aliases`` entry fills only a name nothing claimed
    yet, its first spelling winning. ``section`` is ``"model_aliases"`` or ``"model.aliases"``."""
    table: dict[str, tuple[str, Any]] = {}
    if not isinstance(cfg, dict):
        return table
    top = cfg.get("model_aliases")
    for name, entry in (top.items() if isinstance(top, dict) else ()):
        if isinstance(entry, dict) and entry.get("model", ""):
            table[str(name).strip().lower()] = ("model_aliases", entry)
    model_cfg = cfg.get("model")
    nested = model_cfg.get("aliases") if isinstance(model_cfg, dict) else None
    for name, value in (nested.items() if isinstance(nested, dict) else ()):
        key = str(name).strip().lower()
        if key and key not in table and key not in reserved and (
                (isinstance(value, dict) and str(value.get("model") or "").strip())
                or (isinstance(value, str) and value.strip())):
            table[key] = ("model.aliases", value)
    return table


class ModelAliasError(ValueError):
    """A stored alias no longer identifies a usable route."""


@dataclass(frozen=True)
class AliasRoute:
    name: str = ""
    provider: str = ""
    model: str = ""
    reasoning_effort: Any = ""
    base_url: str = ""
    api_key: str = ""


def normalize_route_reasoning_effort(value: Any) -> Any:
    from hermes_constants import parse_reasoning_effort
    if value is None or value is True or value == "" or value == {}:
        return ""
    parsed = parse_reasoning_effort(value)
    if parsed is None:
        raise ModelAliasError(f"Unknown reasoning effort {value!r}")
    if not parsed["enabled"]:
        return "none"
    return parsed if isinstance(value, dict) else parsed["effort"]


def alias_name(value: Any, config: Mapping[str, Any] | None = None) -> str | None:
    """Only upstream's explicitly authored labels are references, never @ syntax."""
    if not isinstance(value, str) or not value.strip():
        return None
    from hermes_cli.model_switch import _load_direct_aliases
    key = value.strip().lower()
    return key if key in _load_direct_aliases(dict(config or {})) else None


def alias_names(config: Mapping[str, Any] | None) -> list[str]:
    """The aliases ``/model`` resolves (``model_aliases`` plus ``model.aliases``), from the same loader."""
    from hermes_cli.model_switch import _load_direct_aliases
    return sorted(_load_direct_aliases(dict(config or {})))


def unknown_alias_message(value: Any, names: list[str]) -> str:
    known = f"Use one of: {', '.join(names)}" if names else "No model aliases are configured"
    return f"unknown model alias {value!r}. {known} (model_aliases in config.yaml)."


def card_model_alias(value: str, config: Mapping[str, Any] | None = None) -> str | None:
    """The stored form of a Kanban card's model pin when it names an alias (``@<key>``), else None.

    A configured alias name (case-insensitive) or ``@name`` is an alias. The stored ``@`` marks the
    pin as an alias for good: dispatch resolves it or blocks the card, and a raw id is never read as
    an alias added later. An unconfigured ``@name`` is refused here.
    """
    if config is None:
        from hermes_cli.config import load_config_readonly
        config = load_config_readonly() or {}
    names = alias_names(config)
    key = value.strip().lower()
    if key.removeprefix("@") in names:
        return "@" + key.removeprefix("@")
    if key.startswith("@"):
        raise ModelAliasError(unknown_alias_message(value, names))
    return None


def card_launch_route(model: str | None, provider: str | None, reasoning: str | None,
                      config: Mapping[str, Any]) -> tuple[dict[str, str], AliasRoute | None]:
    """Session create fields for a card's pin, resolved from the owner's current config, and the
    alias route when the card pinned one.

    A card pinned to ``@<alias>`` (no ``provider_override``) runs the alias's live model, provider,
    endpoint and default reasoning effort; the card's own effort wins. An alias the config no longer
    defines raises ``ModelAliasError``. A raw id passes through as given.
    """
    fields = {"model": model, "provider": provider, "reasoning": reasoning}
    route = None
    if model and not provider and model.startswith("@"):
        if model[1:] not in alias_names(config):
            raise ModelAliasError(unknown_alias_message(model, alias_names(config)))
        route = resolve_model_alias(model[1:], config, required=True)
        fields.update(model=route.model, provider=route.provider, base_url=route.base_url)
        if not reasoning and isinstance(route.reasoning_effort, str):
            fields["reasoning"] = route.reasoning_effort
    return {name: value for name, value in fields.items() if value}, route


def resolve_model_alias(value: Any, config: Mapping[str, Any] | None = None, *, required: bool = False) -> AliasRoute:
    """Resolve from the request's current config snapshot without expanding saved config."""
    cfg = dict(config or {})
    key = str(value or "").strip().lower()
    from hermes_cli.model_switch import _load_direct_aliases
    alias = _load_direct_aliases(cfg).get(key)
    if alias is None:
        if required or re.fullmatch(r"@[A-Za-z0-9_-]+", key):
            raise ModelAliasError(f"Unknown model alias {value!r}. Define it in model_aliases.")
        model_cfg = cfg.get("model")
        provider = str(model_cfg.get("provider") or "") if isinstance(model_cfg, Mapping) else ""
        return AliasRoute(provider=provider, model=str(value or "").strip())
    aliases = cfg.get("model_aliases")
    entry = next((v for k, v in aliases.items() if str(k).strip().lower() == key
                  and isinstance(v, Mapping)), {}) if isinstance(aliases, Mapping) else {}
    from hermes_cli.model_switch import resolve_startup_model_route
    resolved = resolve_startup_model_route(key, alias_config=cfg)
    return AliasRoute(key, resolved.provider, resolved.model,
                      normalize_route_reasoning_effort(entry.get("reasoning_effort")), resolved.base_url,
                      api_key=resolved.api_key)


CREDENTIAL_KEYS = ("api_key", "api", "key_env", "api_key_env")
ROUTE_BINDING_KEYS = ("base_url", "api_mode", "transport", *CREDENTIAL_KEYS)


def alias_retargets(route: AliasRoute, provider: Any) -> bool:
    """Whether an alias moves a route to another destination than ``provider`` names.

    An alias with its own endpoint, or one on a different provider, owns the destination and its
    credentials as a bundle. A same-provider alias only renames the model, so the route's own
    endpoint and transport still apply (an alias key replaces only the credential).
    """
    if route.base_url:
        return True
    current = str(provider or "").strip()
    if not current or not route.provider:
        return bool(route.provider)
    from hermes_cli.fallback_config import _normalize_provider_id
    return _normalize_provider_id(current) != _normalize_provider_id(route.provider)


def stale_binding_keys(route: AliasRoute, provider: Any) -> tuple[str, ...]:
    """Fields of the old route an alias must not inherit: all of them on a retarget, the old
    credential when a same-provider alias brings its own key, otherwise none."""
    if alias_retargets(route, provider):
        return ROUTE_BINDING_KEYS
    return CREDENTIAL_KEYS if route.api_key else ()


def expand_alias_entry(entry: Mapping[str, Any], config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Wire form of one fallback entry: an alias name becomes its model, provider and endpoint.

    The entry's own ``reasoning_effort`` wins. An alias with no effort of its own leaves the key
    absent so the walker's per-model/global resolution still applies. A raw model id passes through.
    An alias the config no longer defines is returned as written (validation reports it).
    """
    item = dict(entry or {})
    model = str(item.get("model") or "").strip()
    if not model:
        return item
    try:
        resolved = resolve_model_alias(model, config)
    except ModelAliasError:
        return item
    if not (resolved.name and resolved.model):
        return item
    item["model"] = resolved.model
    # A key or transport for the old destination must never follow an alias retargeted to another
    # host or provider. A same-provider rename keeps the entry's endpoint and transport, and its key
    # unless the alias brings its own.
    for key in stale_binding_keys(resolved, item.get("provider")):
        item.pop(key, None)
    if resolved.provider:
        item["provider"] = resolved.provider
    if resolved.base_url:
        item["base_url"] = resolved.base_url
    if "reasoning_effort" not in item and resolved.reasoning_effort != "":
        item["reasoning_effort"] = resolved.reasoning_effort
    if resolved.api_key:
        item["api_key"] = resolved.api_key
    return item


def resolve_default_route(config: Mapping[str, Any] | None) -> AliasRoute:
    cfg = dict(config or {})
    model = cfg.get("model")
    if isinstance(model, str):
        return resolve_model_alias(model, cfg)
    if not isinstance(model, Mapping):
        return AliasRoute()
    raw = model.get("default") or model.get("model") or ""
    route = resolve_model_alias(raw, cfg)
    if route.name:
        if alias_retargets(route, model.get("provider")):
            return route
        # Same provider: the alias renames the model, and the model section's endpoint stays. Its key
        # stays too unless the alias brings its own.
        return AliasRoute(route.name, route.provider, route.model, route.reasoning_effort,
                          str(model.get("base_url") or ""), route.api_key or str(model.get("api_key") or ""))
    return AliasRoute(provider=str(model.get("provider") or ""), model=route.model,
                      reasoning_effort=normalize_route_reasoning_effort(model.get("reasoning_effort")),
                      base_url=str(model.get("base_url") or ""))


def default_route_or_raw(config: Mapping[str, Any] | None) -> AliasRoute:
    """:func:`resolve_default_route` for readers that must keep working on a malformed alias: an
    alias that fails to resolve yields an empty route, so the caller reads the raw default."""
    try:
        return resolve_default_route(config)
    except ModelAliasError:
        return AliasRoute()


def read_default_route_field(config: Mapping[str, Any], field: str) -> str:
    """A raw default read must not combine a resolved alias with the old route's key or endpoint."""
    model = config.get("model")
    section = model if isinstance(model, Mapping) else {}
    route = resolve_default_route(config)
    if route.name and field in ("model", "provider", "base_url", "api_key"):
        value = getattr(route, field)
    elif route.name and field in stale_binding_keys(resolve_model_alias(route.name, config), section.get("provider")):
        value = ""  # transport fields or the key belong to the old destination
    elif field == "model":
        value = (section.get("default") or section.get("model")) if section else model
    else:
        value = section.get(field)
    return value.strip() if isinstance(value, str) else ""
