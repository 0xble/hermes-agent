"""Request attribution for explicitly opted-in CLIProxyAPI routes."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import httpx

HEADER = "X-Hermes-Request-Class"
# Names the Kanban card a request works for. ``background`` alone also covers chat delegates and
# unrelated cron, so the proxy's card-only floor keys on this header, never on the class.
CARD_HEADER = "X-Hermes-Kanban-Card"
_PROXY_HEADERS = (HEADER, CARD_HEADER)
_HTTP_MODES = {"chat_completions", "codex_responses", "anthropic_messages"}
logger = logging.getLogger(__name__)
_BACKGROUND_ORIGINS = ("cron", "relay", "process", "goal_loop", "kanban")
_BACKGROUND_TASKS = ("compression", "goal_judge", "review")
_AUX_REQUEST_CLASS: ContextVar[str | Callable[[], str] | None] = ContextVar("aux_request_class", default=None)
_KANBAN_CARD: ContextVar[str | None] = ContextVar("kanban_card", default=None)


@contextmanager
def kanban_card_scope(task_id: str):
    """Attribute every unattended proxy request in this context to card ``task_id``: each send,
    retry, fallback and auxiliary call carries the card header the proxy's Kanban reserve keys on.
    Delegates copy the context, so a card's children carry it too; chats, their delegates and cron
    never enter it. The request class, and so proxy pacing, stays the pacing opt-in's decision."""
    token = _KANBAN_CARD.set(str(task_id) or None)
    try:
        yield
    finally:
        _KANBAN_CARD.reset(token)


def _class_for_origin(origin: str | None) -> str:
    return "background" if origin in _BACKGROUND_ORIGINS else "interactive"


@contextmanager
def bind_aux_request_class(request_class: str | Callable[[], str]):
    token = _AUX_REQUEST_CLASS.set(request_class)
    try:
        yield
    finally:
        _AUX_REQUEST_CLASS.reset(token)


def bind_aux_request_origin(origin: str):
    """Bind a critical-path auxiliary call before the main turn starts."""
    return bind_aux_request_class(_class_for_origin(origin))


class _TurnClass:
    """The active turn's class and card attribution, resolved at each auxiliary call."""

    def __init__(self, agent: Any):
        self.agent = agent

    def __call__(self) -> str:
        return turn_request_class(self.agent)

    def card(self) -> str | None:
        return turn_card(self.agent)


def bind_aux_request_turn(agent: Any):
    """Resolve the active turn's class at each auxiliary call, not at turn start."""
    return bind_aux_request_class(_TurnClass(agent))


def _person_steering(agent: Any) -> bool:
    return bool(getattr(agent, "_turn_user_intervened", False)) or getattr(agent, "_turn_origin", None) == "side_question"


def turn_card(agent: Any) -> str | None:
    """The card this turn's requests work for, or None while a person steers it: that is chat."""
    card = _KANBAN_CARD.get()
    return None if card is None or _person_steering(agent) else card


def turn_request_class(agent: Any) -> str:
    """Known autonomous work may be paced until a user intervenes."""
    if getattr(agent, "_turn_user_intervened", False):
        return "interactive"
    fork = getattr(agent, "_turn_origin", None)
    if fork == "side_question":
        return "interactive"
    if fork == "background_review" or getattr(agent, "is_subagent", False) or getattr(agent, "_delegate_depth", 0):
        return "background"
    # Card turns are background only under the pacing opt-in (turn_origin_scope('kanban')).
    return _class_for_origin(getattr(agent, "_turn_provenance", None))


def _strip_on_redirect(request: httpx.Request) -> None:
    present = [name for name in _PROXY_HEADERS if name in request.headers]
    if not present:
        return
    # httpx carries extensions across redirects, but builds fresh headers for each hop.
    # A proxy's HTTP redirect must not forward these headers to a different URL.
    original = request.extensions.setdefault("hermes_request_class_url", request.url)
    if request.url != original:
        for name in present:
            del request.headers[name]


async def _async_strip_on_redirect(request: httpx.Request) -> None:
    _strip_on_redirect(request)


def protect_request_class_redirects(sdk_client: Any) -> None:
    """Keep HTTP redirect behavior intact while containing the proxy-only headers, and drop them
    from the client's configured default headers so only the request class and card scope set them."""
    custom = getattr(sdk_client, "_custom_headers", None)
    if isinstance(custom, dict):
        owned = {name.lower() for name in _PROXY_HEADERS}
        for name in [k for k in custom if isinstance(k, str) and k.lower() in owned]:
            del custom[name]
    client = getattr(sdk_client, "_client", None)
    if client is None:
        return
    if isinstance(client, httpx.AsyncClient):
        hooks = client.event_hooks["request"]
        if _async_strip_on_redirect not in hooks:
            hooks.append(_async_strip_on_redirect)
    elif isinstance(client, httpx.Client):
        hooks = client.event_hooks["request"]
        if _strip_on_redirect not in hooks:
            hooks.append(_strip_on_redirect)


def _enabled_for_route(provider: str, base_url: str) -> bool:
    # Do not infer a proxy from the host, model, or another provider at the same URL.
    if provider in {"", "auto", "custom"} or not base_url.startswith(("https://", "http://")):
        return False
    try:
        from hermes_cli.runtime_provider import load_runtime_config_readonly
        from hermes_cli.runtime_provider_custom import _get_named_custom_provider, _route_key
        from utils import base_url_hostname

        if not base_url_hostname(base_url):
            return False
        entry = _get_named_custom_provider(
            provider, config=load_runtime_config_readonly(), resolve_credentials=False,
        )
        return bool(entry and entry.get("hermes_request_class") is True
                    and _route_key(entry.get("base_url")) == _route_key(base_url))
    except Exception:
        # A scheduling hint must not turn an otherwise usable route into a failed request.
        logger.debug("Skipping request class: unable to verify named provider opt-in", exc_info=True)
        return False


def _with_class(kwargs: dict, request_class: str, card: str | None) -> dict:
    """Set the class, and the card header when the request is unattended work for a Kanban card."""
    owned = {name.lower() for name in _PROXY_HEADERS}
    headers = {k: v for k, v in (kwargs.get("extra_headers") or {}).items() if k.lower() not in owned}
    headers[HEADER] = request_class
    if card:
        headers[CARD_HEADER] = card
    return {**kwargs, "extra_headers": headers}


def apply_turn_request_class(agent: Any, kwargs: dict) -> dict:
    try:
        if agent.api_mode in _HTTP_MODES:
            provider = agent.provider or ""
            if provider == "custom":
                provider = getattr(agent, "requested_provider", "") or ""
            if _enabled_for_route(provider, str(agent.base_url or "")):
                from agent.kanban_defer import apply_retry_owner
                from agent.quota_routing import with_execution_id
                return apply_retry_owner(agent, with_execution_id(agent, _with_class(kwargs, turn_request_class(agent), turn_card(agent))))
    except Exception:
        logger.debug("Skipping primary request class", exc_info=True)
    return kwargs


def apply_aux_request_class(client: Any, kwargs: dict, provider: str, api_mode: str | None, task: str | None) -> dict:
    try:
        if api_mode and api_mode not in _HTTP_MODES:
            return kwargs
        if _enabled_for_route(provider, str(getattr(client, "base_url", "") or "")):
            # Deferred titles can inherit the turn context but do not block its reply.
            if task == "title_generation":
                return _with_class(kwargs, "background", _KANBAN_CARD.get())
            bound = _AUX_REQUEST_CLASS.get()
            card = _KANBAN_CARD.get()
            if isinstance(bound, _TurnClass):
                # A person steering the turn makes its blocking auxiliaries chat: no card floor.
                request_class, card = bound(), bound.card()
            else:
                request_class = bound() if callable(bound) else bound
            return _with_class(kwargs, request_class or ("background" if task in _BACKGROUND_TASKS else "interactive"), card)
    except Exception:
        logger.debug("Skipping auxiliary request class", exc_info=True)
    return kwargs
