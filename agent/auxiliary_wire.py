"""Message hygiene at the resolved auxiliary client boundary."""

from agent.proxy_request_class import apply_aux_request_class
from agent.transports.chat_completions import ChatCompletionsTransport
from hermes_constants import parse_reasoning_effort


def native_reasoning_config(kwargs: dict) -> dict | None:
    """Native adapters also receive named custom profiles' Chat Completions projection."""
    extra = kwargs.get("extra_body")
    if isinstance(extra, dict) and isinstance(extra.get("reasoning"), dict):
        return extra["reasoning"]
    return parse_reasoning_effort(kwargs.get("reasoning_effort"))


def prepare_aux_request(client, kwargs: dict, *, provider: str, api_mode: str | None, task: str | None) -> dict:
    # The SDK client can be shared by several named routes. Keep the profile request-local.
    from agent.auxiliary_client import AsyncCodexAuxiliaryClient, CodexAuxiliaryClient

    if isinstance(client, (CodexAuxiliaryClient, AsyncCodexAuxiliaryClient)) and provider:
        kwargs = {**kwargs, "_aux_provider": provider}
    return apply_aux_request_class(client, prepare_chat_messages(client, kwargs, provider=provider), provider, api_mode, task)


def prepare_chat_messages(client, kwargs: dict, *, provider: str | None = None) -> dict:
    """Sanitize actual Chat Completions SDK requests, not native adapter replay.

    Auxiliary and MoA callers can retain a prepared request before the virtual
    transport sanitizes its copy. The resolved SDK client identifies the wire;
    native Messages/Responses adapters must retain their reasoning sidecars.
    """
    # Probe-mode metadata also imports this module, without an SDK client.
    from openai import AsyncOpenAI, OpenAI

    if not isinstance(client, (OpenAI, AsyncOpenAI)) or "messages" not in kwargs:
        return kwargs
    from agent.reasoning_carriers import shape_wire_carriers

    route = dict(model=kwargs.get("model"), base_url=str(getattr(client, "base_url", "") or ""), provider=provider)
    shaped = shape_wire_carriers(kwargs["messages"], **route)
    messages = ChatCompletionsTransport().convert_messages(shaped, **route)
    return {**kwargs, "messages": messages}


def relay_chat_metadata(metadata: dict) -> dict:
    """Relay metadata for an auxiliary attempt.

    Relay intercepts ``client.chat.completions.create``, so it decodes a chat-completions
    request even when the adapter speaks Responses or Messages to its provider.
    """
    return {**metadata, "api_mode": "chat_completions"}


def record_route_info(
    route_info: dict[str, str] | None, provider: str | None, model: str | None
) -> None:
    """Expose the concrete route selected for one auxiliary call."""
    if route_info is not None:
        route_info["provider"] = provider or "auto"
        route_info["model"] = model or "default"
