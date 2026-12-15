"""Which turns the attended-model request-boundary switch must leave alone."""
from __future__ import annotations


def skip_attended_switch(turn, agent, commit):
    """A pending reset takes precedence over a pin, but never over another route owner."""
    signal = getattr(agent, "_attended_model_reset", None)
    if attended_switch_exempt(turn._runner, turn._ctx.source, turn._ctx.session_key, agent):
        if signal is not None:
            signal.clear()
        return True
    if not commit and signal is not None and signal.is_set() is True and not agent._attended_model_reset_applied:
        apply_wait_reset(turn, agent)
        return True
    return isinstance(getattr(agent, "_pinned_fallback_model", None), str)


def apply_wait_reset(turn, agent):
    """Resolve the reset on the owning thread before request assembly, never on the gateway loop."""
    from agent.agent_runtime_helpers import switch_model
    from gateway.run import _load_gateway_config
    from hermes_cli.fallback_config import get_fallback_chain

    runner, ctx = turn._runner, turn._ctx
    home = runner._resolve_profile_home_for_source(ctx.source) if runner.config.multiplex_profiles else None
    config = _load_gateway_config(home / "config.yaml") if home else _load_gateway_config()
    assignment = dict(turn._model_assignment or {}, model_role=None, override=None, had_override=False,
                      scope="session", model_scope="session")
    model, runtime = runner._resolve_session_agent_runtime(
        source=ctx.source, session_key=ctx.session_key, user_config=config, assignment=assignment, record_notice=False,
    )
    effort = runner._resolve_session_reasoning_config(
        source=ctx.source, session_key=ctx.session_key, model=model, user_config=config, assignment=assignment,
    )
    switch_model(agent, model, runtime.get("provider", agent.provider), runtime.get("api_key", ""),
                 runtime.get("base_url", ""), runtime.get("api_mode", ""), runtime.get("capabilities"))
    agent._pinned_fallback_model = model if runtime.get("model_pinned") else None
    runner._apply_fallback_chain_to_agent(agent, get_fallback_chain(config))
    agent._gateway_attended_chain_decision = None
    agent.reasoning_config = effort
    agent.reasoning_override = assignment.get("reasoning_override")
    agent._pre_fallback_reasoning_override = None
    agent._gateway_attended_decision_key = agent._gateway_attended_applied_key = None
    turn._model_assignment = assignment
    agent._attended_model_reset_applied = True


def attended_switch_exempt(runner, source, session_key, agent) -> bool:
    """Return True when the attended route must not rewrite this agent's request.

    Each owner below resolves its own route, and attended chat state must never replace it:
    a launch-policy session resolves its own frozen or followed route and effort, subagents and
    auxiliary agents inherit their parent's explicit choice, and a session pending bulk reset is
    about to be replaced.
    """
    from gateway.session_policy import policy_for_source
    if policy_for_source(runner, source) is not None:
        return True
    if getattr(agent, "is_subagent", False) or getattr(agent, "_is_auxiliary", False):
        return True
    return session_key in (getattr(runner, "_bulk_reset_pending_sessions", set()) or set())


def route_owner(provider, requested_provider) -> str:
    """The named owner of a route: ``custom:<name>`` for a named provider resolved to the bare
    ``custom`` class, else the provider itself (``effective_runtime_provider``'s rule)."""
    from hermes_cli.fallback_config import effective_runtime_provider
    return effective_runtime_provider(
        None, {"provider": provider or "", "requested_provider": requested_provider or ""}).lower()


def keep_route_owner(agent, owner):
    """``switch_model`` collapses a named owner into ``custom``; keep it on the agent and its primary
    snapshot so the next comparison and primary restore see which account is bound."""
    if not owner:
        return
    agent.requested_provider = owner
    snapshot = getattr(agent, "_primary_runtime", None)
    if isinstance(snapshot, dict):
        from agent.custom_entry_pool import SNAPSHOT_OWNER_KEY, runtime_entry_owner
        snapshot["requested_provider"] = owner
        snapshot[SNAPSHOT_OWNER_KEY] = runtime_entry_owner(agent.provider, owner, agent.base_url)


def resolve_boundary_runtime(turn, decision, boundary_config, assignment):
    """The destination route, resolved from the boundary's snapshot only. The caller scopes this
    in ``frozen_runtime_config(boundary_config)`` so provider and credential rungs read the same
    snapshot as the decision and the chain."""
    runner, ctx = turn._runner, turn._ctx
    snapshot = getattr(runner, "_snapshot_session_runtime_state", None)
    if decision.switched_back and callable(snapshot):
        override, last_model, _ = snapshot(ctx.session_key)
        override = (assignment or {}).get("override", override)
        model, runtime, _notice, _cache_model = runner._load_session_agent_runtime(
            runner=runner, source=ctx.source, skey=ctx.session_key, user_config=boundary_config,
            config=getattr(runner, "config", None), override=override,
            last_model=last_model, attended_route=None,
        )
        return model, runtime
    return runner._resolve_session_agent_runtime(
        source=ctx.source, session_key=ctx.session_key, user_config=boundary_config, assignment=assignment,
    )
