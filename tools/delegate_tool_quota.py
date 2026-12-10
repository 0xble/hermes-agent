"""Delegated children's session-start family pick (agent/quota_routing.py).

Each child of a ``delegate_task`` call is its own logical execution, keyed by the parent's owner
key, the call's ``deleg_*`` id and the child index. It is admitted before the child is built, so the
pin and its fence are in place before any fallback chain exists. An explicit task ``model`` alias or
a profile route is an explicit pin and is never managed.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Mapping, Optional

from agent import quota_routing as qr

def _role(task: Mapping[str, Any], route: Any) -> str:
    option = task.get("option")
    if isinstance(option, str) and option:
        return option
    return route.label if isinstance(route.label, str) else ""


def _parent_key(parent_agent: Any) -> tuple[str, ...]:
    key = getattr(parent_agent, "_quota_owner_key", ())
    if key:
        return tuple(key)
    sid = getattr(parent_agent, "session_id", None)
    return ("session", sid) if sid else ()


def _chain(route: Any, task: Mapping[str, Any], config: Mapping[str, Any]) -> qr.MappingChain:
    """The delegation role's mapping chain when it names one, else the child's own single route."""
    from hermes_cli.kanban_mapping import mapping_names
    option = task.get("option")
    if isinstance(option, str) and option in mapping_names(config):
        return qr.chain_for_mapping(option, config, str(route.creds.get("provider") or ""))
    return qr.single_chain(str(route.creds.get("provider") or ""), str(route.creds.get("model") or ""), config, _role(task, route))


def resolve_pin(route: Any, target: qr.Route, parent_agent: Any) -> Any:
    from tools.delegate_tool_routes import route_for_config
    expected = (target.provider, target.model)
    if route is not None and (route.creds.get("provider"), route.creds.get("model")) == expected:
        return route
    cfg = {"provider": target.provider, "model": target.model, "fallback_providers": [], "_model_pinned": True}
    resolved = route_for_config(cfg, parent_agent)
    provider = resolved.creds.get("requested_provider") or resolved.creds.get("provider")
    if (provider, resolved.creds.get("model")) != expected:
        raise qr.RouteRefused(f"Delegation resolver did not preserve the admitted route {target.provider}/{target.model}")
    if route is None:
        return resolved
    return replace(route, creds=resolved.creds, routing_cfg=resolved.routing_cfg, reasoning_effort=target.reasoning_effort)


def admit_child(parent_agent: Any, task: Mapping[str, Any], index: int, route: Any,
                deleg_id: Optional[str]) -> tuple[Any, dict[str, Any]]:
    """``(route, builder kwargs)`` for one child; unchanged when quota routing is off or pinned."""
    from tools.delegate_tool_routes import _full_config
    config = _full_config()
    if not qr.enabled(config):
        return route, {}
    explicit = bool(task.get("model")) or route.profile_home is not None
    role = _role(task, route)
    if explicit:
        return route, {}
    chain = _chain(route, task, config)
    parent_key = _parent_key(parent_agent)
    from agent.runtime_session_store import is_worker_process
    # A worker process's child session is reserved by the gateway owner during build, so its id is
    # unknown here: no session id means no pick (the first entry still installs).
    session_id = None if is_worker_process() else _new_session_id()
    key = (*parent_key, deleg_id, str(index)) if parent_key and deleg_id else ()
    work = qr.Work(qr.Surface.DELEGATION, key, role, session_id, explicit, chain.routes, chain.band)
    db = getattr(parent_agent, "_session_db", None)
    admitted = qr.admit(work, config, db)
    target = qr.require_route(admitted)
    if target is None:
        return route, {}
    pin = qr.agent_pin(admitted, config, key)
    route = resolve_pin(route, target, parent_agent)
    if pin is not None and len(chain.entries) > 1:
        earlier = chain.routes[:chain.index_of(target)]
        pin = replace(pin, skipped=tuple((r.provider, r.model, "provider pacing" if r.lane is qr.Lane.INCLUDED
                                         else "not included") for r in earlier))
        route = replace(route, routing_cfg={**route.routing_cfg, "fallback_providers": chain.fallbacks(target)})
    kwargs: dict[str, Any] = {"quota_admission": pin}
    if session_id:
        kwargs["session_id"] = session_id
    return route, kwargs


def resume_pin(spec: Mapping[str, Any], parent_agent: Any, route: Any = None) -> tuple[qr.AgentPin, Any]:
    """Rebuild the original admission without picking a family or minting another execution id."""
    from tools.delegate_tool_routes import _full_config
    pin = qr.pin_from_payload(spec.get("quota_admission"), _full_config())
    if pin is None or pin.route is None or not qr.Fence(pin.route, pin.config).allows(pin.route.provider, pin.route.model):
        raise qr.RouteRefused("The delegated session's admitted route is no longer available")
    resolved = resolve_pin(route, pin.route, parent_agent)
    request = spec.get("route_request") or resolved.request or {}
    if name := request.get("option"):
        chain = qr.chain_for_mapping(name, pin.config, pin.route.provider)
        resolved = replace(resolved, request=request, routing_cfg={**resolved.routing_cfg,
                           "fallback_providers": chain.fallbacks(pin.route)})
    return pin, resolved


def _new_session_id() -> str:
    from hermes_state_ids import new_session_id
    return new_session_id()
