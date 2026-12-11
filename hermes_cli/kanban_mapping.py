"""Kanban card mappings: the ``delegation.backends.model_map.options`` role a card names at creation.

A mapping is the same named route subagents pick with ``delegate_task``'s ``option``: a model (usually a
``model_aliases`` name, so retargeting the alias retargets every role that uses it), a reasoning effort and
a fallback chain. A card stores only the name. Dispatch resolves it from the owner's current config, so
editing a mapping retargets every future attempt, and a name the config no longer defines blocks the card
instead of running it on the profile default.

When ``options`` is empty (an install without the model map) cards carry no mapping and run on the
subagent route: ``delegation.model`` with its effort and fallback chain, or the profile's route when unset.
``kanban.default_mapping`` names the mapping for cards created before mappings were required.
``delegation.backends.model_map.redirects`` maps a renamed role's old name to its new one.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

SETTINGS_PATH = "delegation.backends.model_map"


class MappingError(ValueError):
    """A card names no mapping, or one the config does not define."""


# The mapping lint (cost-ordered chains, quality bar) is owned by the model-config card. It plugs in here and
# runs every time a mapping is resolved, so a mapping edited by hand that fails it blocks the session the
# same way an unknown mapping does. A lint returns one message per finding, none when the mapping passes.
MappingLint = Callable[[str, Mapping[str, Any], Mapping[str, Any]], Sequence[str]]
_LINTS: list[MappingLint] = []


def register_lint(lint: MappingLint) -> None:
    if lint not in _LINTS:
        _LINTS.append(lint)


def unregister_lint(lint: MappingLint) -> None:
    if lint in _LINTS:
        _LINTS.remove(lint)


def lint_mapping(name: str, config: Mapping[str, Any] | None) -> None:
    """Raise ``MappingError`` when any registered lint rejects mapping ``name``."""
    entry = mapping_options(config)[name]
    findings = [finding for lint in tuple(_LINTS) for finding in lint(name, entry, config or {})]
    if findings:
        raise MappingError(f"mapping {name!r} fails the mapping lint ({SETTINGS_PATH}.options): " + "; ".join(findings))


@dataclass(frozen=True)
class MappingRoute:
    """What a mapping launches: ``model`` is ``@<alias>`` for an alias (expanded by ``card_launch_route``)
    or a raw id paired with ``provider``. ``fallback_providers`` is None when the mapping declares none."""

    name: str
    model: str
    provider: Optional[str]
    reasoning_effort: Optional[str]
    fallback_providers: Optional[list[Any]]


def _settings(config: Mapping[str, Any] | None) -> Mapping[str, Any]:
    node: Any = config or {}
    for key in SETTINGS_PATH.split("."):
        node = node.get(key) if isinstance(node, Mapping) else None
    return node if isinstance(node, Mapping) else {}


def _text(value: Any) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def mapping_options(config: Mapping[str, Any] | None) -> dict[str, Mapping[str, Any]]:
    """``{name: entry}`` in config order; entries without a name or model, and repeated names, are skipped
    (the delegation plugin warns about them)."""
    settings = _settings(config)
    raw = settings.get("options")
    # A redirected (renamed) role may stay listed for older delegate callers; cards store its new name.
    redirects = settings.get("redirects")
    renamed = {_text(k) for k in redirects} if isinstance(redirects, Mapping) else set()
    options: dict[str, Mapping[str, Any]] = {}
    for entry in raw if isinstance(raw, list) else ():
        if isinstance(entry, Mapping) and _text(entry.get("name")) and _text(entry.get("model")):
            if _text(entry.get("name")) not in renamed:
                options.setdefault(_text(entry.get("name")), entry)
    return options


def mapping_names(config: Mapping[str, Any] | None) -> list[str]:
    return list(mapping_options(config))


def mapping_guide(config: Mapping[str, Any] | None) -> str:
    """One ``name: use when`` line per mapping, for tool schemas and error messages."""
    return "\n".join(f"{name}: {_text(entry.get('description'))}" if _text(entry.get("description")) else name
                     for name, entry in mapping_options(config).items())


def unknown_mapping_message(value: Any, names: list[str]) -> str:
    if not names:
        return f"unknown mapping {value!r}: no mappings are configured ({SETTINGS_PATH}.options)."
    return f"unknown mapping {value!r}. Pick one of: {', '.join(names)} ({SETTINGS_PATH}.options)."


def canonical_mapping(value: Any, config: Mapping[str, Any] | None) -> str:
    """The configured mapping *value* names, following redirects for a renamed role (a redirect
    chain is followed to its end; a cycle stops at the first repeated name)."""
    options = mapping_options(config)
    redirects = _settings(config).get("redirects")
    redirects = redirects if isinstance(redirects, Mapping) else {}
    key = _text(value)
    seen: set[str] = set()
    while key not in options and key in redirects and key not in seen:
        seen.add(key)
        key = _text(redirects.get(key)) or key
    if key in options:
        return key
    raise MappingError(unknown_mapping_message(value, list(options)))


def required_mapping(value: Any, config: Mapping[str, Any] | None) -> Optional[str]:
    """Creation rule: with mappings configured a card must name one (returned canonical); without any,
    a card carries none (None) and naming one is an error."""
    names = mapping_names(config)
    if not names:
        if _text(value):
            raise MappingError(unknown_mapping_message(value, names))
        return None
    if not _text(value):
        raise MappingError(
            "mapping is required: name the role whose model, effort and fallbacks run this card. "
            f"Pick one of ({SETTINGS_PATH}.options):\n{mapping_guide(config)}")
    return canonical_mapping(value, config)


def mapping_route(value: Any, config: Mapping[str, Any] | None) -> MappingRoute:
    name = canonical_mapping(value, config)
    lint_mapping(name, config)
    return _route(name, mapping_options(config)[name], config)


def delegation_route(config: Mapping[str, Any] | None) -> Optional[MappingRoute]:
    """The subagent route (``delegation.model``, its effort and chain), or None when no model is set."""
    entry = (config or {}).get("delegation")
    if not isinstance(entry, Mapping) or not _text(entry.get("model")):
        return None
    return _route("delegation", entry, config)


def _route(name: str, entry: Mapping[str, Any], config: Mapping[str, Any] | None) -> MappingRoute:
    model = _text(entry.get("model"))
    from hermes_cli.model_alias_runtime import alias_name
    alias = alias_name(model, config)
    effort = _text(entry.get("reasoning_effort")) or None
    chain = entry.get("fallback_providers")
    return MappingRoute(name=name, model=f"@{alias}" if alias else model,
                        provider=None if alias else (_text(entry.get("provider")) or None),
                        reasoning_effort=effort, fallback_providers=list(chain) if isinstance(chain, list) else None)


def default_mapping(config: Mapping[str, Any] | None) -> Optional[str]:
    kanban = (config or {}).get("kanban")
    value = kanban.get("default_mapping") if isinstance(kanban, Mapping) else None
    return _text(value) or None


def decomposed_mapping(child_value: Any, root_value: Any,
                       config: Mapping[str, Any] | None) -> tuple[Optional[str], bool]:
    """``(mapping, defaulted)`` for a decomposed child: its own role, else the root's, else (for a root
    from before mappings were required) ``kanban.default_mapping``, recorded as defaulted. Raises when
    the named role no longer exists, or when mappings are configured and nothing names one."""
    options = mapping_options(config)
    for value in (child_value, root_value):
        if _text(value):
            return canonical_mapping(value, config), False
    if not options:
        return None, False
    fallback = default_mapping(config)
    if not fallback:
        raise MappingError(
            "mapping is required: a decomposed child names its own role or inherits the root's. "
            f"Pick one of ({SETTINGS_PATH}.options):\n{mapping_guide(config)}")
    return canonical_mapping(fallback, config), True


def dispatch_mapping(mapping: Optional[str], model_override: Optional[str],
                     config: Mapping[str, Any] | None) -> tuple[Optional[MappingRoute], bool]:
    """``(route, defaulted)`` a claimed card runs on. The card's own mapping when it has one; for a card
    with neither a mapping nor a model override, ``kanban.default_mapping`` (``defaulted`` True). With no
    mappings configured at all, the subagent route (``delegation_route``), else ``None`` (the profile's route).

    A raw ``model_override`` is the explicit escape hatch: it runs the profile's route and never logs
    ``mapping_defaulted``, even when a default is configured. Raises ``MappingError`` when the named
    mapping no longer exists, and when mappings are configured but the card names none and no default is
    set: that card blocks loudly instead of silently running on the profile's model, however it was
    created (a creating process that could not read the roles must not smuggle a card onto ``main``)."""
    if mapping:
        return mapping_route(mapping, config), False
    if model_override:
        return None, False
    fallback = default_mapping(config)
    if not fallback:
        if mapping_options(config):
            raise MappingError(
                f"card has no mapping and kanban.default_mapping is not set: set it to one of "
                f"{SETTINGS_PATH}.options ({', '.join(mapping_names(config))}), name a mapping on the "
                "card, or pin a raw model_override.")
        return delegation_route(config), False
    return mapping_route(fallback, config), True
