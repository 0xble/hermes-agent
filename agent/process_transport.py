"""External-process providers (DirectSDK, ACP agents) versus local inference servers.

An external-process provider's ``process://<name>`` base URL has no dots, so ``is_local_endpoint``
reads it as an unqualified LAN host. It is a hosted model behind a child process: there is no shared
server slot to wait out and no local server to probe (#129153). It does keep a local server's
patience, because the child is silent until the model's first token. Every rule here is keyed on the
provider's ``auth_type``, never on the URL.
"""

from __future__ import annotations

from typing import Any


def is_local_server(base_url: Any, provider: Any) -> bool:
    """A local or LAN HTTP server: one request slot, Ollama/llama.cpp probes, local-server copy."""
    from agent.model_metadata import is_local_endpoint
    from hermes_cli.runtime_provider_backends import _is_external_process_provider

    return bool(base_url) and is_local_endpoint(str(base_url)) and not _is_external_process_provider(str(provider or ""))


def endpoint_declares_concurrent_requests(base_url: Any) -> bool:
    """A matching provider entry needs a literal true and no contradictory false.

    A local endpoint serving many requests at once is a proxy/gateway fronting hosted
    models (e.g. a 127.0.0.1 proxy whose *upstream* dial can time out), not a single-slot
    local inference server silently prefilling one request. The title generator keeps its
    own copy of this lookup because it also canonicalises title-pin route identities.
    A config read failure never strips the local grace: it just means no declaration found.
    """
    if not base_url:
        return False
    try:
        from hermes_cli.config import get_compatible_custom_providers, load_config_readonly
        from hermes_cli.route_identity import normalize_route_base_url

        target = normalize_route_base_url(str(base_url))
        declarations = [
            (entry.get("capabilities") or {}).get("concurrent_requests")
            for entry in get_compatible_custom_providers(load_config_readonly())
            if normalize_route_base_url(str(entry.get("base_url") or "")) == target
        ]
    except Exception:  # health: allow BLE001 -- unreadable config keeps today's local behaviour
        return False
    return any(value is True for value in declarations) and not any(value is False for value in declarations)


def is_local_inference_endpoint(base_url: Any) -> bool:
    """A loopback/LAN endpoint that may prefill silently for minutes: local, and not a proxy
    declaring ``concurrent_requests`` (whose silence is a stalled upstream dial instead)."""
    from agent.model_metadata import is_local_endpoint

    return bool(base_url) and is_local_endpoint(str(base_url)) and not endpoint_declares_concurrent_requests(base_url)


def waits_like_local(base_url: Any, provider: Any) -> bool:
    """Silent for minutes before the first token, so the stream detectors use the local ceiling.

    A local proxy declaring ``capabilities.concurrent_requests`` fronts hosted models: its
    silence is an upstream connect/read stall, not a local prefill, so it gets cloud
    patience. Otherwise one dead-upstream attempt could burn the whole 900 s local grace
    before any watchdog cut it (the 2026-12-05/06 all-routes outage). An explicitly
    configured stale/TTFB timeout still wins over either default.
    """
    from hermes_cli.runtime_provider_backends import _is_external_process_provider

    return _is_external_process_provider(str(provider or "")) or is_local_inference_endpoint(base_url)


def implicit_non_stream_stale_timeout(agent: Any, uses_implicit_default: bool) -> float | None:
    """The buffered-call stall budget when the cloud formula does not apply, else None.

    A local inference server with nothing configured gets no kill; a concurrent local proxy gets the
    cloud formula, so a dead upstream is cut at cloud patience. An external process with nothing configured
    gets the request timeout its client is already given, for every model: reasoning floors (240s for
    opus) are for HTTP gateways that idle-kill (#149555). The bound stays finite because a client
    blocked writing a prompt to a child that stopped reading never reaches its own deadline (ACP).
    """
    from hermes_cli.runtime_provider_backends import _is_external_process_provider

    if _is_external_process_provider(str(agent.provider or "")):
        if agent._stale_timeout_is_explicit():
            return None
        from agent.chat_completion_helpers import cap_to_run_budget

        return cap_to_run_budget(agent, agent._resolved_api_call_timeout())
    if uses_implicit_default and is_local_inference_endpoint(getattr(agent, "_base_url", None) or agent.base_url):
        return float("inf")
    return None
