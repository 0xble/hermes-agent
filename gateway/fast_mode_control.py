"""Session Fast windows: per-route timer limits and the agent-requested switch.

``/fast`` and the ``fast_mode`` tool share one lifecycle: the session override and its deadline
(``run_config_loaders._set_session_service_tier_override``), the live-agent overlay
(``slash_commands_model._apply_live_service_tier``), lazy expiry, status countdown and the one
expiry notice. This module adds only what they lack: limits that differ per route, and the
tool's request handling.

Timer limits resolve most specific first::

    providers:
      claude-proxy:
        fast_expiry_seconds: 600        # default /fast timer on this route
        fast_max_seconds: 3600          # longest window the tool may request
        models:
          claude-opus-5-5:
            fast_max_seconds: 1800      # one model narrower still

then ``agent.<key>``, then the built-in default. ``0`` disables the deadline or the cap.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Mapping

from agent.fast_mode import fast_mode_base_url, fast_mode_provider_identity

logger = logging.getLogger(__name__)

EXPIRY_KEYS = {"priority": "fast_expiry_seconds", "ultrafast": "ultrafast_expiry_seconds"}
TOOL_TIERS = ("fastest", "fast", "ultrafast", "normal")


def _seconds(raw: Any, where: str) -> float:
    """A non-negative finite number of seconds; anything else warns and reads as ``0``."""
    try:
        if isinstance(raw, bool):
            raise ValueError(raw)
        value = float(raw)
        if value < 0 or not math.isfinite(value):
            raise ValueError(raw)
    except (TypeError, ValueError, OverflowError):
        logger.warning("%s=%r is not a non-negative finite number; using 0", where, raw)
        return 0.0
    return value


def _provider_entry(config: Mapping[str, Any], route: Mapping[str, Any]) -> tuple[str, dict] | None:
    """The ``providers.<name>`` entry behind a session route: by name, else by URL and transport.

    A custom route resolves to ``provider: custom`` plus ``requested_provider: custom:<name>``;
    a bare ``custom`` route is known only by its URL, and several entries often share one proxy
    URL (one per transport), so only an unambiguous URL and transport match counts.
    """
    from hermes_cli.providers import custom_provider_aliases
    from hermes_cli.route_identity import normalize_route_base_url

    providers = config.get("providers") if isinstance(config, Mapping) else None
    if not isinstance(providers, Mapping):
        return None
    wanted = str(fast_mode_provider_identity(route.get("provider"), route.get("requested_provider")) or "").lower()
    if wanted not in {"", "custom", "auto"}:
        for name, entry in providers.items():
            if isinstance(entry, dict) and wanted in custom_provider_aliases(str(name), str(name)):
                return str(name), entry
        return None
    target = normalize_route_base_url(route.get("base_url"))
    if not target:
        return None
    transport = _transport(route.get("api_mode"))
    matches = [
        (str(name), entry) for name, entry in providers.items()
        if isinstance(entry, dict)
        and normalize_route_base_url(entry.get("base_url") or entry.get("url") or entry.get("api")) == target
        and _transport(entry.get("api_mode") or entry.get("transport")) in {"", transport}
    ]
    return matches[0] if len(matches) == 1 else None


def _transport(api_mode: Any) -> str:
    """Canonical transport name; an entry without one matches any route on its URL."""
    from hermes_cli.config_providers import _canonical_api_mode

    return _canonical_api_mode(str(api_mode or ""))


def fast_limit_seconds(config: Mapping[str, Any], key: str, route: Mapping[str, Any] | None = None) -> float:
    """``key`` for this route: model entry, then provider entry, then ``agent``, then the default."""
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    found = _provider_entry(config, route) if route else None
    if found is not None:
        name, entry = found
        model = str((route or {}).get("model") or "")
        models = entry.get("models")
        model_entry = models.get(model) if isinstance(models, Mapping) and model else None
        if isinstance(model_entry, Mapping) and key in model_entry:
            return _seconds(model_entry[key], f"providers.{name}.models.{model}.{key}")
        if key in entry:
            return _seconds(entry[key], f"providers.{name}.{key}")
    agent = config.get("agent") if isinstance(config, Mapping) else None
    if isinstance(agent, Mapping) and key in agent:
        return _seconds(agent[key], f"agent.{key}")
    return float(DEFAULT_CONFIG["agent"][key])


def route_of(model: Any, runtime: Mapping[str, Any] | None) -> dict[str, Any]:
    """The fields that identify a session route for limit lookup."""
    runtime = runtime or {}
    return {"model": model, **{k: runtime.get(k) for k in ("provider", "requested_provider", "base_url", "api_mode")}}


_ROUTE_FIELDS = ("provider", "requested_provider", "base_url", "api_mode", "api_key")


def _serving_route(runner: Any, session_key: str, source: Any) -> tuple[Any, dict[str, Any]]:
    """The route this session's requests use now: the running agent's own (after any in-turn
    fallback), else the route its next turn would resolve."""
    agent = runner._live_agent_for_session_control(session_key)
    if agent is not None:
        runtime = {k: getattr(agent, k, None) for k in _ROUTE_FIELDS}
        runtime["base_url"] = fast_mode_base_url(runtime["api_mode"], runtime["base_url"],
                                                 getattr(agent, "_anthropic_base_url", None))
        return agent.model, runtime
    return runner._resolve_session_agent_runtime(source=source, session_key=session_key, record_notice=False)


def _clock(seconds: float) -> str:
    """12-hour wall clock, built by hand because ``%-I`` is not portable (Windows CRT)."""
    at = time.localtime(time.time() + seconds)
    return f"{at.tm_hour % 12 or 12}:{at.tm_min:02d} {'AM' if at.tm_hour < 12 else 'PM'}"


def _window_seconds(raw: Any) -> float | None:
    """``raw`` minutes as a positive finite number of seconds; None for anything else, including
    a finite minutes value whose seconds overflow."""
    try:
        seconds = float(raw) * 60
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _duration(seconds: float) -> str:
    """Use seconds for sub-minute and non-integral-minute windows, avoiding a false duration."""
    if seconds < 60 or seconds % 60:
        return f"{seconds:g}s"
    return f"{int(seconds // 60)} min"


def _tier_offers(runner: Any, session_key: str, model: Any, runtime: Mapping[str, Any]) -> dict[str, bool | None]:
    """Per static tier, whether this session's next request carries it: the route gate and Codex
    account catalog (``None`` when that catalog can't be read), the transport's own vocabulary
    (codex app-server has no word for ``ultrafast``), and the running agent's record of the route
    refusing a speed tier this session, from Anthropic or the proxy's Codex credit guard
    (``agent.fast_mode.mark_fast_mode_unavailable``)."""
    from agent.codex_service_tiers import route_tier_offer
    from agent.fast_mode import CODEX_TIER_WORDS, STATIC_TIERS
    from hermes_cli.models import resolve_fast_mode_overrides

    kwargs = {"provider": fast_mode_provider_identity(runtime.get("provider"), runtime.get("requested_provider")),
              "base_url": runtime.get("base_url"), "access_token": runtime.get("api_key")}
    offers = {tier: route_tier_offer(model, tier, **kwargs) for tier in EXPIRY_KEYS}
    if _transport(runtime.get("api_mode")) == "codex_app_server":
        offers = {tier: offer if tier in CODEX_TIER_WORDS else False for tier, offer in offers.items()}
    agent = runner._live_agent_for_session_control(session_key)
    if model in (getattr(agent, "_fast_mode_unavailable_models", None) or ()):
        for tier in offers:
            overlay = resolve_fast_mode_overrides(model, provider=kwargs["provider"],
                                                  base_url=kwargs["base_url"], tier=tier) or {}
            if "speed" in overlay or overlay.get("service_tier") in STATIC_TIERS:  # stripped for the session
                offers[tier] = False
    return offers


def request_fast_mode(runner: Any, session_key: str, source: Any, tier: str, minutes: Any) -> dict[str, Any]:
    """Switch this session's tier for a bounded window, the way ``/fast`` does for its timer.

    Returns a result dict; ``error`` is set when nothing changed. Ultrafast never falls back to
    Fast silently, and a route that never receives fast params reports that instead of claiming
    the switch applied.
    """
    from gateway.run import _load_gateway_config
    from hermes_cli.models import fast_mode_route_ignored

    tier = str(tier or "fastest").strip().lower()
    if tier not in TOOL_TIERS:
        return {"error": f"tier must be one of {', '.join(TOOL_TIERS)}."}
    requested_seconds = 0.0 if tier == "normal" else _window_seconds(minutes)
    if requested_seconds is None:
        return {"error": "minutes is required: a positive number of minutes for the fast window."}

    try:
        model, runtime = _serving_route(runner, session_key, source)
    except Exception:  # health: allow BLE001 -- route resolution can fail many ways (credentials, OAuth refresh, config); the tool must report, not switch
        logger.warning("fast_mode could not resolve the session route", exc_info=True)
        return {"error": "Couldn't resolve this session's model route, so nothing was switched."}
    route = route_of(model, runtime)
    # The named custom identity (``requested_provider``) decides opt-in, as the request builders do;
    # the bare ``custom`` adapter would collapse every entry sharing the URL.
    provider = fast_mode_provider_identity(runtime.get("provider"), runtime.get("requested_provider"))
    base_url = runtime.get("base_url")
    if fast_mode_route_ignored(model, provider, base_url):
        return {"error": f"No effect: this route sends {model} without fast-mode parameters, so Fast "
                         "changes nothing here. Nothing was switched."}
    if tier == "normal":
        runner._set_session_service_tier_override(session_key, None)
        runner._apply_live_service_tier(session_key, None)
        return {"success": True, "tier": "normal", "message": "Fast mode is off for this session."}
    offers = _tier_offers(runner, session_key, model, runtime)
    fast, ultrafast = offers["priority"] is True, offers["ultrafast"] is True
    wanted = {"fast": "priority", "ultrafast": "ultrafast"}.get(tier) or ("ultrafast" if ultrafast else "priority")
    if offers[wanted] is None or (tier == "fastest" and not ultrafast and offers["ultrafast"] is None):
        return {"error": f"Couldn't read this account's speed tiers for {model}, so it can't be "
                         "verified that Fast would apply. Nothing was switched; try again shortly."}
    if tier == "ultrafast" and not ultrafast:
        offer = " Fast is; call again with tier=fast to use it." if fast else ""
        return {"error": f"Ultrafast isn't available for {model} on this route.{offer} Nothing was switched.",
                "fast_available": fast}
    if tier == "fast" and not fast or tier == "fastest" and not (fast or ultrafast):
        return {"error": f"{model} has no Fast mode on this route now. Nothing was switched."}
    service_tier = "ultrafast" if tier == "ultrafast" or (tier == "fastest" and ultrafast) else "priority"

    config = _load_gateway_config()
    seconds = requested_seconds
    max_seconds = fast_limit_seconds(config, "fast_max_seconds", route)
    capped = bool(max_seconds) and seconds > max_seconds
    if capped:
        seconds = max_seconds
    try:
        until = _clock(seconds)
    except (OverflowError, ValueError, OSError):  # an uncapped window past the platform's clock range
        return {"error": "minutes is too large for a fast window. Nothing was switched."}

    label = "Ultrafast" if service_tier == "ultrafast" else "Fast"
    message = f"{label} is on for this session until {until} ({_duration(seconds)}), then normal."
    if capped:
        message += (f" Requested {_duration(requested_seconds)}, capped at this route's "
                    f"{_duration(max_seconds)} max.")
    result: dict[str, Any] = {
        "success": True, "tier": service_tier.replace("priority", "fast"), "model": model,
        "minutes": round(seconds / 60, 2), "until": until, "capped": capped, "message": message,
    }
    if capped:
        result["max_minutes"] = round(max_seconds / 60, 2)
    runner._set_session_service_tier_override(session_key, service_tier, expiry_seconds=seconds)
    runner._apply_live_service_tier(session_key, service_tier)
    return result


def end_refused_window(runner: Any, session_key: str | None, agent: Any) -> bool:
    """End the session's Fast window once the turn's agent found Fast refused for its model.

    The agent already dropped the tier and retried at normal speed with 1 notice
    (``agent.fast_mode.mark_fast_mode_unavailable``); without this the session would still report
    Fast with a countdown, and a rebuilt agent would ask the refusing route again.
    """
    from agent.fast_mode import STATIC_TIERS

    if not session_key or agent is None:
        return False
    if getattr(agent, "model", None) not in (getattr(agent, "_fast_mode_unavailable_models", None) or ()):
        return False
    state = runner._peek_session_state(session_key)
    if state is None or state.conversation.service_tier_override not in STATIC_TIERS:
        return False
    runner._set_session_service_tier_override(session_key, None)
    runner._apply_live_service_tier(session_key, None)
    return True
