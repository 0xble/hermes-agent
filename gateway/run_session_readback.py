"""Detached routing snapshots shared by turn setup and read-only settings inspection."""
from __future__ import annotations

import asyncio
import time
from dataclasses import replace

from gateway.model_pick import model_pick_deadline, resolve_model_role
from gateway.session import sanitize_reasoning_override
from gateway.session_state import ConversationState


def _load_session_settings(runner, *, source, session_key, user_config, conversation, last_model):
    """Read durable inputs and credentials off-loop, changing only the detached conversation."""
    store = runner.session_store
    if conversation.model_override is None:
        conversation.model_override, conversation.model_override_scope = runner._load_session_model_override(session_key)
    if conversation.model_role is None:
        conversation.model_role = store.get_model_role(session_key)
    if conversation.reasoning_override is None:
        conversation.reasoning_override = sanitize_reasoning_override(store.get_reasoning_override(session_key))
        conversation.reasoning_override_scope = store.get_reasoning_override_scope(session_key)
    deadline = model_pick_deadline(conversation.model_override)
    if conversation.model_override_scope == "temporary" and deadline and time.time() >= deadline:
        conversation.model_override = None
    model, runtime, _notice, _cache_model = runner._load_session_agent_runtime(
        source=source, skey=session_key, user_config=user_config, config=runner.config,
        override=conversation.model_override, last_model=last_model,
        model_role=conversation.model_role,
    )
    reasoning = conversation.reasoning_override
    if reasoning is None:
        role = resolve_model_role(conversation.model_role, conversation.model_override, user_config)
        if role and role.model == model and role.reasoning_effort != "":
            from hermes_constants import parse_reasoning_effort
            reasoning = parse_reasoning_effort(role.reasoning_effort)
        else:
            loader = runner._load_reasoning_config
            native = getattr(type(runner), "_load_reasoning_config", None)
            if getattr(loader, "__func__", loader) is getattr(native, "__func__", native):
                reasoning = loader(model, config=user_config) or {}
            else:
                reasoning = loader(model) or {}
    return model, runtime, reasoning


async def read_session_settings(runner, *, source, session_key, user_config):
    """Snapshot live state on its owning loop. Never hydrate, expire, or commit a turn."""
    while True:
        state = runner._peek_session_state(session_key)
        epoch = state.persistent.model_override_epoch if state is not None else None
        live = state.conversation if state is not None else ConversationState()
        conversation = replace(
            live,
            model_override=dict(live.model_override) if live.model_override is not None else None,
            reasoning_override=dict(live.reasoning_override) if live.reasoning_override is not None else None,
        )
        star = runner._peek_session_state("*")
        last_model = conversation.last_resolved_model or (star.conversation.last_resolved_model if star else "")
        result = await asyncio.to_thread(
            _load_session_settings, runner, source=source, session_key=session_key,
            user_config=user_config, conversation=conversation, last_model=last_model,
        )
        current = runner._peek_session_state(session_key)
        if current is state and (current is None or current.persistent.model_override_epoch == epoch):
            return result
