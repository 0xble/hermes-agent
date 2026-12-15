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


def resolve_pin(route: Any, target: qr.Route, parent_agent: Any, *, identity: Any) -> Any:
    from tools.delegate_tool_routes import route_for_config
    expected = (target.provider, target.model)
    if identity is not None and (identity.creds.get("provider"), identity.creds.get("model")) == expected:
        return route
    if route is not None and route.routing_cfg.get("_review_chain"):
        raise qr.RouteRefused("Cannot bind a different quota route without losing the review policy")
    cfg = {"provider": target.provider, "model": target.model, "fallback_providers": [], "_model_pinned": True}
    resolved = route_for_config(cfg, parent_agent)
    provider = resolved.creds.get("requested_provider") or resolved.creds.get("provider")
    if (provider, resolved.creds.get("model")) != expected:
        raise qr.RouteRefused(f"Delegation resolver did not preserve the admitted route {target.provider}/{target.model}")
    if route is None:
        return resolved
    return replace(route, creds=resolved.creds, routing_cfg=resolved.routing_cfg, reasoning_effort=target.reasoning_effort)


def _admission_identity(route: Any, parent: Any, config: Mapping[str, Any]) -> Any:
    """Classify review inheritance without binding new credentials or replacing the review policy."""
    if not route.routing_cfg.get("_review_chain"):
        return route
    creds = route.creds
    model = creds.get("model") or getattr(parent, "model", None)
    provider = creds.get("provider") or getattr(parent, "provider", None)
    requested = creds.get("requested_provider")
    if not (creds.get("provider") or creds.get("base_url") or creds.get("acp_command")):
        requested = getattr(parent, "requested_provider", None)
    # A named endpoint can resolve to generic `custom`. Prefer its own quota
    # rule, but do not drop an applicable runtime-provider rule if none exists.
    if requested and qr.route_for(requested, model, config):
        provider = requested
    return replace(route, creds={**creds, "provider": provider, "model": model})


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
    identity = _admission_identity(route, parent_agent, config)
    chain = _chain(identity, task, config)
    parent_key = _parent_key(parent_agent)
    key = (*parent_key, deleg_id, str(index)) if parent_key and deleg_id else ()
    db = getattr(parent_agent, "_session_db", None)
    from agent.runtime_session_store import RuntimeSessionStore, is_worker_process
    worker = is_worker_process() or isinstance(db, RuntimeSessionStore)
    session_id = None if worker else _new_session_id()
    work = qr.Work(qr.Surface.DELEGATION, key, role, session_id, explicit, chain.routes, chain.band)
    store = None
    if worker:
        admitted, store = _admit_worker_child(work, config, db, parent_agent)
    else:
        admitted = qr.admit(work, config, db)
    try:
        target = qr.require_route(admitted)
        if target is None:
            return route, ({"child_session_db": store} if store is not None else {})
        pin = qr.agent_pin(admitted, config, key)
        route = resolve_pin(route, target, parent_agent, identity=identity)
    except BaseException:
        if store is not None:
            store.close()
        raise
    if pin is not None and len(chain.entries) > 1:
        earlier = chain.routes[:chain.index_of(target) or 0]
        pin = replace(pin, skipped=tuple((r.provider, r.model, "provider pacing" if r.lane is qr.Lane.INCLUDED
                                         else "not included") for r in earlier))
        route = replace(route, routing_cfg={**route.routing_cfg, "fallback_providers": chain.fallbacks(target)})
    kwargs: dict[str, Any] = {"quota_admission": pin}
    if session_id:
        kwargs["session_id"] = session_id
    if store is not None:
        kwargs["child_session_db"] = store
    return route, kwargs


def _admit_worker_child(work: qr.Work, config: Mapping[str, Any], db: Any, parent_agent: Any,
                        ) -> tuple[qr.Admitted, Any]:
    """A worker cannot mint its child's session: the gateway owner does, at ``child.reserve``. The child's
    pace pick rides that reservation and the owner records it in the same transaction, so a worker's
    fan-out is paced and charged to burst control like any other start. Returns the admission and the
    reserved store (None when the child is not managed or the parent is private)."""
    unmanaged = qr.unmanaged_admission(work, config)
    if unmanaged is not None:
        return unmanaged, None
    from agent.incognito import is_incognito
    from agent.runtime_session_store import RuntimeSessionStore
    private = getattr(parent_agent, "incognito", False) is True or is_incognito(getattr(parent_agent, "session_id", None))
    if not work.key or private or not isinstance(db, RuntimeSessionStore):
        return qr.Admitted(work.default, "no_execution_identity", None), None
    from agent.runtime_session_child import reserve_child_store
    store = reserve_child_store(db, qr.child_request(work, config))
    if store.quota_admission is None:
        return qr.Admitted(work.default, "store_down", None), store
    return qr.child_admitted(store.quota_admission), store


def resume_pin(spec: Mapping[str, Any], parent_agent: Any, route: Any = None) -> tuple[qr.AgentPin, Any]:
    """Rebuild the original admission without picking a family or minting another execution id."""
    from tools.delegate_tool_routes import _full_config
    pin = qr.pin_from_payload(spec.get("quota_admission"), _full_config())
    if pin is None or pin.route is None or not qr.Fence(pin.route, pin.config).allows(pin.route.provider, pin.route.model):
        raise qr.RouteRefused("The delegated session's admitted route is no longer available")
    identity = _admission_identity(route, parent_agent, pin.config) if route is not None else None
    resolved = resolve_pin(route, pin.route, parent_agent, identity=identity)
    # Preserve even the default {} request for a subsequent durable continue.
    if isinstance(spec.get("route_request"), dict):
        resolved = replace(resolved, request=spec["route_request"])
    request = resolved.request or {}
    if name := request.get("option"):
        chain = qr.chain_for_mapping(name, pin.config, pin.route.provider)
        resolved = replace(resolved, routing_cfg={**resolved.routing_cfg,
                           "fallback_providers": chain.fallbacks(pin.route)})
    return pin, resolved


def _new_session_id() -> str:
    from hermes_state_ids import new_session_id
    return new_session_id()
