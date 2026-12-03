"""Delegated children's session-start family pick (agent/quota_routing.py).

Each child of a ``delegate_task`` call is its own logical execution, keyed by the parent's owner
key, the call's ``deleg_*`` id and the child index. It is admitted before the child is built, so the
pin and its fence are in place before any fallback chain exists. An explicit task ``model`` alias or
a profile route is an explicit pin and is never managed.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any, Mapping, Optional

from agent import quota_routing as qr

logger = logging.getLogger(__name__)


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


def _default(route: Any, parent_agent: Any, config: Mapping[str, Any]) -> Optional[qr.Route]:
    own = qr.route_for(str(route.creds.get("provider") or ""), str(route.creds.get("model") or ""), config)
    fence = getattr(parent_agent, "_quota_fence", None)
    parent = fence.route if isinstance(fence, qr.Fence) else None
    # A Sol or Claude parent's family carries to an eligible child; a Grok parent's never does.
    if parent is not None and parent.family is not qr.Family.GROK and (own is None or own.family is not parent.family):
        return parent
    return own


def _rerouted(route: Any, target: qr.Route, parent_agent: Any) -> Any:
    from tools.delegate_tool_routes import route_for_config
    cfg = {"provider": target.provider, "model": target.model, "fallback_providers": [], "_model_pinned": True}
    resolved = route_for_config(cfg, parent_agent)
    return replace(route, creds=resolved.creds, routing_cfg=resolved.routing_cfg)


def admit_child(parent_agent: Any, task: Mapping[str, Any], index: int, route: Any,
                deleg_id: Optional[str]) -> tuple[Any, dict[str, Any]]:
    """``(route, builder kwargs)`` for one child; unchanged when quota routing is off or pinned."""
    from tools.delegate_tool_routes import _full_config
    config = _full_config()
    if not qr.enabled(config):
        return route, {}
    explicit = bool(task.get("model")) or route.profile_home is not None
    role = _role(task, route)
    default = _default(route, parent_agent, config)
    parent_key = _parent_key(parent_agent)
    from agent.runtime_session_store import is_worker_process
    # A worker process's child session is reserved by the gateway owner during build, so its id is
    # unknown here: no session id means no Grok admission (the default still installs).
    session_id = None if is_worker_process() else _new_session_id()
    key = (*parent_key, deleg_id, str(index)) if parent_key and deleg_id else ()
    fence = getattr(parent_agent, "_quota_fence", None)
    inherited = fence.route.family if isinstance(fence, qr.Fence) else None
    work = qr.Work(qr.Surface.DELEGATION, key, role, session_id, explicit, default, inherited)
    db = getattr(parent_agent, "_session_db", None)
    admitted = qr.admit(work, config, db, lambda ok: qr.read_quota_state(config, store_ok=ok))
    pin = qr.agent_pin(admitted, config, key)
    if admitted.route is None:
        return route, {}
    current = (str(route.creds.get("provider") or ""), str(route.creds.get("model") or ""))
    if current != (admitted.route.provider, admitted.route.model):
        try:
            route = _rerouted(route, admitted.route, parent_agent)
        except ValueError as exc:
            logger.warning("delegation child %d: quota route %s/%s unresolvable (%s)", index,
                           admitted.route.provider, admitted.route.model, exc)
            return route, {}
    kwargs: dict[str, Any] = {"quota_admission": pin}
    if session_id:
        kwargs["session_id"] = session_id
    return route, kwargs


def _new_session_id() -> str:
    from hermes_state_ids import new_session_id
    return new_session_id()
