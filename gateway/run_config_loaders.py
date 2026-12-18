"""Config/env loaders (busy modes, reasoning, service tier, timeouts, fallback) for GatewayRunner.

Split out of ``gateway/run.py``; bound onto ``GatewayRunner`` via the MRO.
``gateway.run`` internals are imported lazily inside method bodies (import cycle),
so ``patch("gateway.run.X")`` keeps intercepting them at call time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, cast

import hermes_time

from gateway.config import Platform
from gateway.restart import (
    DEFAULT_GATEWAY_CRON_DRAIN_TIMEOUT, DEFAULT_GATEWAY_POST_INTERRUPT_GRACE_TIMEOUT,
    DEFAULT_GATEWAY_RESTART_AFTER_TURN_TIMEOUT, DEFAULT_GATEWAY_RESTART_DELEGATION_TIMEOUT,
    DEFAULT_GATEWAY_RESTART_DRAIN_TIMEOUT,
    DEFAULT_GATEWAY_SIGNAL_INTERRUPT_GRACE_TIMEOUT, parse_cron_drain_timeout,
    parse_restart_after_turn_timeout, parse_restart_delegation_timeout, parse_restart_drain_timeout,
    launchd_service_label, parse_signal_interrupt_grace_timeout, read_launchd_exit_timeout_s,
    resolve_launchd_capped_drain,
)
from gateway.session import SessionSource
from gateway.session_state import SERVICE_TIER_UNSET as _SERVICE_TIER_UNSET
from hermes_cli.config import cfg_get
from hermes_cli.fallback_config import get_fallback_chain
from hermes_cli.personality import resolve_ephemeral_system_prompt
from utils import is_truthy_value

if TYPE_CHECKING:  # string annotations only; never imported at runtime (cycle)
    from gateway.run import GatewayRunner
    from gateway.run_turn_runner import TurnRunner

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.run")


def _profile_channel_overrides(home: Path, platform: Platform):
    """A config holding only *platform*'s ``channel_overrides`` and ``allow_silence`` from *home*'s
    config.yaml, read the way the loader does: merge every nested platform block, then the block
    ``platform_section`` picks (a top-level ``<platform>:`` block first) wins for the overrides and
    the platform keys it sets. ``GatewayConfig.from_dict(raw)`` alone reads only the nested form."""
    from gateway.config import GatewayConfig, PlatformConfig
    from gateway.config_loader import merge_platform_sections, platform_section, with_yaml_fallback
    from gateway.run import _load_gateway_config
    name = str(platform.value)

    def only(overrides: Any, allow_silence: Any) -> GatewayConfig:
        return GatewayConfig.from_dict({"platforms": {name: {
            "channel_overrides": overrides if isinstance(overrides, dict) else {},
            "allow_silence": allow_silence}}})

    def read() -> GatewayConfig:
        raw = _load_gateway_config(home / "config.yaml")
        gateway_section = raw.get("gateway")
        merged = merge_platform_sections(raw, gateway_section, {}).get(name) or {}
        overrides, extra = merged.get("channel_overrides"), PlatformConfig.from_dict(merged).extra
        section, toplevel = platform_section(raw, name, (
            gateway_section.get("platforms") if isinstance(gateway_section, dict) else None))
        if isinstance(section, dict) and isinstance(section.get("channel_overrides"), dict):
            overrides = section["channel_overrides"]
        if toplevel and isinstance(section, dict):
            # A root block's keys win, except over what the user authored under ``platforms.<p>.extra``.
            authored = merged.get("extra")
            extra = {**extra, **PlatformConfig.from_dict(section).extra,
                     **(authored if isinstance(authored, dict) else {})}
        return only(overrides, extra.get("allow_silence"))

    # That profile's own gateway load drops a config.yaml it cannot process, overrides included.
    return with_yaml_fallback(home, read, lambda: only(None, None))


DEFAULT_HUMAN_DELAY_RANGE_MS: tuple[int, int] = (800, 2500)

_BUSY_INPUT_MODES = {"interrupt", "queue", "steer"}


def streaming_config_for_source(runner, source):
    """The ``StreamingConfig`` of the profile that runs ``source``'s turn. Under ``multiplex_profiles``
    ``runner.config`` is the launch profile's alone, so a served profile's own ``streaming`` block was
    ignored (#136972). A served profile reads the GatewayConfig the multiplexer loaded for it (the
    same loader as the launch one: ``gateway.streaming`` and gateway.json fallbacks included); the
    launch profile, and a profile whose config is not cached, keep ``runner.config``."""
    from gateway.config import StreamingConfig
    from gateway.session_identity import identity_of
    config = getattr(runner, "config", None)
    if getattr(config, "multiplex_profiles", False) is True and source is not None:
        identity = identity_of(source)
        runtime = identity.runtime_profile if identity is not None else (getattr(source, "profile", None) or None)
        if runtime and runtime != (getattr(runner, "_primary_profile_name", None) or "default"):
            config = (getattr(runner, "_profile_configs", None) or {}).get(runtime, config)
    return getattr(config, "streaming", None) or StreamingConfig()


def _allow_silence_value(value: Any) -> Optional[bool]:
    """One parse for a room's and a platform's ``allow_silence``: a bool as is; a falsy token
    (a quoted ``"false"``) is False at both levels; anything else, a quoted ``"true"`` included,
    is None: opting in to silence takes a real boolean."""
    from utils.booleans import parse_bool_token
    if isinstance(value, bool):
        return value
    return False if isinstance(value, str) and parse_bool_token(value) is False else None


def _effective_allow_silence(platform_config, source: SessionSource) -> Optional[bool]:
    """``allow_silence`` for ``source``: the room entry's, else the platform's.

    The room entry is the first ``channel_overrides`` match along chat -> thread -> parent, as for
    every channel override; an entry that sets only ``model``/``provider``/``system_prompt`` still
    matches first, so its unset ``allow_silence`` falls to the platform, not to a parent entry.
    """
    if platform_config is None:
        return None
    from gateway.run import _channel_override_lookup_keys
    overrides = platform_config.channel_overrides or {}
    for key in _channel_override_lookup_keys(
            source.chat_id, thread_id=source.thread_id, parent_id=source.parent_chat_id):
        entry = overrides.get(key)
        if entry is not None:
            allow = _allow_silence_value(entry.allow_silence)
            if allow is not None:
                return allow
            break
    return _allow_silence_value((platform_config.extra or {}).get("allow_silence"))


# "" = an unclassified source: treated as a DM, where a question must get a visible answer.
_DM_CHAT_TYPES = frozenset({"dm", "private", "direct", ""})


def resolve_default_runtime_agent_kwargs(target_model: str | None = None) -> dict:
    """Resolve provider credentials for gateway-created AIAgent instances.
    ``resolve_runtime_provider()`` may fall back to env vars; behavioral config is config.yaml only.
    An ``AuthError`` from the primary walks the configured fallback chain through the shared
    ``resolve_runtime_with_fallback`` (the gateway keeps no resolver loop of its own)."""
    from gateway.run import _load_gateway_config, _runtime_agent_kwargs
    from hermes_cli.fallback_config import pre_agent_fallback_notice
    from hermes_cli.runtime_provider import (
        resolve_runtime_with_fallback, format_runtime_provider_error, _get_model_config)

    # Capture primary provider/model from config before the try block so we
    # can include it in the fallback notice if the primary fails (#74349).
    from hermes_cli.model_alias_runtime import resolve_default_route
    _primary_route = resolve_default_route(_load_gateway_config())
    if not _primary_route.model and not _primary_route.provider:
        _legacy_route = _get_model_config()
        _primary_model = str(_legacy_route.get("default") or _legacy_route.get("model") or "").strip()
        _primary_provider = str(_legacy_route.get("provider") or "").strip()
    else:
        _primary_model = _primary_route.model.strip()
        _primary_provider = _primary_route.provider.strip()

    _primary_model = target_model or _primary_model
    try:
        runtime, fallback_entry = resolve_runtime_with_fallback(
            _load_gateway_config(), target_model=_primary_model or None)
    except Exception as exc:
        raise RuntimeError(format_runtime_provider_error(exc)) from exc

    if fallback_entry is not None:
        # The entry's model is the one this agent must send (#112600). Carry the fallback notice so the
        # gateway can surface a user-visible provider switch (#74349); the caller must pop
        # ``_fallback_notice`` before forwarding kwargs to AIAgent.
        from agent.primary_auth_fallback import RUNTIME_KEY  # and the primary's failed login (#147212)
        return {**_runtime_agent_kwargs(runtime), "model": fallback_entry["model"],
                RUNTIME_KEY: runtime.get(RUNTIME_KEY),
                "_preflight_fallback": {**(runtime.get("_preflight_fallback") or {}), "requested_model": _primary_model},
                "_fallback_notice": pre_agent_fallback_notice(
                    _primary_provider, _primary_model,
                    runtime.get("provider") or fallback_entry.get("provider") or "unknown",
                    fallback_entry.get("model") or "default")}

    capabilities = runtime.get("capabilities")
    capabilities = (
        {k: v for k, v in capabilities.items() if isinstance(k, str) and isinstance(v, bool)}
        if isinstance(capabilities, dict) else {})

    return {**_runtime_agent_kwargs(runtime), "capabilities": capabilities}


class GatewayConfigLoadersMixin:
    """Config/env loaders (busy modes, reasoning, service tier, timeouts, fallback) for GatewayRunner."""

    @staticmethod
    def _cfg_str(section: str, key: str) -> str:
        """``<section>.<key>`` from the gateway runtime config as a stripped string ("" when unset)."""
        from gateway.run import _load_gateway_config
        return str(cfg_get(_load_gateway_config(), section, key, default="") or "").strip()

    @classmethod
    def _env_or_cfg_str(cls, env_var: str, section: str, key: str) -> str:
        """Non-empty stripped env var, else :meth:`_cfg_str`."""
        return os.getenv(env_var, "").strip() or cls._cfg_str(section, key)

    @staticmethod
    def _load_prefill_messages() -> list[dict[str, Any]]:
        """Load ephemeral prefill messages from config or env var.

        HERMES_PREFILL_MESSAGES_FILE env wins, then top-level prefill_messages_file in config.yaml,
        then legacy agent.prefill_messages_file. Relative paths resolve from ~/.hermes/.
        """
        from gateway.run import _gateway_config_home, _load_gateway_config
        file_path = os.getenv("HERMES_PREFILL_MESSAGES_FILE", "")
        if not file_path:
            cfg = _load_gateway_config()
            file_path = str(
                cfg.get("prefill_messages_file", "") or cfg_get(cfg, "agent", "prefill_messages_file", default="") or ""
            )
        if not file_path:
            return []
        path = Path(file_path).expanduser()
        if not path.is_absolute():
            path = _gateway_config_home() / path
        if not path.exists():
            logger.warning("Prefill messages file not found: %s", path)
            return []
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if not isinstance(data, list):
                logger.warning("Prefill messages file must contain a JSON array: %s", path)
                return []
            return data
        except Exception as e:
            logger.warning("Failed to load prefill messages from %s: %s", path, e)
            return []

    @staticmethod
    def _load_ephemeral_system_prompt() -> str:
        """HERMES_EPHEMERAL_SYSTEM_PROMPT env first, then ``display.personality`` / ``agent.system_prompt``."""
        from agent.session_client_env import session_env
        from gateway.run import _load_gateway_config
        prompt = session_env("HERMES_EPHEMERAL_SYSTEM_PROMPT")
        if prompt:
            return prompt
        return resolve_ephemeral_system_prompt(_load_gateway_config())

    def _channel_override(self, platform: Platform, chat_id: str, thread_id, parent_id, source=None):
        """``channel_overrides`` entry for this channel/thread in *source*'s serving profile (the
        launch config without a source), or None (also when no config is bound)."""
        from gateway.run import _get_channel_override
        config = self._serving_channel_config(source) if source is not None else getattr(self, "config", None)
        if not config:
            return None
        return _get_channel_override(config, platform, chat_id, thread_id=thread_id, parent_id=parent_id)

    def _idle_compact_after_for_source(self, source: SessionSource, user_config: dict) -> int:
        """``compression.idle_compact_after_seconds`` for *source*'s chat: the first ``channel_overrides``
        entry along chat -> thread -> parent that sets it (0 = off in that channel), else the global
        value from the turn's *user_config*. A channel policy, so it outlives ``/new``."""
        override = self._channel_override(source.platform, source.chat_id or "", source.thread_id,
                                          source.parent_chat_id, source)
        value = getattr(override, "idle_compact_after_seconds", None)
        if value is not None:
            return value
        configured = cfg_get(user_config or {}, "compression", "idle_compact_after_seconds", default=0)
        try:
            return max(0, int(configured or 0))
        except (TypeError, ValueError):
            return 0

    def _serving_channel_config(self, source: SessionSource, *, unbound_reads_home: bool = False):
        """The config whose ``channel_overrides`` serve *source*.

        ``self.config`` (a ``gateway --config`` file included) belongs to the primary profile only.
        A turn another multiplexed profile serves reads that profile's own config.yaml: chat ids
        repeat across profiles' bots (a Telegram DM's id is the user's id), so the launch
        profile's override would otherwise steer every routed bot in the same chat (#136198).
        ``unbound_reads_home``: with no config bound, read the source's home too (the room policy).
        """
        from gateway.session_identity import identity_of
        config = getattr(self, "config", None)
        identity = identity_of(source)
        runtime = identity.runtime_profile if identity is not None else (source.profile or None)
        routed = bool(runtime) and runtime != (getattr(self, "_primary_profile_name", None) or "default")
        if routed or (config is None and unbound_reads_home):
            return _profile_channel_overrides(self._resolve_profile_home_for_source(source), source.platform)
        return config

    def _silence_allowed_for_source(self, source, display_kind, reply_expected, agent_result) -> bool:
        """Evaluate existing exemptions before consulting the optional room/platform permission.

        An explicit ``allow_silence`` (room or platform, true or false) decides. Only where it is
        unset everywhere does the warning policy apply: with warning notifications hidden for the
        turn's platform, the unexpected-silence notice is one of them, so a healthy marker-only
        final in a shared chat stays silent instead. Never in a DM: there the notice is the only
        answer a direct question gets, and suppression predates this rule (legacy default).
        """
        from gateway.response_filters import silence_allowed
        if silence_allowed(display_kind, reply_expected, agent_result=agent_result):
            return True
        allow = self._room_allow_silence(source)
        shared = str(getattr(source, "chat_type", "") or "").strip().lower() not in _DM_CHAT_TYPES
        if allow is None and shared and self._silence_notice_suppressed(source):
            silent = silence_allowed(display_kind, reply_expected, allow_silence=True, agent_result=agent_result)
            if silent:
                logger.info("silence marker kept silent: warning notifications are suppressed for %s chat=%s",
                            source.platform.value, source.chat_id or "unknown")
            return silent
        return silence_allowed(display_kind, reply_expected, allow_silence=allow, agent_result=agent_result)

    def _silence_notice_suppressed(self, source: SessionSource) -> bool:
        """``display.suppress_warning_notifications`` for ``source.platform`` in the serving profile.

        Read under the routed profile's scope, as crash recovery reads the diagnostic policy; a
        failed read keeps the notice (presentation fails open).
        """
        from gateway.warning_notifications import warning_notifications_enabled
        try:
            with self._media_delivery_scope_for_source(source):
                return not warning_notifications_enabled(source.platform)
        except Exception:
            logger.debug("Warning policy lookup failed for %s; keeping the notice", source.chat_id, exc_info=True)
            return False

    def _room_allow_silence(self, source: SessionSource) -> Optional[bool]:
        """Resolve ``allow_silence`` in the serving profile, never the launch snapshot for a route.

        The first ``channel_overrides`` entry along chat -> thread -> parent decides when it sets
        it (true or false); otherwise the platform's own ``platforms.<platform>.allow_silence``
        applies, else None (the default reply rule).
        """
        try:
            config = self._serving_channel_config(source, unbound_reads_home=True)
            platform_config = (getattr(config, "platforms", None) or {}).get(source.platform)
            return _effective_allow_silence(platform_config, source)
        except Exception:
            # No permission means the default reply rule; a lookup failure must not become an error reply.
            logger.warning("Room allow_silence lookup failed for %s; keeping the reply rule",
                           source.chat_id, exc_info=True)
            return None

    def _resolve_model_for_channel(
        self, platform: Platform, chat_id: str, *, user_config: Optional[dict] = None,
        thread_id: Optional[str] = None, parent_id: Optional[str] = None,
        source: Optional[SessionSource] = None,
    ) -> str:
        """Resolve model for this channel: channel_overrides else global default.

        Precedence lives in :func:`hermes_cli.model_switch.resolve_effective_model` (shared with the
        API server so the surfaces cannot diverge). No session tier here: session /model overrides
        are applied later by ``_apply_session_model_override``.
        """
        from gateway.run import _resolve_gateway_model
        from hermes_cli.model_switch import resolve_effective_model
        return resolve_effective_model(
            None,  # session tier applied downstream (_apply_session_model_override)
            self._channel_override(platform, chat_id, thread_id, parent_id, source),
            _resolve_gateway_model(user_config),
        )

    def _get_system_prompt_for_channel(
        self, platform: Platform, chat_id: str, *, thread_id: Optional[str] = None,
        parent_id: Optional[str] = None, source: Optional[SessionSource] = None,
    ) -> str:
        """Ephemeral system prompt for this channel/thread.

        ``channel_overrides`` when set, else the gateway prompt resolved from the CURRENT profile's
        config on every call (callers run inside ``_profile_runtime_scope``, so routed multiplex
        profiles get their own personality/system_prompt and ``/personality`` edits apply next turn).
        Legacy ``channel_prompts`` are applied separately via ``event.channel_prompt`` in ``run_sync``.

        Callers run inside ``_profile_runtime_scope`` (``run_sync`` under ``_run_agent``), so a routed
        multiplex profile gets its own ``display.personality`` / ``agent.system_prompt`` instead of a
        boot-time snapshot of the launch profile's (#89161); ``/personality`` edits take effect on the next
        turn for the same reason.
        """
        override = self._channel_override(platform, chat_id, thread_id, parent_id, source)
        if override and override.system_prompt:
            return (override.system_prompt or "").strip()
        return self._load_ephemeral_system_prompt()

    @staticmethod
    def _load_reasoning_config(
        model: str = "", *, profile_home: Path | None = None, config: Optional[dict] = None,
    ) -> dict | None:
        """Reasoning effort from the owning profile's config.yaml via
        :func:`hermes_constants.resolve_reasoning_config`.

        Precedence lives in that resolver: the default route's declared preset
        effort, then the per-model override, then global ``agent.reasoning_effort``.
        YAML False = disabled. Empty ``model`` uses the default route.
        ``profile_home`` is supplied by multiplexed callers so readback never
        falls through to the launch profile's config.

        Closes #21256.
        """
        from gateway.run import _load_gateway_config
        from hermes_constants import resolve_reasoning_config
        if config is None:
            config = (_load_gateway_config() if profile_home is None
                      else _load_gateway_config(profile_home / "config.yaml"))
        return resolve_reasoning_config(config, model)

    @staticmethod
    def _parse_reasoning_command_args(raw_args: str) -> tuple[str, bool]:
        """Parse `/reasoning` args into `(value, persist_global)`; `--global` anywhere persists to config."""
        import shlex
        text = str(raw_args or "").strip().replace("—", "--")
        if not text:
            return "", False
        try:
            tokens = shlex.split(text)
        except ValueError:
            tokens = text.split()
        value = " ".join(token for token in tokens if token not in {"--global", "--session"})
        return value.strip().lower(), "--global" in tokens

    def _resolve_session_reasoning_config(
        self, *, source: Optional[SessionSource] = None, session_key: Optional[str] = None,
        model: str = "", profile_home=None, user_config=None, assignment=None,
    ) -> dict | None:
        """Session ``/reasoning --session`` > per-model ``agent.reasoning_overrides`` > global.

        ``model`` must be the session's *effective* model (session ``/model`` override included);
        empty uses ``model.default``.
        """
        resolved_session_key = self._resolve_session_key_or_none(source, session_key)
        override = (assignment.get("reasoning_override") if assignment is not None
                    else self._session_reasoning_override(resolved_session_key))
        if override is not None:
            return override
        resolve_profile_home = getattr(self, "_resolve_profile_home_for_source", None)
        if (profile_home is None
                and getattr(getattr(self, "config", None), "multiplex_profiles", False)
                and source is not None and callable(resolve_profile_home)):
            profile_home = resolve_profile_home(source)
        loader = self._load_reasoning_config
        native_loader = getattr(type(self), "_load_reasoning_config", None)
        native_loader = getattr(native_loader, "__func__", native_loader)
        loader_func = getattr(loader, "__func__", loader)
        if loader_func is native_loader:
            from gateway.run import _load_gateway_config
            if user_config is None:
                user_config = (
                    _load_gateway_config()
                    if profile_home is None
                    else _load_gateway_config(profile_home / "config.yaml")
                )
            baseline = loader(model, profile_home=profile_home, config=user_config) or {}
        else:
            # Tests and integrations replace this loader with small lambdas. Preserve their
            # calling convention and, more importantly, the old single-call disabled path.
            baseline = (
                loader(model)
                if profile_home is None
                else loader(model, profile_home=profile_home)
            ) or {}
        # Attended routing is resolved in one place. Do not independently inspect
        # activity here: the runtime and reasoning paths must make the same choice.
        resolver = getattr(self, "_attended_resolution_for_session", None)
        if callable(resolver) and resolved_session_key and user_config is not None:
            try:
                from gateway.attended_model import parse_attended_config
                attended_cfg = parse_attended_config(user_config)
                attended_baseline = {}
                if attended_cfg.enabled and attended_cfg.model:
                    attended_baseline = (
                        loader(attended_cfg.model, profile_home=profile_home, config=user_config)
                    ) or {}
                decision = resolver(
                    source=source, session_key=resolved_session_key,
                    user_config=user_config,
                    override=self._session_model_override(resolved_session_key),
                    default_reasoning=baseline or {},
                    attended_reasoning=attended_baseline, assignment=assignment,
                )
                effort = getattr(decision, "reasoning_effort", "") if decision is not None else ""
                if effort:
                    from hermes_constants import parse_reasoning_effort
                    return parse_reasoning_effort(effort)
            except Exception:
                logger.debug("attended reasoning resolution failed", exc_info=True)
        return baseline

    def _session_reasoning_override(self, session_key: Optional[str]) -> dict | None:
        """The session's explicit ``/reasoning`` pick, or ``None`` when it runs on config."""
        if not session_key:
            return None
        self._apply_pending_bulk_reset_if_idle(session_key)
        state_loader = getattr(self, "_peek_session_state", None)
        if callable(state_loader):
            state = state_loader(session_key)
            value = getattr(getattr(state, "conversation", None), "reasoning_override", None)
        else:  # Bare test doubles carry only the legacy mapping.
            value = (getattr(self, "_session_reasoning_overrides", None) or {}).get(session_key)
        if value is not None:
            return value
        value = (getattr(self, "_session_reasoning_overrides", None) or {}).get(session_key)
        if value is not None:
            return value

        # After a gateway restart the in-memory pick is gone; rehydrate it from the routing entry

        # (written through by _set_session_reasoning_override), the same way /model overrides are.
        return self._publish_persisted_reasoning_override(
            session_key, self._load_persisted_reasoning_override(session_key))

    async def _session_reasoning_override_async(self, session_key: Optional[str]) -> dict | None:
        """Loop-side ``_session_reasoning_override``: the restart rehydration reads the session
        store, whose lock a turn worker holds across its state.db write, so it runs off the loop."""
        if not session_key:
            return None
        self._apply_pending_bulk_reset_if_idle(session_key)
        _r_state = self._peek_session_state(session_key)
        if _r_state is not None and _r_state.conversation.reasoning_override is not None:
            return _r_state.conversation.reasoning_override
        epoch = _r_state.conversation.reasoning_override_epoch if _r_state is not None else 0
        loaded = await asyncio.to_thread(self._load_persisted_reasoning_override, session_key)
        _r_state = self._peek_session_state(session_key)
        if (_r_state.conversation.reasoning_override_epoch if _r_state is not None else 0) != epoch:
            # A set, reset or boundary landed during the read: the stored copy may be stale.
            return _r_state.conversation.reasoning_override if _r_state is not None else None
        return self._publish_persisted_reasoning_override(session_key, loaded)

    def _load_persisted_reasoning_override(self, session_key: str) -> Optional[tuple[dict, Optional[str]]]:
        """``(override, scope)`` persisted on the routing entry, or ``None``; never mutates state."""
        store = getattr(self, "session_store", None)
        if store is None:
            return None
        from gateway.session import sanitize_reasoning_override
        try:
            persisted = sanitize_reasoning_override(store.get_reasoning_override(session_key))
        except Exception:
            logger.debug("Failed to read persisted session reasoning override", exc_info=True)
            return None
        if not persisted:
            return None
        scope = None
        with suppress(Exception):
            scope = store.get_reasoning_override_scope(session_key)
        return persisted, scope

    def _publish_persisted_reasoning_override(
        self, session_key: str, loaded: Optional[tuple[dict, Optional[str]]],
    ) -> dict | None:
        if loaded is None:
            return None
        persisted, scope = loaded
        conversation = self._session_state(session_key).conversation
        conversation.reasoning_override = dict(persisted)
        if scope is not None:
            conversation.reasoning_override_scope = scope
        logger.info("Rehydrated persisted /reasoning override for session=%s: %s", session_key, persisted)
        return conversation.reasoning_override

    def _set_session_reasoning_override(
        self, session_key: str, reasoning_config: Optional[dict], *, scope: Optional[str] = None,
        persist: bool = True,
    ) -> None:
        """Set or clear the session-scoped reasoning override, writing it through to the session
        store so the pick survives a gateway restart."""
        if not session_key:
            return
        # Per-session field write: a lazy ``_session_reasoning_overrides = {}`` init replaced the
        # WHOLE dict, racing concurrent sessions; a SessionState field reset cannot cross sessions.
        conversation = self._session_state(session_key).conversation
        conversation.reasoning_override = (
            None if reasoning_config is None else dict(reasoning_config)
        )
        conversation.reasoning_override_scope = scope if scope in ("session", "temporary") else "session"
        store = getattr(self, "session_store", None)
        if persist and store is not None:
            try:
                if reasoning_config is not None and conversation.reasoning_override_scope != "session":
                    store.set_reasoning_override(session_key, reasoning_config, scope=conversation.reasoning_override_scope)
                else:
                    store.set_reasoning_override(session_key, reasoning_config)
            except Exception:
                logger.debug("Failed to persist session reasoning override", exc_info=True)

    def _resolve_session_service_tier(
        self, source=None, session_key: Optional[str] = None, *, report_transition: bool = False,
    ) -> Optional[str] | tuple[Optional[str], Optional[str]]:
        """Resolve the session tier, lazily expiring static Fast as explicit normal."""
        resolved_session_key = self._resolve_session_key_or_none(source, session_key)
        transition_notice = None
        if resolved_session_key:
            _t_state = self._peek_session_state(resolved_session_key)
            if _t_state is not None and _t_state.conversation.service_tier_override is not _SERVICE_TIER_UNSET:
                conversation = _t_state.conversation
                expires_at = conversation.service_tier_override_expires_at
                if expires_at and time.time() >= expires_at:
                    duration = conversation.service_tier_override_expiry_seconds
                    conversation.service_tier_override = None
                    conversation.service_tier_override_expires_at = 0.0
                    conversation.service_tier_override_expiry_seconds = 0.0
                    self._apply_live_service_tier(resolved_session_key, None)
                    from agent.fast_mode import format_expiry_duration
                    from agent.i18n import t
                    transition_notice = t(
                        "gateway.fast.expired", duration=format_expiry_duration(duration),
                    )
                result = conversation.service_tier_override
                return (result, transition_notice) if report_transition else result
        result = self._load_service_tier()
        return (result, None) if report_transition else result

    def _set_session_service_tier_override(
        self, session_key: str, service_tier, clear: bool = False, expiry_seconds: float | None = None,
        route: Optional[dict] = None,
    ) -> None:
        """Set or clear a session tier and start a static Fast deadline when enabled. Without an
        explicit ``expiry_seconds`` the deadline is ``route``'s configured timer."""
        if not session_key:
            return
        conversation = self._session_state(session_key).conversation
        conversation.service_tier_override = _SERVICE_TIER_UNSET if clear else service_tier
        conversation.service_tier_override_expires_at = 0.0
        conversation.service_tier_override_expiry_seconds = 0.0
        from agent.fast_mode import STATIC_TIERS
        if not clear and service_tier in STATIC_TIERS:
            if expiry_seconds is None:
                loader = getattr(self, "_load_service_tier_expiry_seconds", None)
                if not callable(loader):
                    loader = type(self)._load_service_tier_expiry_seconds if hasattr(type(self), "_load_service_tier_expiry_seconds") else None
                if not callable(loader):
                    from gateway.run_config_loaders import GatewayConfigLoadersMixin
                    loader = GatewayConfigLoadersMixin._load_service_tier_expiry_seconds
                seconds = float(cast(float, loader(service_tier, route) if route else loader(service_tier)))
            else:
                seconds = expiry_seconds
            if seconds > 0:
                conversation.service_tier_override_expires_at = time.time() + seconds
                conversation.service_tier_override_expiry_seconds = seconds

    @classmethod
    def _load_service_tier_expiry_seconds(cls, service_tier: str, route: Optional[dict] = None) -> float:
        """A static tier's gateway expiry for ``route`` (model, then provider, then ``agent``);
        invalid values warn and disable it."""
        from gateway.fast_mode_control import EXPIRY_KEYS, fast_limit_seconds
        from gateway.run import _load_gateway_config

        return fast_limit_seconds(_load_gateway_config(), EXPIRY_KEYS[service_tier], route)

    def _session_service_tier_expiry(self, session_key: Optional[str]) -> tuple[float, float]:
        """Return the active session deadline and configured duration."""
        state = self._peek_session_state(session_key) if session_key else None
        if state is None:
            return 0.0, 0.0
        conversation = state.conversation
        return conversation.service_tier_override_expires_at, conversation.service_tier_override_expiry_seconds

    @classmethod
    def _load_service_tier(cls) -> str | None:
        """``agent.service_tier`` parsed like the CLI (``hermes_cli.cli_config_load``); None when unset/unknown."""
        from hermes_cli.cli_config_load import _parse_service_tier_config

        return _parse_service_tier_config(cls._cfg_str("agent", "service_tier"))

    def _daybreak_surface(self, source) -> bool:
        """Whether a turn from ``source`` is the owner's own chat, the only place Daybreak may run: it is the
        approved account's own access (OpenAI: no third-party or downstream use), and a messaging platform's
        chats, a hosted room or an A2A peer can be other people. LOCAL is the canonical transport, not the
        owner, so the route's frozen launch policy decides."""
        from gateway.session_policy import DAYBREAK_LABELS, policy_for_source
        if getattr(source, "platform", None) != Platform.LOCAL:
            return False
        try:
            policy = policy_for_source(self, source)
        except Exception:  # health: allow BLE001 -- an unreadable policy fails closed to standard requests
            return False
        return getattr(policy, "source", None) in DAYBREAK_LABELS

    def _load_daybreak(self, source) -> bool:
        """``agent.daybreak`` (off unless explicitly true) for a turn from ``source``, on the owner's own chats
        only. Read per turn so the Desktop switch reaches the next turn of a running chat without rebuilding
        its cached agent."""
        from gateway.run import _load_gateway_config
        return self._daybreak_surface(source) and cfg_get(_load_gateway_config(), "agent", "daybreak") is True

    @staticmethod
    def _load_show_reasoning() -> bool:
        """``display.show_reasoning`` toggle."""
        from gateway.run import _load_gateway_config
        return is_truthy_value(cfg_get(_load_gateway_config(), "display", "show_reasoning"), default=False)

    @classmethod
    def _load_busy_input_mode(cls) -> str:
        """Gateway drain-time busy-input behavior from env/config (default ``interrupt``)."""
        mode = cls._env_or_cfg_str("HERMES_GATEWAY_BUSY_INPUT_MODE", "display", "busy_input_mode").lower()
        return mode if mode in {"queue", "steer"} else "interrupt"

    @classmethod
    def _load_busy_text_mode(cls) -> str:
        """Normal busy TEXT follow-up behavior.

        ``busy_input_mode`` is the source of truth (default ``interrupt``); legacy ``busy_text_mode``
        is honored only when explicitly set so existing queue setups keep working.
        """
        from gateway.run import GatewayRunner
        legacy = cls._env_or_cfg_str("HERMES_GATEWAY_BUSY_TEXT_MODE", "display", "busy_text_mode").lower()
        if legacy in {"interrupt", "queue"}:
            return legacy
        return "queue" if GatewayRunner._load_busy_input_mode() == "queue" else "interrupt"

    @staticmethod
    def _busy_modes_from_config(config: dict, *, fallback_input: str, fallback_text: str) -> tuple[str, str]:
        """Resolve one profile's busy modes without consulting process env."""
        raw_input = str(cfg_get(config, "display", "busy_input_mode", default="") or "").strip().lower()
        input_mode = raw_input if raw_input in _BUSY_INPUT_MODES else fallback_input
        raw_text = str(cfg_get(config, "display", "busy_text_mode", default="") or "").strip().lower()
        if raw_text in {"interrupt", "queue"}:
            text_mode = raw_text
        elif raw_input in _BUSY_INPUT_MODES:
            text_mode = "queue" if input_mode == "queue" else "interrupt"
        else:
            text_mode = fallback_text
        return input_mode, text_mode

    @staticmethod
    def _busy_text_timing_from_config(config: dict) -> tuple[float, float]:
        """``display.busy_text_debounce_seconds`` / ``display.busy_text_hard_cap_seconds`` for one
        profile, without consulting process env (#116893). A non-numeric or negative value is
        rejected with a warning naming the key, never silently coerced."""
        from gateway.platforms.base import DEFAULT_BUSY_TEXT_DEBOUNCE_SECONDS, DEFAULT_BUSY_TEXT_HARD_CAP_SECONDS
        out = []
        for key, default in (("busy_text_debounce_seconds", DEFAULT_BUSY_TEXT_DEBOUNCE_SECONDS),
                             ("busy_text_hard_cap_seconds", DEFAULT_BUSY_TEXT_HARD_CAP_SECONDS)):
            raw = cfg_get(config, "display", key, default=None)
            if raw is None or raw == "":
                out.append(default)
                continue
            try:
                value = float(raw)
                if value < 0 or value != value:
                    raise ValueError(raw)
            except (TypeError, ValueError):
                logger.warning("display.%s=%r is not a non-negative number; using %s", key, raw, default)
                value = default
            out.append(value)
        return out[0], out[1]

    @staticmethod
    def _human_delay_from_config(config: dict) -> Optional[tuple[int, int]]:
        """``human_delay.{mode,min_ms,max_ms}`` for one profile as a ``(lo_ms, hi_ms)`` range, or
        ``None`` when off (#116895). ``natural`` is the fixed 800-2500 range; ``custom`` reads the
        bounds and rejects non-integer, negative or inverted values with a warning naming the key,
        falling back to the natural range instead of letting ``random.uniform`` raise at send."""
        mode = str(cfg_get(config, "human_delay", "mode", default="off") or "off").strip().lower()
        if mode == "off":
            return None
        lo, hi = DEFAULT_HUMAN_DELAY_RANGE_MS
        if mode != "natural":
            if mode != "custom":
                logger.warning("human_delay.mode=%r is not off/natural/custom; using natural", mode)
                return DEFAULT_HUMAN_DELAY_RANGE_MS
            bounds = []
            for key, default in (("min_ms", lo), ("max_ms", hi)):
                raw = cfg_get(config, "human_delay", key, default=None)
                try:
                    value = default if raw is None or raw == "" else int(raw)
                    if value < 0:
                        raise ValueError(raw)
                except (TypeError, ValueError):
                    logger.warning("human_delay.%s=%r is not a non-negative integer; using %s", key, raw, default)
                    value = default
                bounds.append(value)
            lo, hi = bounds
            if lo > hi:
                logger.warning("human_delay.min_ms=%s exceeds human_delay.max_ms=%s; using natural range", lo, hi)
                lo, hi = DEFAULT_HUMAN_DELAY_RANGE_MS
        return lo, hi

    def _snapshot_profile_busy_modes(self, profile_name: str, config: dict) -> None:
        """Cache a routed profile's busy policy and pacing for this gateway lifetime."""
        input_mode, text_mode = self._busy_modes_from_config(
            config, fallback_input=getattr(self, "_busy_input_mode", "interrupt"),
            fallback_text=getattr(self, "_busy_text_mode", "interrupt"),
        )
        self.__dict__.setdefault("_busy_input_modes_by_profile", {})[profile_name] = input_mode
        self.__dict__.setdefault("_busy_text_modes_by_profile", {})[profile_name] = text_mode
        # Quick-command aliases are resolved per routed profile on the busy path, so a
        # secondary must never borrow (or be shadowed by) the primary's ``quick_commands``.
        qc = config.get("quick_commands") if isinstance(config, dict) else getattr(config, "quick_commands", None)
        self.__dict__.setdefault("_quick_commands_by_profile", {})[profile_name] = qc if isinstance(qc, dict) else {}
        self.__dict__.setdefault("_busy_text_timing_by_profile", {})[profile_name] = (
            self._busy_text_timing_from_config(config))
        self.__dict__.setdefault("_human_delay_by_profile", {})[profile_name] = (
            self._human_delay_from_config(config))

    def _busy_profile_name_for_source(self, source: SessionSource) -> Optional[str]:
        """Return the routed profile whose busy policy applies, if any."""
        if not getattr(getattr(self, "config", None), "multiplex_profiles", False):
            return None
        name = str(getattr(source, "profile", "") or "").strip()
        if not name:
            try:
                name = str(self._profile_name_for_source(source) or "").strip()
            except Exception:
                name = ""
        return name or None

    def _effective_busy_mode(self, source: SessionSource, attr: str) -> str:
        """Busy mode from the routed profile snapshot (``attr``: ``_busy_input_mode`` / ``_busy_text_mode``)."""
        fallback = getattr(self, attr, "interrupt")
        profile_name = self._busy_profile_name_for_source(source)
        if not profile_name:
            return fallback
        modes = getattr(self, attr + "s_by_profile", None)
        return modes.get(profile_name, fallback) if isinstance(modes, dict) else fallback

    def _effective_busy_input_mode(self, source: SessionSource) -> str:
        """Resolve busy input mode from the routed profile startup snapshot."""
        return self._effective_busy_mode(source, "_busy_input_mode")

    def _effective_busy_text_mode(self, source: SessionSource) -> str:
        """Resolve legacy busy text mode from the routed profile snapshot."""
        return self._effective_busy_mode(source, "_busy_text_mode")

    @staticmethod
    def _warn_unparsable_timeout(cfg_key: str, raw: object, default: float) -> None:
        """Warn when a supplied timeout value is not a number (the parser already fell back to ``default``)."""
        try:
            float(raw)
        except (TypeError, ValueError):
            logger.warning("Invalid %s '%s', using default %.0fs", cfg_key, raw, default)

    @classmethod
    def _load_restart_drain_timeout(cls) -> float:
        """Graceful gateway restart/stop drain timeout in seconds."""
        raw = cls._env_or_cfg_str("HERMES_RESTART_DRAIN_TIMEOUT", "agent", "restart_drain_timeout")
        value = parse_restart_drain_timeout(raw)
        if raw and value == DEFAULT_GATEWAY_RESTART_DRAIN_TIMEOUT:
            cls._warn_unparsable_timeout("restart_drain_timeout", raw, DEFAULT_GATEWAY_RESTART_DRAIN_TIMEOUT)
        return value

    @staticmethod
    def _load_launchd_exit_timeout(drain_timeout: float) -> Optional[float]:
        """Read the live launchd ``ExitTimeOut`` this job runs under, if any.

        launchd is the one supervisor the gateway cannot size from config: the per-user (gui)
        domain clamps ``ExitTimeOut`` (measured 60s on macOS 26), and any signal-driven stop that
        drains past it is SIGKILLed mid-teardown — the unclean-exit half of the state.db
        corruption class. Returns ``None`` (fail-open, drain unchanged) when not launchd-owned or
        when ``launchctl print`` is unavailable. Logs a WARNING when the configured drain exceeds
        the live budget so the misconfiguration is visible at boot, not at the next SIGKILL.
        """
        label = launchd_service_label()
        if label is None:
            return None
        # read_launchd_exit_timeout_s is already fail-open (returns None on any probe failure).
        exit_timeout = read_launchd_exit_timeout_s(label)
        if exit_timeout is None:
            return None
        effective = resolve_launchd_capped_drain(drain_timeout, exit_timeout)
        if effective < drain_timeout:
            logger.warning(
                "restart_drain_timeout=%.0fs exceeds the live launchd exit timeout (%.0fs) for %s; "
                "signal-driven stops will drain at most %.0fs so teardown finishes before launchd "
                "SIGKILLs (launchd clamps ExitTimeOut in the per-user domain).",
                drain_timeout, exit_timeout, label, effective,
            )
        else:
            logger.info(
                "launchd exit timeout for %s is %.0fs (drain %.0fs fits)",
                label, exit_timeout, drain_timeout,
            )
        return exit_timeout

    @classmethod
    def _load_env_or_agent_cfg_timeout(cls, env_var: str, cfg_key: str, parse, default: float) -> float:
        """Env var (non-empty) else ``agent.<cfg_key>``; warn once when a supplied value fails to parse.

        ``0`` is a valid value; the parser falls back to ``default`` on garbage."""
        from gateway.run import _load_gateway_config
        env_raw = os.getenv(env_var)
        if env_raw is not None and str(env_raw).strip() != "":
            raw: object = env_raw
        else:
            raw = cfg_get(_load_gateway_config(), "agent", cfg_key, default=None)
        value = parse(raw)
        if raw is not None and str(raw).strip() != "":
            cls._warn_unparsable_timeout(cfg_key, raw, default)
        return value

    @classmethod
    def _load_restart_after_turn_timeout(cls) -> float:
        """In-band restart wait-for-idle timeout in seconds."""
        return cls._load_env_or_agent_cfg_timeout(
            "HERMES_RESTART_AFTER_TURN_TIMEOUT", "restart_after_turn_timeout",
            parse_restart_after_turn_timeout, DEFAULT_GATEWAY_RESTART_AFTER_TURN_TIMEOUT,
        )

    @classmethod
    def _load_restart_delegation_timeout(cls) -> float:
        """Live background-delegation wait cap for in-band restart in seconds."""
        from gateway.run import _load_gateway_config
        env_raw = os.getenv("HERMES_RESTART_DELEGATION_TIMEOUT")
        raw = env_raw if env_raw is not None and str(env_raw).strip() != "" else cfg_get(
            _load_gateway_config(), "gateway", "restart_delegation_timeout", default=None,
        )
        value = parse_restart_delegation_timeout(raw)
        if raw is not None and str(raw).strip() != "":
            cls._warn_unparsable_timeout("gateway.restart_delegation_timeout", raw, DEFAULT_GATEWAY_RESTART_DELEGATION_TIMEOUT)
        return value

    @classmethod
    def _load_cron_drain_timeout(cls) -> float:
        """The cron and api_server (/v1) floor under the stop()/drain wait.

        See #82161.
        """
        return cls._load_env_or_agent_cfg_timeout(
            "HERMES_CRON_DRAIN_TIMEOUT", "cron_drain_timeout",
            parse_cron_drain_timeout, DEFAULT_GATEWAY_CRON_DRAIN_TIMEOUT,
        )

    @classmethod
    def _load_signal_interrupt_grace_timeout(cls) -> float:
        """``gateway.signal_interrupt_grace_timeout``: unexpected-signal post-interrupt grace in seconds."""
        from gateway.run import _load_gateway_config
        raw = cfg_get(_load_gateway_config(), "gateway", "signal_interrupt_grace_timeout", default=None)
        value = parse_signal_interrupt_grace_timeout(raw)
        if raw is not None and raw != "":
            cls._warn_unparsable_timeout(
                "signal_interrupt_grace_timeout", raw, DEFAULT_GATEWAY_SIGNAL_INTERRUPT_GRACE_TIMEOUT
            )
        return value

    def _post_interrupt_grace_timeout(self) -> float:
        """Grace before teardown after forcibly interrupting agents (longer on an unexpected signal)."""
        if getattr(self, "_signal_initiated_shutdown", False) and not getattr(self, "_restart_requested", False):
            grace = getattr(self, "_signal_interrupt_grace_timeout", DEFAULT_GATEWAY_SIGNAL_INTERRUPT_GRACE_TIMEOUT)
            return max(0.0, float(grace))
        return DEFAULT_GATEWAY_POST_INTERRUPT_GRACE_TIMEOUT

    @staticmethod
    def _load_background_notifications_mode() -> str:
        """Background process notification mode from env/config (default ``concise``), resolved for
        the AMBIENT profile — callers deciding for another profile's event enter its scope first
        (``_completion_event_scope``). The env override reads through the secret scope so a served
        secondary sees its own ``.env`` value, not the launch profile's ``os.environ``."""
        from gateway.run import _load_gateway_config
        from gateway.platforms._shared import platform_gate_env as _platform_gate_env
        mode = _platform_gate_env("HERMES_BACKGROUND_NOTIFICATIONS")
        if not mode:
            raw = cfg_get(_load_gateway_config(), "display", "background_process_notifications")
            if raw is False:
                mode = "off"
            elif raw not in {None, ""}:
                mode = str(raw)
        mode = (mode or "concise").strip().lower()
        if mode not in {"concise", "all", "result", "error", "off"}:
            logger.warning("Unknown background_process_notifications '%s', defaulting to 'concise'", mode)
            return "concise"
        return mode

    @staticmethod
    def _load_provider_routing() -> dict:
        """OpenRouter provider routing preferences (canonical fail-open loader: managed overlay + ${VAR})."""
        from gateway.run import _load_gateway_config
        try:
            return _load_gateway_config().get("provider_routing", {}) or {}
        except Exception:
            return {}

    @staticmethod
    def _load_fallback_model() -> list | None:
        """Fallback chain: ``fallback_providers`` (kept first) merged with legacy ``fallback_model``."""
        from gateway.run import _load_gateway_runtime_config
        try:
            return get_fallback_chain(_load_gateway_runtime_config()) or None
        except Exception as exc:
            from hermes_cli.model_alias_runtime import ModelAliasError
            if isinstance(exc, ModelAliasError):
                raise
            return None

    def _refresh_fallback_model(self) -> list | None:
        """Re-read fallback_providers from disk for the next agent create/reuse.

        Lets a chain edited after startup reach messaging sessions (cron already re-reads per job).
        A TRANSIENT read/parse failure (user mid-edit, non-atomic write) keeps the last known-good
        chain; only a successful read that genuinely lacks the key clears it.

        Cron already does this per job via ``get_fallback_chain``; the gateway previously froze
        ``self._fallback_model`` at process start, so a chain configured (or changed) after ``hermes
        gateway`` was running never reached messaging sessions even though the same process's cron jobs fell
        back correctly. Fixes #60955.

        Reads the ACTIVE gateway home (the routed profile under multiplexing, else the launch home)
        and keeps one last-known-good chain per home: a single runner-wide slot filled from the launch
        home handed every secondary profile the default profile's fallback chain.
        """
        from hermes_cli.config_backend import config_exists
        from gateway.run import _gateway_config_home
        from hermes_constants import hermes_home_key
        home = _gateway_config_home()
        by_home = getattr(self, "_fallback_model_by_home", None)
        if by_home is None:
            by_home = self._fallback_model_by_home = {}
        home_key = hermes_home_key(home)
        try:
            from hermes_cli.config_effective import load_user_config_effective
            cfg_path = home / "config.yaml"
            if not config_exists(cfg_path):
                by_home[home_key] = self._fallback_model = None
                return self._fallback_model
            # fail_closed: a torn mid-edit write must raise so the per-home last known-good chain
            # below survives, instead of being WIPED by an empty fail-open result.
            cfg = load_user_config_effective(cfg_path, fail_closed=True)
        except Exception:
            logger.debug("fallback_providers refresh: config.yaml read failed; keeping last known-good chain", exc_info=True)
            self._fallback_model = by_home.get(home_key, self._fallback_model)
            return self._fallback_model

        by_home[home_key] = self._fallback_model = get_fallback_chain(cfg) or None
        return self._fallback_model

    @staticmethod
    def _apply_fallback_chain_to_agent(agent: Any, chain: list | None) -> None:
        """Keep a cached agent's fallback chain aligned with current config.

        Skips the rewrite while a cooldown holds the agent on an activated fallback provider
        (``restore_primary_runtime`` owns that lifecycle); otherwise replaces the chain so
        mid-uptime ``fallback_providers`` edits apply without a restart.

        When primary is active (or cooldown expired), replace the chain so mid-uptime ``fallback_providers``
        edits take effect without requiring a gateway restart (#60955).
        """
        if agent is None:
            return
        new_chain = list(chain or [])
        pinned = getattr(agent, "_pinned_fallback_model", None)
        if isinstance(pinned, str) and pinned:
            from hermes_cli.fallback_config import same_model_fallbacks
            new_chain = same_model_fallbacks(new_chain, pinned)
        rate_limited_until = getattr(agent, "_rate_limited_until", 0) or 0
        if getattr(agent, "_fallback_activated", False) and rate_limited_until > hermes_time.deadline_clock():
            return
        old_chain = list(getattr(agent, "_fallback_chain", []) or [])
        agent._fallback_chain = new_chain
        agent._fallback_model = new_chain[0] if new_chain else None
        if not getattr(agent, "_fallback_activated", False):
            agent._fallback_index = 0
        # A config edit means the user changed something — drop the session-scoped unavailability
        # memo so re-configured entries (e.g. credentials added mid-uptime) get retried. Only on real
        # content change, so the per-message no-op refresh keeps the memo's rate-limiting benefit.
        # See #60955.
        if new_chain != old_chain:
            unavailable = getattr(agent, "_unavailable_fallback_keys", None)
            if unavailable:
                unavailable.clear()
