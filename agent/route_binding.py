"""Bind a provider route onto a live agent in place, and put the primary route back.

``bind_route_entry`` is the fallback chain's swap (client, pool, compressor, reasoning,
extra_body) shared with per-turn routes such as the voice-chat model; ``reinstall_primary_runtime``
is the inverse that ``restore_primary_runtime`` runs once its gates pass.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Dict, NamedTuple, Optional, Tuple

from utils import base_url_host_matches

logger = logging.getLogger(__name__)


def _close_failed_route_client(agent: Any, client: Any) -> None:
    if client is None:
        return
    close = getattr(agent, "_close_openai_client", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close(client, reason="failed_route_bind", shared=False)
        return
    with contextlib.suppress(Exception):
        client.close()


def _route_metadata_config() -> dict[str, Any]:
    """Project before expansion, so an endpoint lookup cannot resolve API keys.

    Raw config is used only as input to this metadata view, not as routing policy:
    apply the same root normalization, env expansion and managed overlay order.
    """
    from hermes_cli import config as cfg
    from hermes_cli.config_providers import _CAMEL_ALIASES
    from hermes_cli.runtime_provider_custom import ENTRY_URL_KEYS

    # Every endpoint spelling runtime resolution accepts, including camelCase aliases the legacy
    # normalizer maps onto them; dropping one leaves the identity empty and the alias unexcluded.
    endpoint_keys = {*ENTRY_URL_KEYS, *(camel for camel, key in _CAMEL_ALIASES.items() if key in ENTRY_URL_KEYS)}

    def project(source):
        if not isinstance(source, dict):
            return {}
        fields = {'name', 'provider_key', 'enabled', 'api_mode', 'transport', *endpoint_keys}
        def entry(value):
            return {k: v for k, v in value.items() if k in fields} if isinstance(value, dict) else value
        result = {}
        providers = source.get('providers')
        if 'providers' in source:
            result['providers'] = {k: entry(v) for k, v in providers.items()} if isinstance(providers, dict) else providers
        custom = source.get('custom_providers')
        if 'custom_providers' in source:
            result['custom_providers'] = [entry(v) for v in custom] if isinstance(custom, list) else custom
        normalized = cfg._normalize_root_model_keys(source)
        model = normalized.get('model')
        if 'model' in normalized:
            result['model'] = {'base_url': model.get('base_url', '') if isinstance(model, dict) else ''}
        return result

    user = cfg._expand_env_vars(project(cfg.read_raw_config_readonly()))
    managed = cfg.managed_scope.load_managed_config()
    return cfg._deep_merge(user, cfg._expand_env_vars(project(managed))) if managed else user


def resolve_route_identity(entry: dict[str, Any]):
    """Resolve only non-secret endpoint metadata; never activate a client.

    Explicit route overrides win over named-provider definitions, which win
    over static provider defaults. Unresolvable/dynamic routes remain unknown
    rather than guessing a shared domain and skipping a potentially good route.
    """
    from agent.backend_identity import BackendIdentity
    from hermes_cli.runtime_provider import _get_named_custom_provider

    provider = str(entry.get('provider') or '').strip()
    model = str(entry.get('model') or '').strip()
    base_url = str(entry.get('base_url') or '').strip()
    if not base_url:
        config = _route_metadata_config()
        named = _get_named_custom_provider(provider, config=config, resolve_credentials=False)
        if named:
            base_url = str(named.get('base_url') or '').strip()
        elif provider in {'custom', 'local/custom'}:
            from agent.secret_scope import get_secret
            model_config = config.get('model') or {}
            base_url = str(model_config.get('base_url') or get_secret('OPENAI_BASE_URL', '') or '')
        else:
            from hermes_cli.providers import get_provider
            definition = get_provider(provider, allow_network=False)
            if definition:
                from agent.secret_scope import get_secret
                base_url = str(get_secret(definition.base_url_env_var, '') or '').strip() \
                    if definition.base_url_env_var else ''
                base_url = base_url or definition.base_url
    return BackendIdentity.build(provider=provider, model=model, base_url=base_url)


class RouteEntryClient(NamedTuple):
    """What the fallback swap builds for an entry. ``client`` is None when the provider has no
    usable client; ``model`` is normalized for the provider (a MoA entry keeps its preset name)."""

    client: Any
    model: str
    api_mode_explicit: bool
    api_mode: str
    pool_choice: Any = None  # hermes_cli.runtime_provider.PoolChoice: the pool entry whose key the client carries


def resolve_route_entry_client(entry: dict[str, Any], provider: str, model: str, *,
                               raw_codex: bool = True) -> RouteEntryClient:
    """The client :func:`bind_route_entry` binds for ``entry``, shared with ``hermes fallback check
    --live`` so a readiness probe talks to exactly what the swap would. ``raw_codex=False`` returns
    the chat-completions adapter for Codex/Responses providers. A registry API-key provider's key
    comes from its credential pool the way a direct pick takes it; the pool is not touched until the
    caller commits ``pool_choice``."""
    from agent.auxiliary_client import resolve_provider_client
    from agent.chat_completion_helpers import _fallback_api_mode_hint
    from hermes_cli.fallback_config import resolve_entry_api_key
    from hermes_cli.runtime_provider import PoolChoice
    # Pass the entry's base_url/api_key so custom endpoints (Ollama Cloud) resolve instead
    # of falling through to OpenRouter defaults.
    base_url_hint = (entry.get("base_url") or "").strip() or None
    api_key_hint = resolve_entry_api_key(entry)
    api_mode_explicit, api_mode = _fallback_api_mode_hint(entry, provider, base_url_hint)
    # Ollama Cloud: OLLAMA_API_KEY from env when the entry has no key. Host match, not
    # substring — GHSA-76xc-57q6-vm5m.
    if base_url_hint and base_url_host_matches(base_url_hint, "ollama.com") and not api_key_hint:
        from agent.secret_scope import get_secret
        api_key_hint = get_secret("OLLAMA_API_KEY") or None
    choice = PoolChoice(model) if provider != "moa" else None  # MoA keys stay with the preset's own resolution
    client, _resolved_model = resolve_provider_client(
        provider, model=model, raw_codex=raw_codex, explicit_base_url=base_url_hint, explicit_api_key=api_key_hint,
        api_mode=api_mode, pool_choice=choice)
    if client is not None and provider != "moa":
        try:
            from hermes_cli.model_normalize import normalize_model_for_provider
            model = normalize_model_for_provider(model, provider)
        except Exception as norm_err:  # health: allow BLE001 -- a bad catalog entry keeps the raw id
            logger.warning("Could not normalize fallback model %r for provider %r: %s", model, provider, norm_err)
    return RouteEntryClient(client, model, api_mode_explicit, api_mode, choice if client is not None else None)


class RouteBind(NamedTuple):
    """``bound`` is ``bind_route_entry``'s result; ``refusal`` says why it is None."""

    bound: Optional[tuple[str, str]]
    # "pinned": the session's model pin refused a different model. "fenced": the quota fence refused
    # the route. "no_client": the provider has no usable client. Only "no_client" is a broken route.
    refusal: Optional[str] = None


def bind_route_entry(agent: Any, entry: dict[str, Any], provider: str, model: str, *,
                     commit_pool_choice: bool = True, explicit_switch: bool = False) -> Optional[tuple[str, str]]:
    """Swap ``agent`` onto ``entry`` (a fallback-chain-shaped dict). Returns ``(old_model,
    old_provider)``, or None when the route was not bound (``try_bind_route_entry`` says why).
    Sets ``_fallback_activated`` so the next turn's ``restore_primary_runtime`` reverts it; raises
    on a failed swap. ``commit_pool_choice=False`` leaves the pool's pick uncounted in
    ``agent._route_pool_choice`` for a caller that may still refuse the route (it calls
    ``.commit()`` once it keeps it)."""
    return try_bind_route_entry(agent, entry, provider, model, commit_pool_choice=commit_pool_choice,
                                explicit_switch=explicit_switch).bound


def try_bind_route_entry(agent: Any, entry: dict[str, Any], provider: str, model: str, *,
                         commit_pool_choice: bool = True, explicit_switch: bool = False) -> RouteBind:
    """``bind_route_entry`` plus the reason a route was not bound, so a policy refusal (model pin,
    quota fence) is not reported or cached as an unconfigured provider."""
    from agent.quota_routing import recovery_allowed
    if not explicit_switch and not recovery_allowed(agent, provider, model):
        return RouteBind(None, "fenced")
    pinned = getattr(agent, "_pinned_fallback_model", None)
    if not explicit_switch and isinstance(pinned, str) and pinned:
        from hermes_cli.fallback_config import same_fallback_model
        if not same_fallback_model(pinned, model) and not getattr(agent, "_billing_fallback_attempt", False):
            return RouteBind(None, "pinned")

    from agent.chat_completion_helpers import (
        _fallback_api_mode_resolved, _rebind_fallback_credential_pool,
        _reresolve_fallback_reasoning_config, _rescope_fallback_extra_body, _update_fallback_context_compressor,
    )
    # raw_codex=True: the main agent needs direct responses.stream() access for Codex providers.
    route = resolve_route_entry_client(entry, provider, model)
    client, model, api_mode_explicit, api_mode = route.client, route.model, route.api_mode_explicit, route.api_mode
    if client is None:
        return RouteBind(None, "no_client")
    if provider == "moa":
        # A MoA entry means the preset itself, exactly like ``provider: moa`` in config. The client
        # is the preset's aggregator and only proves the preset resolves; bind the facade with the
        # same pins every other MoA build site uses (#112525, #112623).
        base_url, api_mode = "moa://local", "chat_completions"
    else:
        base_url = str(client.base_url)
        from hermes_cli.providers import is_actual_route
        if is_actual_route(provider, base_url):
            api_mode = "chat_completions"
        elif not api_mode_explicit and api_mode == "chat_completions":
            api_mode = _fallback_api_mode_resolved(agent, provider, model, base_url)

    if not explicit_switch and not recovery_allowed(agent, provider, model):
        if client is not getattr(agent, "client", None):
            _close_failed_route_client(agent, client)
        return RouteBind(None, "fenced")
    if (
        not explicit_switch
        and isinstance(pinned, str)
        and pinned
        and not same_fallback_model(pinned, model)
        and not getattr(agent, "_billing_fallback_attempt", False)
    ):
        if client is not getattr(agent, "client", None):
            _close_failed_route_client(agent, client)
        return RouteBind(None, "pinned")

    from agent.route_verdicts import reset_route_verdicts, save_primary_route_verdicts
    save_primary_route_verdicts(agent)  # before the swap: stamped with the endpoint that earned them
    old_model, old_provider, old_base_url = agent.model, agent.provider, agent.base_url
    # Everything below mutates the live route; a failure restores the exact pre-bind objects so
    # the caller never keeps a half-bound route pointing at a closed candidate client.
    from agent.fallback_route_recovery import _capture_route_state
    pre_bind = _capture_route_state(agent)
    # The explicit-key markers are set before the install and are not in the route snapshot.
    for name in ("_explicit_route_api_key", "_explicit_route_entry"):
        if hasattr(agent, name):
            pre_bind[name] = getattr(agent, name)
    # Remember an explicitly configured key so the pre-request Anthropic refresh does not replace it.
    from hermes_cli.fallback_config import resolve_entry_api_key
    agent._explicit_route_api_key = resolve_entry_api_key(entry) or None
    agent._explicit_route_entry = entry  # its key_env is re-read on refresh, so a rotated key follows
    # Clear the per-config context_length override so the new model's own context window is
    # resolved instead of the previous model's stale value (#22387).
    agent._config_context_length = None
    agent.model, agent.provider, agent.requested_provider = model, provider, provider
    agent.base_url, agent.api_mode = base_url, api_mode
    # reasoning_content echo opt-in travels with the active provider; restore_primary_runtime reverts it.
    agent._reasoning_echo_flag = bool(entry.get("reasoning_echo", False))
    if hasattr(agent, "_transport_cache"):
        agent._transport_cache.clear()
    reset_route_verdicts(agent)

    choice = agent._route_pool_choice = route.pool_choice
    compressor = getattr(agent, "context_compressor", None)
    compressor_state = dict(vars(compressor)) if compressor is not None else None
    try:
        _rebind_fallback_credential_pool(agent, provider, model, choice.pool if choice is not None else None)
        if provider == "moa":
            from agent.moa_loop import bind_moa_runtime
            bind_moa_runtime(agent, model)
        else:
            from agent.client_lifecycle import _swap_fallback_clients
            _swap_fallback_clients(agent, client, provider, model, base_url, api_mode)
        # Only once the fallback client is installed: ``try_recover_primary_transport`` skips an
        # "active" fallback, so a failed install must leave the primary's deferred rebuild owed.
        agent._fallback_activated = True

        from agent.agent_runtime_helpers import sync_credential_pool_entry_id
        sync_credential_pool_entry_id(agent)

        agent._use_prompt_caching, agent._use_native_cache_layout = agent._anthropic_prompt_cache_policy(
            provider=provider, base_url=base_url, api_mode=api_mode, model=model)
        agent._ensure_lmstudio_runtime_loaded()  # LM Studio: preload before probing context length
        _update_fallback_context_compressor(agent)
        _reresolve_fallback_reasoning_config(agent, entry)
        _rescope_fallback_extra_body(agent, old_model, old_provider, old_base_url)
        if commit_pool_choice and choice is not None:
            choice.commit()
    except Exception:
        # Restore the pre-bind route (retiring clients the swap installed), and close the resolved
        # client too in case the failure came before it became reachable.
        from agent.fallback_route_recovery import _restore_route_state
        installed = getattr(agent, "client", None) is client
        _restore_route_state(agent, pre_bind)  # retires the candidate client if it was installed
        if compressor_state is not None:
            vars(compressor).clear()
            vars(compressor).update(compressor_state)
        if not installed and client is not pre_bind.get("client"):
            _close_failed_route_client(agent, client)
        raise
    # Start the optional stay clock only after the route was successfully bound.
    from time import monotonic
    agent._active_fallback_entry = entry
    agent._fallback_stay_started_at = monotonic()
    return RouteBind((old_model, old_provider))


def reinstall_runtime_snapshot(agent: Any, rt: dict[str, Any]) -> None:
    """Put ``agent`` on the runtime recorded in ``rt`` (a ``_primary_runtime``-shaped snapshot):
    identity, client, caching flags, compressor, reasoning and prompt identity. Credential pool
    and fallback bookkeeping are the caller's. Raises on failure."""
    from agent.agent_runtime_helpers import (
        _apply_primary_runtime_fields, _rebuild_primary_client, _restore_runtime_capabilities,
    )
    _apply_primary_runtime_fields(agent, rt)
    from agent.route_verdicts import reset_route_verdicts
    reset_route_verdicts(agent)
    _restore_runtime_capabilities(agent, rt)
    agent._use_prompt_caching = rt["use_prompt_caching"]
    # Default to native layout for snapshots predating the native-vs-proxy split.
    agent._use_native_cache_layout = rt.get(
        "use_native_cache_layout",
        agent.api_mode == "anthropic_messages" and agent.provider == "anthropic",
    )
    # An operator cache disable (_cache_disabled) must survive snapshot restoration.
    if getattr(agent, "_cache_disabled", False):
        agent._use_prompt_caching = False
        agent._use_native_cache_layout = False
    _rebuild_primary_client(agent, rt, reason="restore_primary")
    agent.context_compressor.update_model(
        model=rt["compressor_model"], context_length=rt["compressor_context_length"],
        base_url=rt["compressor_base_url"], api_key=rt["compressor_api_key"],
        provider=rt["compressor_provider"], api_mode=rt.get("compressor_api_mode", ""),
    )
    # Same rule as fallback activation: refresh an existing verdict only; never-probed sessions stay lazy.
    if getattr(agent, "_compression_feasibility_checked", False) is True:
        from agent.conversation_compression_feasibility import revalidate_compression_feasibility
        revalidate_compression_feasibility(agent)
    # Older snapshots have no reasoning_config; keep the current value.
    saved_reasoning = rt.get("reasoning_config")
    if saved_reasoning is not None:
        agent.reasoning_config = dict(saved_reasoning)
    # Reset the stale-call circuit breaker: its streak measured the route being left.
    from agent.chat_completion_helpers import _reset_stale_streak, rewrite_prompt_model_identity
    _reset_stale_streak(agent)
    # Undo the identity rewrite so the prompt is byte-identical to the stored copy again
    # (prefix cache match).
    rewrite_prompt_model_identity(agent, rt["model"], rt["provider"])


def reinstall_primary_runtime(
    agent: Any, rt: dict[str, Any], primary_provider: str, primary_model: str, matches_primary,
    load_primary_pool, prefetched_pool=None, prefetched: bool = False,
) -> None:
    """Put ``agent`` back on its ``_primary_runtime`` snapshot ``rt`` and clear the fallback state."""
    from agent.agent_runtime_helpers import _rebind_primary_credential_pool
    # A marker is a live pick only while it equals the level it was set with
    # (explicit_parent_reasoning's rule); read it BEFORE the snapshot overwrites that level.
    live_pick = getattr(agent, "reasoning_override", None)
    if live_pick != getattr(agent, "reasoning_config", None):
        live_pick = None
    reinstall_runtime_snapshot(agent, rt)
    if rt.get("explicit_route_entry"):
        # A fallback pool cannot select a replacement for a caller-owned primary key.
        agent._credential_pool = agent._credential_pool_entry_id = None
    else:
        _rebind_primary_credential_pool(
            agent, primary_provider, primary_model, matches_primary, load_primary_pool, prefetched_pool, prefetched
        )
    # Older snapshots have no reasoning_config; an explicit None is a saved default.
    if "reasoning_config" in rt:
        saved_reasoning = rt["reasoning_config"]
        agent.reasoning_config = dict(saved_reasoning) if isinstance(saved_reasoning, dict) else saved_reasoning
        # The explicit pick travels with the level it describes. Fallback activation cleared the
        # marker and set a valid pick aside; a pick re-marked since then (the gateway does every
        # turn) is newer and wins. The primary snapshot can predate either (a live /reasoning,
        # an init-time snapshot), so restore the pick as BOTH level and marker rather than
        # pairing it with the snapshot's stale level.
        saved_pick = getattr(agent, "_pre_fallback_reasoning_override", None)
        pick = live_pick if isinstance(live_pick, dict) else saved_pick
        if isinstance(pick, dict):
            agent.reasoning_config = dict(pick)
            agent.reasoning_override = dict(pick)
        else:
            agent.reasoning_override = None
    agent._pre_fallback_reasoning_override = None
    from agent.route_verdicts import restore_primary_route_verdicts
    restore_primary_route_verdicts(agent, rt)
    agent._fallback_activated = False
    agent._active_fallback_entry = None
    agent._fallback_stay_started_at = None
    agent._fallback_index = 0
    agent._rate_limit_backoff_count = 0
    agent._rate_limited_until = 0
    agent._fallback_episode_cooled = False
