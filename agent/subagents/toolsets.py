"""Child toolset resolution for delegate_task: what a child may and may never use."""

from __future__ import annotations

import contextlib
import logging
from typing import List, Optional

from tools.toolsets import RETIRED_CORE_BUNDLES, TOOLSETS, get_toolset, resolve_toolset
from agent.subagents.config import _get_inherit_mcp_toolsets

logger = logging.getLogger("agent.subagents.spawn")  # log-record parity with the origin module

# Tools that children must never have access to
DELEGATE_BLOCKED_TOOLS = frozenset(
    [
        "delegate_task",  # no recursive delegation
        "clarify",  # no user interaction
        "memory",  # no writes to shared MEMORY.md
        "send_message",  # no cross-platform side effects
        "cronjob_manage",  # no scheduling more work in the parent's name
        "desktop_project",  # working directory belongs to the parent
        "fast_mode",  # switches the parent's chat session tier
    ]
)
DEFAULT_TOOLSETS = ["terminal", "file", "web"]

def _is_mcp_toolset_name(name: str) -> bool:
    """Return True for canonical MCP toolsets and their registered aliases."""
    if not name:
        return False
    if str(name).startswith("mcp-"):
        return True
    try:
        from tools.registry import registry
        target = registry.get_toolset_alias_target(str(name))
    except Exception:
        target = None
    return bool(target and str(target).startswith("mcp-"))

def _expand_parent_toolsets(parent_toolsets: set) -> set:
    """Add every toolset whose tools are a subset of the parent's tools: a parent on a composite like ``hermes-cli``
    must still let a child request ``web``/``terminal``; bare name intersection would reject them. Both sides use
    the RESOLVED static surface: a composite's ``includes`` (``debugging`` -> ``web``/``file``, ``safe``) are tools
    the parent genuinely holds, and the child never gains a tool the parent lacks."""
    # A ``hermes-<platform>`` bundle of a platform that left core is in no listing but still resolves for a saved
    # selection (``get_toolset``, read once so a plugin reload cannot drop it mid-way): the parent holds its tools
    # and its ``includes``. An MCP alias named ``hermes-*`` is not one and never counts toward a built-in toolset.
    left_core = [spec for name in parent_toolsets if name not in TOOLSETS and name.startswith("hermes-")
                 and not _is_mcp_toolset_name(name) and (spec := get_toolset(name)) is not None]
    parent_tool_names = {
        t for ts_name in parent_toolsets if ts_name in TOOLSETS for t in resolve_toolset(ts_name, include_registry=False)
    } | {t for spec in left_core for t in spec["tools"]} | {
        t for spec in left_core for part in spec["includes"] for t in resolve_toolset(part)}
    expanded = set(parent_toolsets) | {part for spec in left_core for part in spec["includes"]}
    if parent_tool_names:
        expanded.update(
            # A retired ``hermes-<platform>`` bundle counts like a built-in one: on main it was in TOOLSETS.
            ts_name for ts_name in (*TOOLSETS, *RETIRED_CORE_BUNDLES)
            if ts_name not in expanded
            and (resolved := resolve_toolset(ts_name, include_registry=False))
            and set(resolved).issubset(parent_tool_names)
        )
    return expanded

def _strip_blocked_tools(toolsets: list[str]) -> list[str]:
    """Remove toolsets whose tools are ALL blocked (derived from DELEGATE_BLOCKED_TOOLS so the two can't drift) plus
    composite toolsets children must never get (``delegation``, ``kanban``)."""
    blocked_toolset_names = {"delegation", "kanban"} | {
        name
        for name in TOOLSETS
        if (resolved_tools := resolve_toolset(name, include_registry=False))
        and all(tool in DELEGATE_BLOCKED_TOOLS for tool in resolved_tools)
    }
    return [t for t in toolsets if t not in blocked_toolset_names]

def _blocked_toolsets_for_role(role: str) -> list[str]:
    """One-tool deny toolsets for the role; passed as ``disabled_toolsets`` so
    blocked names inside mixed bundles are subtracted AFTER composite expansion."""
    blocked_names = set(DELEGATE_BLOCKED_TOOLS)
    if role == "orchestrator":
        blocked_names.discard("delegate_task")
    return sorted(
        name for name, defn in TOOLSETS.items() if defn.get("tools") and set(defn.get("tools", ())).issubset(blocked_names)
    )

def _grants_browser_tools(toolsets: List[str], disabled: List[str]) -> bool:
    """True when the child's toolsets resolve to any ``browser_*`` tool, using the runtime's own selection rules
    (``all``/``*`` selectors, platform bundles that only lose their non-core tools when disabled)."""
    import model_tools

    return any(t.startswith("browser_") for t in model_tools._select_tool_names(list(toolsets), list(disabled), True))


def _child_vision_cfg(cfg: Optional[dict], provider: str, model: str, requested_provider: str = "") -> Optional[dict]:
    """``cfg`` scoped to the child's route: the main route's blanket ``model.supports_vision`` and its
    ``model.provider`` override lookup apply only when the child runs that same provider and model, since both
    describe the main route, not whichever route a delegation picked (the same model name can be served by
    several providers with different capabilities)."""
    if not isinstance(cfg, dict) or not isinstance(model_cfg := cfg.get("model"), dict):
        return cfg
    main_model, main_provider, _ = _main_route(cfg, model_cfg)
    # Most specific identity: a named custom backend is ``provider="custom"`` at runtime but must never match the
    # generic transport. A match pins ``model.provider`` to the child's identity, so an alias that retargeted the main
    # route cannot leave the config's stale provider in the override lookup.
    child_identity = _route_identity(provider, requested_provider)
    if main_model == model and main_provider and main_provider == _provider_key(child_identity):
        return {**cfg, "model": {**model_cfg, "provider": child_identity}}
    return {**cfg, "model": {k: v for k, v in model_cfg.items() if k not in ("supports_vision", "provider")}}


def _main_route(cfg: dict, model_cfg: dict) -> tuple[str, str, str]:
    """The main route as the child runtime sees it: ``(resolved model id, provider key, resolved endpoint)``. An alias in
    ``model.default`` resolves to its model and provider like startup does, and a config that names no provider
    falls back to the live main provider. An empty provider means the route is unknown, which matches nothing."""
    from hermes_cli.model_alias_runtime import ModelAliasError, resolve_default_route

    try:
        route = resolve_default_route(cfg)
    except ModelAliasError:
        route = None
    model = str((route and route.model) or model_cfg.get("model") or model_cfg.get("default") or "").strip()
    provider = _provider_key((route and route.provider) or model_cfg.get("provider"))
    if provider in ("", "auto"):
        from agent.image_routing import _runtime_main
        provider = _provider_key(_route_identity(_runtime_main("provider"), _runtime_main("requested_provider")))
    # A resolved route's empty endpoint is meaningful: an alias that switched providers without a URL runs at the new
    # provider's endpoint, never at the stale ``model.base_url``.
    base_url = str(route.base_url if route is not None else model_cfg.get("base_url") or "").strip()
    return model, provider, base_url


def _route_identity(provider: str, requested_provider: str = "") -> str:
    """The most specific provider identity of a route: the requested name (``custom:b``) over the runtime
    transport (``custom``), except ``auto``, which names no backend and so defers to the resolved provider."""
    requested = str(requested_provider or "").strip()
    return provider if requested.lower() in ("", "auto") else requested


def _provider_key(name: object) -> str:
    """A custom backend and a built-in with the same slug are distinct routes."""
    return str(name or "").strip().lower()


def _vision_route_config(cfg: dict, identity: str, model: str, base_url: str, *, fallback: bool = False) -> Optional[dict]:
    """Expose only the selected provider's evidence, never a namesake or an unrelated endpoint. A fallback without
    its own URL resolves through its provider entry (``resolve_provider_client``), so it lands at the entry's
    endpoint before the main route's."""
    from hermes_cli.providers import get_provider
    from hermes_cli.route_identity import normalize_route_base_url
    from hermes_cli.runtime_provider_custom import _entry_url, named_custom_provider_config_path

    scoped = _child_vision_cfg(cfg, identity, model) or {}
    path = named_custom_provider_config_path(identity, cfg)
    if path:
        entry = cfg[path[0]][path[1]]
    else:
        # Built-in tuning blocks may omit a URL. A shadowed legacy entry is not a tuning block.
        entry = (cfg.get("providers") or {}).get(identity) or {}
    entry_endpoint = _entry_url(entry)
    if not entry_endpoint and identity not in ("custom", "local"):
        with contextlib.suppress(Exception):
            entry_endpoint = getattr(get_provider(identity, allow_network=False), "base_url", None) or ""
    main = scoped.get("model") or {}
    is_main = isinstance(main, dict) and main.get("provider") == identity
    # The main route's endpoint is the alias-resolved one, or the selected provider's own when the route names none.
    main_endpoint = (_main_route(cfg, cfg["model"])[2] or entry_endpoint) if is_main else ""
    if base_url:
        target: Optional[str] = base_url
    elif fallback:
        target = _urlless_fallback_endpoint(identity, entry_endpoint, main_endpoint)
    else:
        target = main_endpoint or entry_endpoint

    def at_target(url: str) -> bool:
        # An unknown endpoint (None) matches no declaration, so only endpoint-independent evidence remains.
        return bool(url) and target is not None and normalize_route_base_url(url) == normalize_route_base_url(target)

    # The main flag and the provider entry each describe one endpoint, so each applies only where the route lands.
    if base_url and not (at_target(main_endpoint) or at_target(entry_endpoint)):
        return None
    # An unknown endpoint could be the one a text-only declaration describes, so any such denial still holds:
    # stripping it would let lower-priority metadata (a catalog default) re-grant the browser.
    if target is None and _denied_on_branch(cfg, identity, model, entry):
        return None
    if is_main and target != "" and not at_target(main_endpoint):
        scoped = {**scoped, "model": {k: v for k, v in main.items() if k not in ("supports_vision", "provider")}}
    if entry_endpoint and not at_target(entry_endpoint):
        entry = {}
    return {**scoped, "providers": {identity: entry}, "custom_providers": []}


def _denied_on_branch(cfg: dict, identity: str, model: str, selected: dict) -> bool:
    """Whether a text-only declaration covers the dedicated branch a URL-less fallback runs on, under any configured
    spelling of that branch (``codex`` and ``openai-codex`` are one route). Other providers never collapse."""
    from agent.auxiliary_client import _LOCAL_SERVER_ALIASES, _normalize_aux_provider
    from agent.image_routing import _coerce_capability_bool, _model_supports_vision_override

    def built_in_branch(name: object) -> str:
        # Mirror resolve_provider_client: a local-server alias name is a named provider, not a branch spelling.
        key = _provider_key(name)
        return "" if not key or key.removeprefix("custom:") in _LOCAL_SERVER_ALIASES else _normalize_aux_provider(key)

    branch = built_in_branch(identity)

    def same(name: object) -> bool:
        return _provider_key(name) == _provider_key(identity) or bool(branch) and built_in_branch(name) == branch

    from agent.model_metadata import strip_codex_context_variant_suffix
    from agent.models_dev import _explicit_model_override, _load_model_overrides
    from hermes_cli.model_normalize import normalize_model_for_provider

    # Route binding normalizes the configured ID before the provider handles picker
    # variants. Keep denials on the original, normalized and wire IDs alike.
    models = {model, normalize_model_for_provider(model, identity)}
    if branch == "openai-codex":
        models.add(normalize_model_for_provider(model, branch))
        models |= {strip_codex_context_variant_suffix(slug) for slug in models}

    def denied(entry: dict) -> bool:
        return any(_model_supports_vision_override(entry.get("models"), slug) is False for slug in models)

    for name in _load_model_overrides(config=cfg):
        if not same(name):
            continue
        for slug in models:
            override = _explicit_model_override(name, slug, config=cfg) or {}
            if _coerce_capability_bool(override.get("supports_vision")) is False:
                return True
    if denied(selected):
        return True
    main = cfg.get("model") or {}
    if isinstance(main, dict) and _coerce_capability_bool(main.get("supports_vision")) is False:
        main_model, main_provider, _ = _main_route(cfg, main)
        if main_model in models and same(main_provider):
            return True
    return any(same(name) and isinstance(entry, dict) and denied(entry)
               for name, entry in (cfg.get("providers") or {}).items())


def _urlless_fallback_endpoint(identity: str, entry_endpoint: str, main_endpoint: str) -> Optional[str]:
    """Where a fallback with no URL lands, by the branch ``resolve_provider_client`` takes for it, or None when
    config cannot tell. A provider without a dedicated branch resolves through its named entry first. A dedicated
    branch (OpenRouter, Nous, Codex, xAI OAuth, bare ``custom``) picks its endpoint at call time from pool rows,
    env overrides or the custom resolver, so no configured endpoint's evidence can be trusted for it."""
    from agent.auxiliary_client import _EXPLICIT_PROVIDER_BRANCHES, _LOCAL_SERVER_ALIASES, _normalize_aux_provider

    name = str(identity or "").strip().lower()
    if _normalize_aux_provider(name) not in _EXPLICIT_PROVIDER_BRANCHES or name.removeprefix("custom:") in _LOCAL_SERVER_ALIASES:
        return entry_endpoint or main_endpoint
    return None


def gate_browser_on_vision(
    child_toolsets: List[str], child_disabled: List[str], requested: Optional[List[str]], fallbacks: Optional[list], *,
    provider: str, model: str, requested_provider: str = "", base_url: str = "",
) -> tuple[List[str], List[str], Optional[list]]:
    """Keep browser work on vision-capable children: ``(toolsets, disabled, fallbacks)``.

    Require positive vision evidence on the primary and every fallback. Without it,
    reject explicit requests and remove inherited browser access.
    """
    from agent.image_routing import _supports_vision_override
    from agent.models_dev import get_model_capabilities
    from hermes_cli.config import load_config_readonly

    cfg = load_config_readonly()

    def sees(route_provider: str, route_model: str, route_requested: str = "", url: str = "",
             fallback: bool = False) -> Optional[bool]:
        identity = _route_identity(route_provider, route_requested)
        scoped = _vision_route_config(cfg, identity, route_model, url, fallback=fallback)
        if scoped is None:
            return False
        # Use the backend throughout. The generic transport may declare opposite capabilities. Every lookup takes
        # the scoped config: an unscoped catalog read would restore a provider entry endpoint matching stripped.
        verdict = _supports_vision_override(scoped, identity, route_model, requested_provider=identity)
        if verdict is None:
            catalog_model = route_model
            if identity.lower() == "openai-codex":  # a -900k picker variant is catalogued under its base slug
                from agent.model_metadata import strip_codex_context_variant_suffix
                catalog_model = strip_codex_context_variant_suffix(route_model)
            with contextlib.suppress(Exception):
                caps = get_model_capabilities(identity, catalog_model, allow_network=False, config=scoped)
                verdict = None if caps is None else caps.supports_vision
        return verdict

    asked = bool(requested and "browser" in requested)
    if not (asked or _grants_browser_tools(child_toolsets, child_disabled)):
        return child_toolsets, child_disabled, fallbacks
    if sees(provider, model, requested_provider, base_url) is not True:
        if asked:
            raise ValueError(
                f"Subagent model {model!r} has no confirmed vision support. Delegated browser work needs a vision-capable model. "
                "Pick a vision-capable model for this task, or do the browser step in this session.")
        logger.info("delegate_task: dropped the inherited browser toolset for child model %s without confirmed vision", model)
        return ([t for t in child_toolsets if t != "browser"], list(dict.fromkeys([*child_disabled, "browser"])),
                fallbacks)
    if not _grants_browser_tools(child_toolsets, child_disabled):
        return child_toolsets, child_disabled, fallbacks
    kept = [f for f in fallbacks or ()
            if isinstance(f, dict) and sees(str(f.get("provider") or ""), str(f.get("model") or ""),
                                           url=str(f.get("base_url") or ""), fallback=True) is True]
    return child_toolsets, child_disabled, (kept or None) if fallbacks else fallbacks


def _resolve_child_toolsets(
    parent_agent, toolsets: Optional[list[str]], effective_role: str
) -> tuple[list[str], list[str]]:
    """``(enabled_toolsets, disabled_toolsets)`` for a child. Children never gain tools the parent lacks: explicit
    ``toolsets`` are intersected with the parent's (composite-expanded) set, else the parent's enabled set is
    inherited. Blocked tools are stripped twice — whole blocked toolsets here, and exact one-tool deny toolsets via
    ``disabled_toolsets`` so blocked names inside mixed bundles (hermes-cli) are subtracted AFTER composite
    expansion and survive registry refreshes. Orchestrators get ``delegation`` re-added unconditionally
    (role-granted, not inherited)."""
    # enabled_toolsets=None means "all tools", so derive from loaded tool names.
    parent_enabled = getattr(parent_agent, "enabled_toolsets", None)
    if parent_enabled is not None:
        parent_toolsets = set(parent_enabled)
    elif parent_agent and hasattr(parent_agent, "valid_tool_names"):
        from tools import schemas as tool_schemas
        parent_toolsets = {
            ts for name in parent_agent.valid_tool_names if (ts := tool_schemas.get_toolset_for_tool(name)) is not None
        }
    else:
        parent_toolsets = set(DEFAULT_TOOLSETS)

    if toolsets:
        expanded_parent = _expand_parent_toolsets(parent_toolsets)
        child_toolsets = [t for t in toolsets if t in expanded_parent]
        if _get_inherit_mcp_toolsets():
            # Append any parent MCP toolsets missing from the narrowed child.
            child_toolsets += [
                name for name in sorted(parent_toolsets) if _is_mcp_toolset_name(name) and name not in child_toolsets
            ]
    elif parent_agent and parent_enabled is not None:
        child_toolsets = parent_enabled
    else:
        child_toolsets = sorted(parent_toolsets) or DEFAULT_TOOLSETS
    child_toolsets = _strip_blocked_tools(child_toolsets)

    raw_parent_disabled = getattr(parent_agent, "disabled_toolsets", None)
    inherited_disabled = (
        [str(name) for name in raw_parent_disabled] if isinstance(raw_parent_disabled, (list, tuple, set)) else []
    )
    if effective_role == "orchestrator":
        inherited_disabled = [name for name in inherited_disabled if name != "delegation"]
        if "delegation" not in child_toolsets:
            child_toolsets.append("delegation")
    child_disabled_toolsets = list(
        dict.fromkeys(inherited_disabled + _blocked_toolsets_for_role(effective_role) + ["kanban"])
    )
    return child_toolsets, child_disabled_toolsets


def child_role(tool_list: Optional[list[str]], *, orchestrator_enabled: bool, child_depth: int, max_spawn: int) -> str:
    """The role a child is built with: an orchestrator when orchestration is on and depth remains, unless it is
    built from an explicit tool list (a route's cap, or a continued child's saved toolsets) that leaves out the
    delegation toolset. One rule for the cap check and the child build."""
    if tool_list and "delegation" not in tool_list:
        return "leaf"
    return "orchestrator" if orchestrator_enabled and child_depth < max_spawn else "leaf"


def route_cap_error(parent_agent, cap: list[str]) -> Optional[str]:
    """Why a route's toolset cap leaves a child of ``parent_agent`` no tool (None when it keeps one): the same
    narrowing and deny subtraction the child gets, so a cap naming only toolsets the parent lacks or disables
    is refused before any child is built."""
    from agent.subagents.config import _get_max_spawn_depth, _get_orchestrator_enabled
    from tools.registry import registry
    from tools.toolsets import _select_tool_names
    role = child_role(cap, orchestrator_enabled=_get_orchestrator_enabled(),
                      child_depth=getattr(parent_agent, "_delegate_depth", 0) + 1, max_spawn=_get_max_spawn_depth())
    enabled, disabled = _resolve_child_toolsets(parent_agent, cap, role)
    # Judge the cap's own toolsets: parent MCP toolsets appended by inherit_mcp_toolsets would otherwise let a cap
    # naming only absent or disabled toolsets pass while the child gets none of what it asked for. Same selection
    # and availability filter the child's tool list is built with (tools/schemas.py).
    capped = [name for name in enabled if name in set(cap)]
    if registry.get_definitions(_select_tool_names(capped, disabled, quiet_mode=True), quiet=True):
        return None
    return (f"none of this route's toolsets ({', '.join(cap)}) gives the subagent a tool in this session "
            "(the parent lacks or disables them, or they are unavailable here). Fix the route's toolsets or pick "
            "another route.")
