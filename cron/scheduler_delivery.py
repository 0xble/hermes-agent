"""Cron delivery: target resolution (origin/home/explicit/bot-chat/room), transcript mirroring and
session seeding, live-adapter / relay / standalone send lanes, and ``_deliver_result``.

Split out of ``cron.scheduler``. Import names from this module directly (``cron.scheduler`` only
imports the few it calls itself). Origin-resident helpers and sibling split modules are reached
late-bound (``_sched`` / module refs at the bottom) so monkeypatching the defining module works.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import logging
import os
import time
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, List, Optional

from gateway.inbound_reply_context import record_cron_delivery, recording_cron_delivery
from cron.scheduler_delivery_media import _send_media_via_adapter
from gateway.delivery_ledger import (
    SHORT_FLOOD_WAIT_BUDGET_SECONDS as _LIVE_FLOOD_WAIT_BUDGET_SECS,
    short_flood_wait as _short_flood_wait,
)

_LIVE_RECONNECT_WAIT_BUDGET_SECS = 120.0
_LIVE_RECONNECT_BACKOFF_SECS = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0)


# Log-record parity with the origin module.
logger = logging.getLogger("cron.scheduler")


# Validates user-supplied delivery platform names, preventing env-var enumeration via crafted names.
# Plugin platforms are known through ``PlatformEntry.cron_deliver_env_var``; these rows have none:
# ``webhook`` is core-only and ``wecom_callback`` (a ``wecom`` plugin sibling) delivers only to its
# config.yaml ``home_channel``.
_KNOWN_DELIVERY_PLATFORMS = frozenset({"webhook", "wecom_callback"})

# Gateway platforms whose adapter declares ``supports_async_delivery = False`` (request/response
# only, ``send()`` is a stub) — a cron report can never reach them, so they are never a
# deliver=origin destination.
_NON_PUSH_ORIGIN_PLATFORMS = frozenset({"api_server"})

# Home-target platforms tried first, in this order, by ``deliver=origin`` with no origin (first
# platform with a home chat wins) and ``deliver=all``; their env var is the plugin's
# ``cron_deliver_env_var``. Other plugin platforms follow by name (a fresh process loads deferred
# entries in name order, so this is the order they had when they trailed a static table).
_HOME_TARGET_PRIORITY = (
    "matrix", "telegram", "discord", "slack", "signal", "mattermost", "sms", "email", "dingtalk",
    "feishu", "wecom", "weixin", "bluebubbles", "qqbot", "whatsapp", "whatsapp_cloud",
)

# Back-compat: primary env var -> previous name, consulted when the primary is unset.
_LEGACY_HOME_TARGET_ENV_VARS = {"QQBOT_HOME_CHANNEL": "QQ_HOME_CHANNEL"}






def _fresh_thread_overrides_origin_topic(pconfig) -> bool:
    """``platforms.<p>.extra.cron_fresh_thread_per_run: true``: a continuable job created inside a
    topic/thread opens a fresh thread per run instead of delivering back to its origin topic
    (#76548). Off by default; any value but a boolean ``true`` keeps the origin topic and warns."""
    extra = getattr(pconfig, "extra", None) or {}
    raw = extra.get("cron_fresh_thread_per_run", False) if isinstance(extra, dict) else False
    if isinstance(raw, bool):
        return raw
    logger.warning("cron_fresh_thread_per_run must be true or false, got %r; keeping the origin topic", raw)
    return False


def _origin_thread_is(job: dict, thread_id) -> bool:
    """Whether ``thread_id`` is the thread/topic recorded on the job's own origin."""
    origin_thread = (_resolve_origin(job) or {}).get("thread_id")
    return origin_thread is not None and str(origin_thread) == str(thread_id)


def _resolve_origin(job: dict) -> Optional[dict]:
    """Extract origin info from a job. Non-dict origins (provenance strings, hand-edited
    jobs.json) are treated as missing — otherwise every fire crashed on ``origin.get``.

    Without this guard, a job tagged with e.g. ``"combined-digest-replaces-x-and-y"`` crashed every fire
    attempt with ``'str' object has no attribute 'get'`` — ``mark_job_run`` recorded the failure, but the
    next tick re-loaded the same poisoned origin and crashed identically until the field was patched
    manually (#18722).
    """
    origin = job.get("origin")
    if isinstance(origin, dict) and origin.get("platform") and origin.get("chat_id"):
        # Jobs stamped before non-push origins stopped being captured (#69304): the api_server
        # adapter's send() is a stub, so honouring this origin fails every fire with
        # last_status=ok. Treat it as missing so deliver=origin takes the home-channel fallback.
        if str(origin["platform"]).lower() in _NON_PUSH_ORIGIN_PLATFORMS:
            return None
        return origin
    return None






# Provenance rank for the dedup OR-merge in _resolve_delivery_targets (higher = stronger mirror
# claim). Broadcasts rank 0 so "origin,all"/"all,origin" keep the origin tag regardless of order.
_MIRROR_PROVENANCE_RANK = {"origin": 3, "origin_fallback": 2, "home": 2, "explicit": 1}














# chat_type slot a platform's adapter puts on a NON-DM in-thread reply. Discord (and the default)
# key the shared "thread" lane; Slack, Matrix and Telegram (forum topics: ``_build_message_event``
# types every supergroup "group") keep the parent channel/room's "group" — a seed on the wrong slot
# is a row no reply ever resolves to (#111896, #112918).
_THREAD_REPLY_CHAT_TYPE = {"slack": "group", "matrix": "group", "telegram": "group"}










def _cron_job_origin_log_suffix(job: dict) -> str:
    """Secret-free provenance suffix (origin platform/chat/source-IP fields) for security warnings
    about a bad stored ``context_from`` reference, where no live request object exists."""
    origin = job.get("origin")
    if not isinstance(origin, dict):
        return ""
    fields = []
    for key in ("platform", "chat_id", "thread_id", "source_ip", "remote", "forwarded_for"):
        value = origin.get(key)
        if value is None:
            continue
        text = str(value).replace("\r", " ").replace("\n", " ").strip()
        if text:
            fields.append(f"origin_{key}={text[:200]!r}")
    return " " + " ".join(fields) if fields else ""


def _plugin_cron_env_var(platform_name: str) -> str:
    """Cron home-channel env var registered by a plugin ``PlatformEntry.cron_deliver_env_var``."""
    with contextlib.suppress(Exception):
        from hermes_cli.plugins import discover_plugins
        discover_plugins()  # idempotent
        from gateway.platform_registry import platform_registry
        entry = platform_registry.get(platform_name.lower())
        if entry and entry.cron_deliver_env_var:
            return entry.cron_deliver_env_var
    return ""


def _is_known_delivery_platform(platform_name: str) -> bool:
    """Valid cron delivery platform: built-in, or plugin with a ``cron_deliver_env_var``."""
    name = platform_name.lower()
    return name in _KNOWN_DELIVERY_PLATFORMS or bool(_plugin_cron_env_var(name))


def _resolve_home_env_var(platform_name: str) -> str:
    """Env var name for a platform's cron home channel (``PlatformEntry.cron_deliver_env_var``)."""
    return _plugin_cron_env_var(platform_name.lower())


def _get_config_home_channel(platform_name: str):
    """Persisted ``HomeChannel`` from gateway config — the canonical store ``/sethome`` writes.
    The ``<PLATFORM>_HOME_CHANNEL`` env var is only a best-effort mirror; relay-fronted platforms
    may exist solely in config.yaml, so reading only the env mirror would drop their delivery."""
    try:
        from gateway.config import load_gateway_config, Platform
        return load_gateway_config().get_home_channel(Platform(platform_name.lower()))
    except Exception:
        logger.debug(
            "config home_channel lookup failed for platform %r", platform_name, exc_info=True)
        return None


def _home_env_lookup(env_var: str, suffix: str = "", *, strip: bool = False) -> str:
    """Value of ``<env_var><suffix>``, falling back to the legacy name (same suffix) when unset.
    Reads via ``get_secret``, not ``os.getenv``: in a multiplex gateway the tick runs with the
    job-owning profile's secret scope (run_one_job sets it), so this resolves the OWNING profile's
    value, not the host environ. ``os.getenv`` only if the scope module is missing."""
    try:
        from agent.secret_scope import get_secret
    except Exception:
        get_secret = None  # type: ignore

    def read(name: str) -> str:
        value = (get_secret(name, "") or "") if get_secret is not None else os.getenv(name, "")
        return value.strip() if strip else value

    value = read(env_var + suffix)
    legacy = _LEGACY_HOME_TARGET_ENV_VARS.get(env_var)
    if not value and legacy:
        value = read(legacy + suffix)
    return value


def _env_home_target_chat_id(platform_name: str) -> str:
    """Home chat id from the env mirror only (no config).

    Reads through ``get_secret`` (not raw ``os.getenv``) so a profile-scoped secret scope wins in a
    multiplex gateway. ``DISCORD_HOME_CHANNEL`` lives in each profile's ``.env``; in a multiplex process the
    winning cron tick runs with the job-owning profile's scope installed (run_one_job sets it), so reading
    via ``get_secret`` resolves the OWNING profile's chat id rather than the host process's ``os.environ``
    (#83182, chat-id leg — the token leg was fixed earlier; chat id / thread id resolve through the same
    leak).
    """
    env_var = _resolve_home_env_var(platform_name)
    return _home_env_lookup(env_var) if env_var else ""


def _get_home_target_chat_id(platform_name: str) -> str:
    """Home target chat id: env var (first, so operator overrides win) → legacy env var →
    config.yaml ``home_channel``."""
    value = _env_home_target_chat_id(platform_name)
    if value:
        return value
    home = _get_config_home_channel(platform_name)
    return str(home.chat_id) if home is not None and home.chat_id else ""


def _get_home_target_thread_id(platform_name: str) -> Optional[str]:
    """Optional thread/topic id for a platform home target. Telegram: ``TELEGRAM_CRON_THREAD_ID``
    overrides ``TELEGRAM_HOME_CHANNEL_THREAD_ID`` — in topic mode a root-DM delivery lands in the
    system-only lobby where the user cannot reply.

    When topic mode is enabled, deliveries that land in the root DM (thread_id unset) end up in the
    system-only lobby where the user cannot reply — the gateway returns the lobby reminder and drops
    ``reply_to_message_id`` (#24409). Pointing cron at a dedicated topic via this env var lets replies work
    as expected without changing the lobby invariant.
    """
    if platform_name.lower() == "telegram":
        cron_thread = _home_env_lookup("TELEGRAM_CRON_THREAD_ID", strip=True)
        if cron_thread:
            return cron_thread
    env_var = _resolve_home_env_var(platform_name)
    value = _home_env_lookup(env_var, "_THREAD_ID", strip=True) if env_var else ""
    if value:
        return value
    # config.yaml fallback only when the chat id also came from config (an env-provided chat id
    # keeps its env-provided thread semantics).
    if not _env_home_target_chat_id(platform_name):
        home = _get_config_home_channel(platform_name)
        if home is not None and home.thread_id:
            return str(home.thread_id)
    return None


def _home_target_order(named: list) -> list:
    """*named* with ``_HOME_TARGET_PRIORITY`` members first, the rest in their given order."""
    return [n for n in _HOME_TARGET_PRIORITY if n in named] + [n for n in named if n not in _HOME_TARGET_PRIORITY]


def _iter_home_target_platforms():
    """Iterate plugin platform names that expose a home channel, ``_HOME_TARGET_PRIORITY`` first."""
    with contextlib.suppress(Exception):
        from hermes_cli.plugins import discover_plugins
        discover_plugins()  # idempotent
        from gateway.platform_registry import platform_registry
        yield from _home_target_order([e.name for e in platform_registry.plugin_entries() if e.cron_deliver_env_var])


# Core-owned platforms a saved home channel may name without any plugin registering them.
_CORE_HOME_PLATFORMS = _KNOWN_DELIVERY_PLATFORMS | _NON_PUSH_ORIGIN_PLATFORMS | {"local", "relay", "msgraph_webhook"}


def _unloaded_home_platforms() -> list[str]:
    """Platforms with a home chat saved in config.yaml (what ``/sethome`` writes) that no loaded plugin
    registers in this profile (not installed, not enabled, failed to load). Read raw, because
    ``load_gateway_config`` drops a block whose platform nothing registers, so ``origin``/``all`` would
    otherwise skip that home without a word."""
    from gateway.platform_registry import platform_registry
    try:
        blocks = (_sched.load_config() or {}).get("platforms") or {}
    except Exception:
        logger.debug("cron: config.yaml unreadable for saved home channels", exc_info=True)
        return []
    saved = sorted(
        str(name).lower() for name, block in blocks.items()
        if isinstance(block, dict) and isinstance(block.get("home_channel"), dict)
        and block["home_channel"].get("chat_id"))
    list(_iter_home_target_platforms())  # discovers plugins so the registry lookups below are final
    return [n for n in saved if n not in _CORE_HOME_PLATFORMS and platform_registry.get(n) is None]


def _unloaded_home_error(platform_name: str) -> str:
    """Job-result text for a saved home channel skipped because its platform plugin is not loaded."""
    from hermes_cli.left_core_migration import platform_install_hint
    remedy = platform_install_hint(platform_name) or (
        f". Install or enable the plugin that provides '{platform_name}' (`hermes plugins list`)")
    return (f"{platform_name} home channel skipped: no loaded plugin provides the platform{remedy}, "
            f"or remove platforms.{platform_name}.home_channel from config.yaml")


def _note_unloaded_homes(names, skipped: Optional[list]) -> None:
    for name in names:
        if skipped is not None and (error := _unloaded_home_error(name)) not in skipped:
            skipped.append(error)


def _relay_fronted_delivery_platforms(connected: set) -> set:
    """Logical platforms deliverable through a connected relay. ``get_connected_platforms()`` only
    sees native platforms; fronted ones come from the same ``GATEWAY_RELAY_PLATFORMS`` stamp
    fire-time routing uses (validation symmetric with routing). No relay -> empty set."""
    if "relay" not in connected:
        return set()
    try:
        from gateway.relay import relay_fronted_platforms
        return relay_fronted_platforms()
    except Exception:
        logger.debug("relay fronted-platform lookup failed", exc_info=True)
        return set()


def cron_delivery_targets() -> list[dict]:
    """Platforms a cron job can auto-deliver to (single source of truth for UIs): valid delivery
    platform AND gateway-configured; ``home_target_set`` flags whether the home channel exists.
    ``{"id", "name", "home_target_set", "home_env_var"}`` dicts in canonical order; callers
    prepend the implicit ``local`` option themselves."""
    targets: list[dict] = []
    try:
        from gateway.config import load_gateway_config
        connected = {p.value for p in load_gateway_config().get_connected_platforms()}
        connected |= _relay_fronted_delivery_platforms(connected)
    except Exception:
        logger.debug("cron_delivery_targets: gateway config unavailable", exc_info=True)
        connected = set()

    for name in _iter_home_target_platforms():
        if name not in connected or not _is_known_delivery_platform(name):
            continue
        targets.append({
            "id": name,
            "name": name.replace("_", " ").title(),
            "home_target_set": bool(_get_home_target_chat_id(name)),
            "home_env_var": _resolve_home_env_var(name) or None})

    # Bot Chat targets: one per local profile (machine-local; no gateway config or home channel).
    try:
        from hermes_cli.profiles import list_profile_names
        for profile_name in list_profile_names():
            targets.append({
                "id": f"{BOT_CHAT_PLATFORM}:{profile_name}",
                "name": f"Bot Chat ({profile_name})",
                "home_target_set": True,
                "home_env_var": None})
    except Exception:
        logger.debug("cron_delivery_targets: profile listing unavailable", exc_info=True)
    return targets


def _origin_thread_is_stale(origin: dict) -> bool:
    """True when a Slack origin's thread is a stale creation-turn artifact. Thread-per-message
    Slack stamps each top-level message id as the session thread (a KEY, not a location); old jobs
    carry it as ``origin.thread_id``. Heuristic: if the origin chat IS the Slack home chat, the
    pinned thread is that artifact and delivery goes top-level (or to the home target's thread)."""
    if str(origin.get("platform") or "").lower() != "slack" or not origin.get("thread_id"):
        return False
    home_chat = _get_home_target_chat_id("slack")
    return bool(home_chat) and str(origin.get("chat_id")) == str(home_chat)


def _origin_delivery_thread(origin: dict):
    """The thread a deliver=origin job should use, stale stamps dropped."""
    if _origin_thread_is_stale(origin):
        return _get_home_target_thread_id("slack") or None
    return origin.get("thread_id")


def _home_target(platform_name: str, chat_id: str, resolved_from: Optional[str] = None) -> dict:
    """Target dict for a platform's configured home channel (+ optional mirror provenance)."""
    target = {
        "platform": platform_name,
        "chat_id": chat_id,
        "thread_id": _get_home_target_thread_id(platform_name)}
    if resolved_from:
        target["_resolved_from"] = resolved_from
    return target


def _resolve_single_delivery_target(
    job: dict, deliver_value: str, *, from_broadcast: bool = False, skipped: Optional[list] = None
) -> Optional[dict]:
    """Resolve one concrete auto-delivery target for a cron job.

    ``from_broadcast`` marks a bare-platform token that was produced by expanding a broadcast
    token (``all``) rather than written by the user; broadcast expansions carry no mirror
    provenance (fan-out is never continuable), while a user-written bare platform token is a
    deliberate home-channel address and gets the ``home`` tag. ``skipped`` collects the error of
    each saved home the origin fallback passed over because its platform plugin is not loaded."""
    origin = _resolve_origin(job)
    if deliver_value == "local":
        return None
    room_address = parse_room_deliver_token(deliver_value)
    if room_address is not None:
        return resolve_room_target(job, room_address)
    # Must precede the generic platform:chat_id split so the profile name isn't parsed as chat_id.
    bot_chat_profile = parse_bot_chat_deliver_token(deliver_value)
    if bot_chat_profile is not None:
        return _resolve_bot_chat_target(job, bot_chat_profile)

    if deliver_value == "origin":
        if origin:
            return {
                "platform": origin["platform"],
                "chat_id": str(origin["chat_id"]),
                "thread_id": _origin_delivery_thread(origin),
                "_resolved_from": "origin",  # provenance for _target_mirror_eligible
            }
        # No origin (API/script job): fall back to a home channel instead of silently dropping. A saved
        # home ranked ahead of the one chosen but whose plugin is not loaded is reported, not skipped silently.
        deliverable = list(_iter_home_target_platforms())
        unloaded = [n for n in _unloaded_home_platforms() if n not in deliverable]
        for platform_name in _home_target_order(deliverable + unloaded):
            if platform_name in unloaded:
                _note_unloaded_homes([platform_name], skipped)
                continue
            chat_id = _get_home_target_chat_id(platform_name)
            if chat_id:
                logger.info(
                    "Job '%s' has deliver=origin but no origin; falling back to %s home channel",
                    job.get("name", job.get("id", "?")), platform_name)
                # Stands in for the primary conversation (NOT a broadcast): mirror-eligible.
                return _home_target(platform_name, chat_id, "origin_fallback")
        return None

    if ":" in deliver_value:
        platform_name, rest = deliver_value.split(":", 1)
        platform_key = platform_name.lower()
        from gateway.outbound.send import prepare_send_message_platforms, resolve_send_target
        prepare_send_message_platforms()
        # pass_unresolved_references: no model in the loop to react; an unknown-to-directory target
        # must reach the adapter as written or the job's output is silently lost.
        chat_id, thread_id, resolution_error = resolve_send_target(
            platform_key, rest, pass_unresolved_references=True)
        if resolution_error:
            logger.warning("Invalid cron delivery target '%s': %s", deliver_value, resolution_error)
            return None
        # Chat-only target on the origin chat adopts the origin lane where it is a durable place
        # (Telegram topic, Slack thread); Matrix/Mattermost threads are per-message ids -> top-level.
        if (
            thread_id is None and platform_key in ("telegram", "slack")
            and origin
            and str(origin.get("platform") or "").lower() == platform_key
            and str(origin.get("chat_id")) == str(chat_id)
            and origin.get("thread_id")
            and not _origin_thread_is_stale(origin)
        ):
            thread_id = origin.get("thread_id")
        return {
            "platform": platform_name,
            "chat_id": chat_id,
            "thread_id": thread_id,
            "_resolved_from": "explicit",  # mirror-eligible only under attach_to_session opt-in
        }
    platform_name = deliver_value
    home_provenance = None if from_broadcast else "home"
    if origin and origin.get("platform") == platform_name:
        chat_id = _get_home_target_chat_id(platform_name)
        if chat_id:
            return _home_target(platform_name, chat_id, home_provenance)
        # No home configured: falls back to the origin chat. No tag needed — the
        # origin-match check in _target_mirror_eligible already covers this target.
        return {
            "platform": platform_name,
            "chat_id": str(origin["chat_id"]),
            "thread_id": origin.get("thread_id"),
        }
    if not _is_known_delivery_platform(platform_name):
        _note_unloaded_homes([n for n in _unloaded_home_platforms() if n == platform_name.lower()], skipped)
        return None
    chat_id = _get_home_target_chat_id(platform_name)
    return _home_target(platform_name, chat_id, home_provenance) if chat_id else None


def _get_standalone_send_timeout() -> int:
    """Wall-clock bound for one standalone-lane send (#115469).

    ``_send_to_platform``'s gateway-loop dispatch deliberately awaits its future with no
    timeout ("the adapter and outer _run_async bound the wait") — but on this lane the
    outer runner is a bare ``asyncio.run``, not ``model_tools._run_async``, so without a
    bound here a reconnecting transport pins the run (and the restart drain behind it)
    indefinitely. Mirrors the sibling lanes: live dispatch ``future.result(timeout=60)``,
    thread fallback ``result(timeout=30)``. ``cron.standalone_send_timeout_seconds``;
    default 60."""
    try:
        cfg = _sched.load_config()
        value = int(cfg.get("cron", {}).get("standalone_send_timeout_seconds", 60))
        return value if value > 0 else 60
    except Exception:
        return 60


def bot_chat_message(job: dict, content: str) -> str:
    """The inbound Bot Chat turn text for one cron output.

    Outward lane: this text becomes an inbound turn in another profile's Bot Chat through the
    live owner's durable admission record, so it gets the same fail-closed scrub as the chat
    message and the session mirror; the admitted record carries the scrubbed copy, never the raw
    output.
    """
    content = _redact_cron_payload(content, "bot-chat payload")
    job_name = _redact_cron_payload(job.get("name", job.get("id", "?")), "job name")
    return (
        f'[Cronjob "{job_name}" output — '
        f"scheduled job, not the user. Review it, act on anything that needs action, and "
        f"summarize for the chat.]\n\n{content}"
    )


def _deliver_to_bot_chat(job: dict, content: str, profile: str, *,
                         for_failure: bool = False) -> Optional[str]:
    """Admit job output to the target profile's authority as a real inbound Bot Chat turn.

    None means the target's durable receipt is settled (or a failure notice was recorded as
    ``suppressed`` — a durable disposition, never a send — and flagged on the job); anything
    else is an explicit unverified status string so Optional[str] callers cannot misreport
    admission as delivery. ``profile`` is ``""`` for the job's own profile. There is no
    second-writer fallback: a target whose authority is not ready gets the payload parked under
    the same delivery id (``cron.bot_chat_legacy.defer``) and admitted by a later tick.
    """
    import hashlib
    import json
    import uuid
    from hermes_constants import get_hermes_home
    from hermes_cli.profiles import get_profile_dir
    from tools.bot_live_delivery import (
        deliver_to_live_owner, find_canonical_live_owner, read_delivery_result,
    )

    job_id = job.get("id", "?")
    profile_label = profile or "(own)"
    message = bot_chat_message(job, content)
    try:
        source_home = get_hermes_home().resolve()
        home = (get_profile_dir(profile) if profile else source_home).resolve()
        from gateway.warning_notifications import warning_notifications_enabled
        from hermes_cli.config_effective import load_user_config_effective
        suppress_notification = for_failure and not warning_notifications_enabled(
            BOT_CHAT_POLICY_PLATFORM, load_user_config_effective(home / "config.yaml"))
        # run_one_job/claim_fire attach the durable execution id before delivery. The
        # transient fallback supports direct helper callers, never deduping recurring
        # runs by their (potentially identical) output or previous last_run timestamp.
        run_id = job.get("execution_id")
        if not run_id:
            run_id = job.setdefault("_bot_chat_run_id", uuid.uuid4().hex)
        key = hashlib.sha256(json.dumps(
            [str(source_home), job_id, str(run_id), str(home)],
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        # Read BEFORE discovery: the previous owner may have exited after accepting.
        receipt = read_delivery_result(home, key)
        target = f"bot-chat:{profile_label}"
        if receipt is None and suppress_notification:
            # Suppression is a durable disposition, not a send: the failure notice is booked
            # against the job and never handed to the owner (the target profile hides
            # warning notifications).
            job.setdefault("_bot_chat_delivery_receipts", {})[target] = {
                "status": "suppressed", "delivery_id": key}
            job["_notification_all_targets_suppressed"] = True
            return None
        if receipt is None:
            try:
                owner = find_canonical_live_owner(home)
            except ValueError:  # the target's gateway is down or starting: not a disposition
                from cron.bot_chat_legacy import defer
                defer(key, job, content, home, for_failure=for_failure)
                job.setdefault("_bot_chat_delivery_receipts", {})[target] = {"status": "queued", "delivery_id": key}
                return f"{target} queued (receipt {key}): target profile not running; admitted once it is"
            if owner is None:
                return f"bot-chat delivery to profile '{profile_label}' unverified: no canonical Bot Chat"
            # A failure notice rides as ``diagnostic`` so the target's reply stays muted.
            receipt = deliver_to_live_owner(home, owner, message, delivery_id=key,
                **({"notification_category": "diagnostic"} if for_failure else {}))
        if (receipt["message"] != message
                or receipt.get("notification_category", "result") != ("diagnostic" if for_failure else "result")):
            raise ValueError("delivery id already belongs to a different payload")
        status = receipt["status"]
        receipts = job.setdefault("_bot_chat_delivery_receipts", {})
        receipts[target] = {"status": status, "delivery_id": key}
        logger.info("Job '%s': Bot Chat %s receipt=%s status=%s",
                    job_id, profile_label, key, status)
        if status == "settled":
            return None
        detail = ("completion unverified; do not resend" if status in ("queued", "claimed")
                  else receipt.get("error") or receipt.get("reason") or "not completed")
        return f"{target} {status} (receipt {key}): {detail}"
    except Exception as exc:
        return f"bot-chat delivery to profile '{profile_label}' unverified: {exc}"


def _normalize_deliver_value(deliver) -> str:
    """Normalize ``deliver`` to its canonical comma-separated string; ``"local"`` when falsy.
    Lists/tuples (MCP clients, hand-edited jobs.json) are flattened — ``str(["telegram"])`` would
    yield ``"['telegram']"`` and fail resolution silently."""
    if deliver is None or deliver == "":
        return "local"
    if isinstance(deliver, (list, tuple)):
        parts = [str(p).strip() for p in deliver if str(p).strip()]
        return ",".join(parts) if parts else "local"
    return str(deliver)


# Routing tokens resolve at fire time (a job outlives platform wiring). ``all`` = platforms with a
# configured home chat_id (_expand_routing_tokens); ``bot-chat`` is NOT in ``all`` (costs a turn).
_ROUTING_TOKENS = frozenset({"all"})

# Pseudo-platform: deliver output as a real inbound turn into a profile's "Bot Chat" (not a mirror).
# ``bot-chat`` = own profile; ``bot-chat:<name>`` = named profile on THIS machine.
BOT_CHAT_PLATFORM = "bot-chat"
# Bot Chat is the TUI/Desktop transcript, so its warning policy is display.platforms.tui.
BOT_CHAT_POLICY_PLATFORM = "tui"


def parse_bot_chat_deliver_token(part: str) -> Optional[str]:
    """``bot-chat[:<name>]`` → ``""`` (own profile), the name, or ``None`` if not a bot-chat
    token. Token is case-insensitive; the name is normalized later by the profile layer."""
    raw = (part or "").strip()
    lowered = raw.lower()
    if lowered == BOT_CHAT_PLATFORM:
        return ""
    prefix = BOT_CHAT_PLATFORM + ":"
    if lowered.startswith(prefix):
        return raw[len(prefix):].strip()
    return None


def _resolve_bot_chat_target(job: dict, profile_arg: str) -> Optional[dict]:
    """Resolve a bot-chat token to a delivery target. ``""`` = own profile (no ``-p`` needed);
    otherwise the profile must exist locally — cross-machine delivery is intentionally unsupported
    so same-named profiles on other gateways can never be targeted by accident."""
    if not profile_arg:
        return {"platform": BOT_CHAT_PLATFORM, "chat_id": "", "thread_id": None}
    try:
        from hermes_cli.profiles import normalize_profile_name, profile_exists
        canon = normalize_profile_name(profile_arg)
        if not profile_exists(canon):
            logger.warning(
                "Job '%s': bot-chat delivery profile '%s' not found on this "
                "machine — skipping target",
                job.get("id", "?"), profile_arg)
            return None
        return {"platform": BOT_CHAT_PLATFORM, "chat_id": canon, "thread_id": None}
    except Exception:
        logger.warning(
            "Job '%s': failed to resolve bot-chat profile '%s'", job.get("id", "?"), profile_arg,
            exc_info=True,
        )
        return None


def _expand_routing_tokens(part: str) -> list[str]:
    """Expand ``all`` to every home-target platform with a configured chat_id; non-tokens pass
    through as a single-element list."""
    if part.lower() not in _ROUTING_TOKENS:
        return [part]
    return [p for p in _iter_home_target_platforms() if _get_home_target_chat_id(p)]


def _delivery_lane_value(job: dict, *, for_failure: bool = False):
    """Raw deliver-lane value for a run outcome: the failure lane when ``for_failure`` and the job
    overrides it, else ``deliver``. Bookkeeping (outcome classification, unresolved-origin, incident
    'alerted' marking) must read the SAME lane the notice was routed through (NS-788)."""
    if for_failure:
        failure_deliver = job.get("failure_deliver")
        if failure_deliver is not None and str(failure_deliver).strip():
            return failure_deliver
    return job.get("deliver", "local")


def _snapshot_delivery_job(job: Mapping[str, Any]) -> dict[str, Any]:
    """Capture the fields used by normal target resolution so mid-run edits do not affect hooks."""
    snapshot: dict[str, Any] = {
        "id": str(job["id"]),
        "name": str(job.get("name") or job["id"]),
    }
    if "deliver" in job:
        deliver = job["deliver"]
        snapshot["deliver"] = list(deliver) if isinstance(deliver, (list, tuple)) else deliver
    if "origin" in job:
        origin = job["origin"]
        snapshot["origin"] = dict(origin) if isinstance(origin, Mapping) else origin
    return snapshot


def _resolve_delivery_targets(
    job: dict, *, for_failure: bool = False, skipped: Optional[list] = None
) -> list[dict]:
    """Resolve auto-delivery targets from comma-separated ``deliver``; ``all`` expands to every
    platform with a home channel and combines with explicit targets. Dedup by (platform, chat_id,
    thread_id). ``for_failure=True`` (failure summaries, interrupted-run notices, drift/preflight
    alerts) resolves from ``failure_deliver`` INSTEAD when the job carries one —
    ``failure_deliver: local`` is the structural opt-out; absent, failures follow ``deliver``.
    ``skipped`` collects the error of each saved home channel ``all``/``origin`` could not reach
    because its platform plugin is not loaded, so the run reports it."""
    deliver = _normalize_deliver_value(_delivery_lane_value(job, for_failure=for_failure))
    if deliver == "local":
        return []

    seen = {}
    targets = []
    for raw in deliver.split(","):
        raw = raw.strip()
        if not raw:
            continue
        from_broadcast = raw.lower() in _ROUTING_TOKENS
        if from_broadcast:
            _note_unloaded_homes(_unloaded_home_platforms(), skipped)
        for part in _expand_routing_tokens(raw):
            target = _resolve_single_delivery_target(job, part, from_broadcast=from_broadcast, skipped=skipped)
            if not target:
                continue
            key = (target["platform"].lower(), str(target["chat_id"]), target.get("thread_id"))
            kept = seen.get(key)
            if kept is None:
                seen[key] = target
                targets.append(target)
            elif (
                # Keep origin/origin_fallback/home provenance regardless of broadcast token order.
                _MIRROR_PROVENANCE_RANK.get(str(target.get("_resolved_from") or ""), 0)
                > _MIRROR_PROVENANCE_RANK.get(str(kept.get("_resolved_from") or ""), 0)
            ):
                kept["_resolved_from"] = target.get("_resolved_from")
    return targets


def _resolve_delivery_target(job: dict) -> Optional[dict]:
    """Resolve the concrete auto-delivery target for a cron job, if any."""
    targets = _resolve_delivery_targets(job)
    return targets[0] if targets else None


from cron.scheduler_delivery_results import _deliver_bot_chat_result, _result_field


def _confirm_adapter_delivery(
    send_result, job_id: str = "?", unverified: Optional[list] = None) -> bool:
    """Return True only if ``send_result`` unambiguously confirms delivery. ``None`` or no
    ``success`` attr/key is NOT success (would log "delivered" while nothing was sent).
    ``delivered is False`` REJECTS even with truthy ``success`` (the silence-narration filter
    returns ``{"success": True, "delivered": False}``). No ``message_id``/``raw_response`` is still
    accepted (some adapters return a bare success) but logged at WARNING as UNVERIFIED.

    A live adapter that returns ``None`` (e.g. a swallowed exception, a busy platform, or a code path that
    returns early without producing a ``SendResult``) must NOT be treated as success — doing so causes the
    scheduler to log ``"delivered to <chat> via live adapter"`` while the gateway never actually sees the
    message (#47056).
    * No ``message_id`` and no ``raw_response`` means we have no positive evidence of a send. Telegram
    ``SendResult`` objects carry ``message_id``; the dict-filter shape does not. See #77763.
    """
    if send_result is None:
        return False
    if isinstance(send_result, dict):
        has_success = "success" in send_result
    else:
        has_success = hasattr(send_result, "success")
    if not has_success or not bool(_result_field(send_result, "success")):
        return False
    if _result_field(send_result, "delivered") is False:
        return False
    if (
        _result_field(send_result, "message_id") is None
        and not _result_field(send_result, "raw_response")
    ):
        logger.warning(
            "Job '%s': live adapter reported success with no delivery evidence "
            "(no message_id, no raw_response) — treating as delivered but "
            "UNVERIFIED",
            job_id)
        if unverified is not None:
            unverified.append(True)
    return True


def _is_channel_dm_topic(runtime_adapter: Any, chat_id: Any, loop: Any, job_id: str) -> bool:
    """Is an ambiguous ``telegram:<positive_chat_id>:<numeric_thread_id>`` target a channel
    Direct-Messages topic (``direct_messages_topic_id``) rather than a private-chat forum topic
    (``message_thread_id``)? Shape cannot decide; signal is ``get_chat_info`` type == ``channel``.
    Fails SAFE to False (thread routing) without a probe or on any probe error/timeout.

    Callers gate this on the ambiguous shape first (``telegram:<positive_chat_id>:<numeric_thread_id>``) —
    that shape is identical for both cases, so shape alone cannot decide (this was the #52060 regression).
    Probe the live adapter's ``get_chat_info`` once and only return True when the chat is a channel.
    See #22773.
    """
    # Resolve on the CLASS, not the instance: a MagicMock instance auto-creates a truthy
    # ``get_chat_info``, so an instance-level probe would misclassify test doubles.
    get_chat_info = getattr(type(runtime_adapter), "get_chat_info", None)
    if not callable(get_chat_info):
        return False
    try:
        from agent.async_utils import safe_schedule_threadsafe
        coro = get_chat_info(runtime_adapter, str(chat_id))
        future = safe_schedule_threadsafe(coro, loop)  # type: ignore[arg-type]
        if future is None:
            return False
        # Metadata-only call, so a shorter bound than the send waits is intentional.
        info = future.result(timeout=10)
    except Exception:
        logger.debug(
            "Job '%s': get_chat_info probe failed for chat=%s — "
            "defaulting to message_thread_id routing",
            job_id, chat_id, exc_info=True)
        return False
    is_channel = isinstance(info, dict) and str(info.get("type") or "").lower() == "channel"
    if is_channel:
        logger.info(
            "Job '%s': chat=%s is a channel — routing via direct_messages_topic_id",
            job_id, chat_id)
    return is_channel


def _cron_delivery_notify_enabled(cfg: Optional[dict]) -> bool:
    """Resolve ``cron.delivery.notify`` (default True). Only an explicit ``False`` disables; a
    missing/malformed section keeps the default so a typo cannot silently mute briefs."""
    try:
        cron_cfg = (cfg or {}).get("cron")
        delivery_cfg = cron_cfg.get("delivery") if isinstance(cron_cfg, dict) else None
        return not isinstance(delivery_cfg, dict) or delivery_cfg.get("notify", True) is not False
    except Exception:
        return True


def _record_delivery_verification(job: dict, unverified_targets: list) -> None:
    """Persist ``last_delivery_unverified``: list of ``platform:chat_id[:thread_id]`` targets acked with no
    evidence, or None, alongside queued Bot Chat receipts and ``last_delivery_reached_none`` (from the
    transient ``_delivery_reached_none``: no target received a failed delivery). Never raises."""
    new_value = list(unverified_targets) or None
    queued = {target: receipt for target, receipt in
              job.get("_bot_chat_delivery_receipts", {}).items()
              if receipt["status"] in ("queued", "claimed")} or None
    values = {key: value for key, value in {
        "last_delivery_unverified": new_value, "last_delivery_queued": queued,
        "last_delivery_reached_none": job.pop("_delivery_reached_none", None) or None,
        "last_delivery_formatting_degraded": list(job.get("_formatting_degraded_targets") or []) or None,
    }.items() if (job.get(key) or None) != value}
    if not values:
        return
    job.update(values)
    try:
        from cron.jobs import update_job
        update_job(job["id"], values)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Job '%s': could not record delivery verification: %s", job.get("id"), exc)


@dataclass
class _TargetDelivery:
    """Per-target delivery state shared by the live-adapter and standalone lanes."""

    job: dict
    platform: Any
    platform_name: str
    chat_id: str
    thread_id: Optional[str]
    transport: Any
    pconfig: Any
    runtime_adapter: Any
    target_adapters: Any
    config: Any
    loop: Any
    notify_delivery: bool
    origin: dict
    origin_target: bool
    origin_user_id: Optional[str]
    is_dm_target: bool
    mirror_text: str
    mirror_this_target: bool
    in_channel_surface: bool
    inchannel_continuable: bool
    opened_thread_id: Optional[str]
    live_adapter_ready: bool = False
    force_document: bool = False  # [[as_document]]: images go unrecompressed
    live_error: Optional[str] = None  # the live lane's own rejection string, e.g. "send_path_degraded"
    # The adapter's SendResult.retryable verdict for live_error (carried by DeliverySendError on the
    # exception arm, read off the SendResult on the unconfirmed arm). The string alone is ambiguous —
    # Telegram's "Not connected" is retryable while the bot client rebuilds, permanent when the fatal
    # is not — so the queue gate keys on this flag, not on widening a string set.
    live_retryable: Optional[bool] = None
    standalone_in_flight: bool = False  # the standalone send may have delivered (timeout, lost answer, partial)
    live_delivered_text: bool = False
    live_delivered_copy_count: int = 0

    @property
    def is_relay(self) -> bool:
        return self.transport is not None and self.transport.is_relay

    @property
    def where(self) -> str:
        # A topic-routed target without its thread id names the wrong lane in failure reports.
        base = f"{self.platform_name}:{self.chat_id}"
        return f"{base}:{self.thread_id}" if self.thread_id else base


def _note_target_error(job: dict, msg: str, errors: list) -> None:
    """Log a per-target delivery failure as a WARNING and record it in ``errors``."""
    logger.warning("Job '%s': %s", job["id"], msg)
    errors.append(msg)


def _warn_live_lane_failure(job: dict, msg: str, is_relay: bool, *, flood_held: bool = False) -> None:
    """Log a live-lane failure without promising an unsafe Telegram fallback."""
    if is_relay or flood_held:
        logger.warning("Job '%s': %s", job["id"], msg)
    else:
        logger.warning("Job '%s': %s, falling back to standalone", job["id"], msg)


def _live_flood_held(t: _TargetDelivery) -> bool:
    """Return whether the live rejection is a Telegram flood refusal.

    The standalone lane has its own durable flood guard, but entering it after a live
    rejection still creates a misleading fallback attempt and can bypass richer delivery
    semantics. Keep the scheduler fail-closed at the same boundary.
    """
    if str(t.platform_name).lower() != "telegram":
        return False
    from gateway.delivery_ledger import is_flood_error
    return is_flood_error(t.live_error)


def _resolve_target_transport(
    job: dict, platform, platform_name: str, target: dict, adapters, config):
    """Resolve ``(transport, pconfig, runtime_adapter, target_adapters)`` for one target, or
    ``(None, error)`` when it cannot be served (relay-fronted with no live transport, or not
    configured/enabled)."""
    from gateway.delivery import DeliveryTransport, resolve_delivery_transport
    target_adapters = adapters
    transport = None
    if isinstance(adapters, _preflight.SharedRouteAdapters):
        # Credentialless satellite: the primary adapter serves THIS target only when an exact
        # primary route maps it to this profile; a miss fails closed below.
        # See #101113.
        shared = adapters.get(platform, target)
        target_adapters = {platform: shared} if shared is not None else {}
        if shared is not None:
            # The PRIMARY's route authorized this exact native adapter. The satellite's own
            # ``platforms.<p>`` block describes a connector it never runs (no credential), so
            # neither its absence nor ``enabled: false`` may veto the shared transport; only its
            # non-credential settings (continuable surface, reply mode) are kept (#89302, #103701).
            from dataclasses import replace
            from gateway.config import PlatformConfig
            own = config.platforms.get(platform)
            transport = DeliveryTransport(
                shared, replace(own, enabled=True) if own is not None else PlatformConfig(enabled=True),
                platform)
    if transport is None:
        transport = resolve_delivery_transport(platform, config, target_adapters)
    if transport is not None:
        pconfig = transport.config
        runtime_adapter = transport.adapter
    else:
        # Relay-fronted platforms have NO standalone fallback (the connector owns the credential),
        # so surface that instead of the native configured/enabled gate, which misdiagnoses them.
        from gateway.relay import relay_fronted_platforms
        if platform_name in relay_fronted_platforms():
            return None, (
                f"platform '{platform_name}' is relay-fronted and has no "
                "live gateway transport; start the gateway (its ticker "
                "owns relay-fronted delivery and will fire the job on "
                "schedule)"
            )
        pconfig = config.platforms.get(platform)
        runtime_adapter = None

    if transport is not None and (transport.is_relay or pconfig is None):
        # Relay transport carries the RELAY adapter's config (enablement already checked): the
        # logical platform is deliberately NOT natively enabled. A live NATIVE adapter with no
        # ``platforms.<p>`` block is the same shape — the owning process already authorized the
        # adapter; "no config" is not "disabled" (#89302).
        if pconfig is None:
            from gateway.config import PlatformConfig
            pconfig = PlatformConfig(enabled=True)
    elif not pconfig or not pconfig.enabled:
        return None, f"platform '{platform_name}' not configured/enabled"
    return (transport, pconfig, runtime_adapter, target_adapters), None


def _inchannel_surface_supported(runtime_adapter, platform_name: str) -> bool:
    """D6 probe: can this adapter deliver a continuable in_channel brief on ``platform_name``?
    Per-platform check first (one RelayAdapter fronts N platforms; the scalar attr only carries
    the PRIMARY identity's bit); native adapters use the class attribute."""
    per_platform_check = getattr(
        runtime_adapter, "supports_inchannel_continuable_for_platform", None)
    if callable(per_platform_check):
        try:
            return bool(per_platform_check(platform_name))
        except Exception:
            return False
    return bool(getattr(runtime_adapter, "supports_inchannel_continuable", False))


def _named_dm_topic(t: _TargetDelivery) -> Optional[str]:
    """The topic NAME of a ``telegram:<positive chat id>:<topic name>`` target, else None."""
    from gateway.config import Platform
    from gateway.delivery import _looks_like_int, looks_like_telegram_private_chat_id
    if (t.platform == Platform.TELEGRAM and t.thread_id is not None
            and looks_like_telegram_private_chat_id(str(t.chat_id)) and not _looks_like_int(str(t.thread_id))):
        return str(t.thread_id)
    return None


def _live_route_metadata(t: _TargetDelivery) -> tuple[Optional[str], dict, dict]:
    """Compute ``(route_thread_id, route_metadata, media_metadata)`` for a live send, ONCE so text
    and media agree. ``telegram:<positive_chat_id>:<numeric_thread_id>`` is ambiguous (private
    forum topic vs channel DM topic need OPPOSITE routing) — see ``_is_channel_dm_topic``.
    ``thread_id`` rides in ``route_metadata`` to bypass the router's private-chat anchor rule."""
    from gateway.config import Platform
    from gateway.delivery import _looks_like_int, looks_like_telegram_private_chat_id
    job = t.job
    thread_id = t.thread_id
    is_ambiguous_telegram_topic = (
        t.platform == Platform.TELEGRAM
        and thread_id is not None
        and looks_like_telegram_private_chat_id(str(t.chat_id))
        and _looks_like_int(str(thread_id))
    )
    if is_ambiguous_telegram_topic and _is_channel_dm_topic(
        t.runtime_adapter, t.chat_id, t.loop, job["id"]):
        # Channel DM topic: direct_messages_topic_id, no bare thread_id; media mirrors text.
        # See #22773.
        route_thread_id = None
        route_metadata = {
            "direct_messages_topic_id": str(thread_id), "job_id": job["id"],
            "notify": t.notify_delivery,
        }
        if job.get("telegram_topic_owner_key") or job.get("topic_owner_key"):
            route_metadata["telegram_topic_owner_key"] = str(
                job.get("telegram_topic_owner_key") or job.get("topic_owner_key"))
        if job.get("telegram_topic_allow_parallel") or job.get("allow_parallel_topic"):
            route_metadata["telegram_topic_allow_parallel"] = True
        media_metadata = {"direct_messages_topic_id": str(thread_id), "notify": t.notify_delivery}
    else:
        # Forum-style topic or non-topic target: message_thread_id.
        # Put thread_id in *route_metadata* (not just the DeliveryTarget) deliberately — the
        # DeliveryRouter's private-chat topic detection (gateway/delivery.py) demands a reply anchor when
        # thread_id is absent from metadata; cron deliveries have no inbound reply anchor, so the metadata
        # key bypasses that check and lets the adapter route via a plain message_thread_id. See #52060.
        route_thread_id = str(thread_id) if thread_id is not None else None
        route_metadata = {"job_id": job["id"], "notify": t.notify_delivery}
        if job.get("telegram_topic_owner_key") or job.get("topic_owner_key"):
            route_metadata["telegram_topic_owner_key"] = str(
                job.get("telegram_topic_owner_key") or job.get("topic_owner_key"))
        if job.get("telegram_topic_allow_parallel") or job.get("allow_parallel_topic"):
            route_metadata["telegram_topic_allow_parallel"] = True
        if route_thread_id and _named_dm_topic(t) is None:
            route_metadata["thread_id"] = route_thread_id
        media_metadata = {"notify": t.notify_delivery}
        if thread_id:
            media_metadata["thread_id"] = thread_id

    media_metadata.update({key: route_metadata[key] for key in (
        "job_id", "telegram_topic_owner_key", "telegram_topic_allow_parallel") if key in route_metadata})
    # Relay egress discriminators (scope_id / user_id) from the persisted origin: the adapter's caches are cold
    # after a restart. See cron/scheduler_delivery_origin.py.
    _origin.stamp_origin_discriminators(t, route_metadata, media_metadata)
    return route_thread_id, route_metadata, media_metadata


_LIVE_SEND_CONFIRM_TIMEOUT_SECS = 60


def _short_reconnect_wait(error: BaseException, already_waited: float, attempt: int) -> Optional[float]:
    """Seconds to keep a reconnect-only live send on the rich path, or ``None`` to fall back."""
    from gateway.delivery_ledger import is_reconnect_only
    if not is_reconnect_only(error):
        return None
    if already_waited >= _LIVE_RECONNECT_WAIT_BUDGET_SECS:
        return None
    backoff = _LIVE_RECONNECT_BACKOFF_SECS[min(attempt, len(_LIVE_RECONNECT_BACKOFF_SECS) - 1)]
    # Clamp the last wait to the remaining budget so a reconnect anywhere inside the budget stays
    # on the rich path; rejecting an overshooting backoff would fall back up to a minute early.
    return min(backoff, _LIVE_RECONNECT_WAIT_BUDGET_SECS - already_waited)


def _live_send_text(
    t: _TargetDelivery, text_to_send: str, route_thread_id: Optional[str], route_metadata: dict, *,
    target_errors: list, delivery_errors: list, unverified_targets: list,
) -> tuple[bool, bool, Any]:
    """Schedule the text send on the gateway loop; returns ``(adapter_ok, timed_out, message_id)``.
    Re-raises a real send error so the caller falls through to standalone."""
    from agent.async_utils import safe_schedule_threadsafe
    from gateway.delivery import DeliveryRouter, DeliveryTarget, PartialDeliveryError
    job = t.job
    router = DeliveryRouter(t.config, t.target_adapters)
    route_target = DeliveryTarget(
        platform=t.platform, chat_id=str(t.chat_id), thread_id=route_thread_id, is_explicit=True)
    # Thread routing goes via the target, not a bare metadata "thread_id": the router only applies
    # its Telegram DM-topic detection when thread_id/message_thread_id are absent from metadata.
    # Send through the already-authorized transport: re-resolving from the plain target_adapters
    # dict cannot re-derive the SharedRouteAdapters satellite grant (the satellite owned
    # platforms.<p> block is disabled), yields None, and drops the delivery (#115656).
    flood_waited = 0.0
    reconnect_waited = 0.0
    reconnect_attempt = 0
    while True:
        # ``Future.cancel()`` cannot distinguish a coroutine that never reached the gateway loop from
        # one already sending. Record the coroutine's start before waiting so a wedged loop can fall
        # back safely without cancelling an in-flight rich send.
        dispatch_lock = threading.Lock()
        dispatch = {"started": False, "abandoned": False}

        async def _send_once():
            with dispatch_lock:
                if dispatch["abandoned"]:
                    return None
                dispatch["started"] = True
            import functools as _ft
            record_ids = _ft.partial(contextvars.copy_context().run, record_cron_delivery,
                                     t.platform_name, t.chat_id, text_to_send)
            return await recording_cron_delivery(router._deliver_to_platform(
                route_target, text_to_send, route_metadata, transport=t.transport), record_ids)

        future = safe_schedule_threadsafe(_send_once(), t.loop)
        if future is None:
            target_errors.append("live adapter event loop scheduling failed")
            return False, False, None
        try:
            send_result = future.result(timeout=_LIVE_SEND_CONFIRM_TIMEOUT_SECS)
        except TimeoutError:
            # Slow confirmation != failure. Never started (loop wedged): nothing was sent, so fall through
            # to standalone or it is silently dropped. Started: in flight (a paced multi-chunk send can
            # legitimately outlast the wait) — leave it running; a standalone resend would DUPLICATE.
            with dispatch_lock:
                dispatch["abandoned"] = not dispatch["started"]
            if dispatch["abandoned"]:
                future.cancel()
                msg = f"live adapter send to {t.where} timed out before the coroutine was dispatched"
                logger.warning("Job '%s': %s, falling back to standalone", job["id"], msg)
                target_errors.append(msg)
                return False, False, None
            logger.warning(
                "Job '%s': live adapter send to %s:%s timed out "
                "after %ss; already dispatched (in flight), "
                "assuming delivered (skipping standalone fallback "
                "to avoid duplicate)",
                job["id"], t.platform_name, t.chat_id, _LIVE_SEND_CONFIRM_TIMEOUT_SECS)
            return True, True, None
        except PartialDeliveryError as ex:
            # The head of a split send is already on screen: a standalone resend would duplicate it.
            raw = getattr(ex.result, "raw_response", None) or {}
            _note_target_error(
                job, f"live adapter send to {t.where} delivered {raw.get('delivered_chunks', '?')} of "
                f"{raw.get('total_chunks', '?')} chunks, then failed: {ex}", delivery_errors)
            return True, False, None
        except Exception as ex:
            # A short flood window is cheaper to sit out than the standalone lane, which cannot send
            # Telegram Rich Messages and degrades footnotes, tables and <details> to legacy markup.
            wait = _short_flood_wait(ex, flood_waited)
            if wait is not None:
                logger.info(
                    "Job '%s': live adapter send to %s hit %s; waiting %.1fs before retrying",
                    job["id"], t.where, ex, wait)
                time.sleep(wait)
                flood_waited += wait
                continue
            # send_path_degraded is a pre-send rejection while Telegram polling reconnects. Keep
            # retrying the live rich adapter with bounded backoff; only exhaustion reaches the
            # standalone fallback. Other platforms keep their immediate fallback.
            wait = (_short_reconnect_wait(ex, reconnect_waited, reconnect_attempt)
                    if str(t.platform_name).lower() == "telegram" else None)
            if wait is not None:
                logger.warning(
                    "Job '%s': live adapter send to %s is reconnecting (%s); "
                    "waiting %.1fs before retrying the rich path",
                    job["id"], t.where, ex, wait)
                time.sleep(wait)
                reconnect_waited += wait
                reconnect_attempt += 1
                continue
            # Real send error (not a slow confirmation): fall through to standalone. The router raises
            # a failed SendResult's error string, so this is where send_path_degraded arrives after its
            # bounded recovery window.
            t.live_error = str(ex)
            t.live_retryable = getattr(ex, "send_retryable", None)
            target_errors.append(f"live adapter send failed: {ex}")
            raise
        break

    # _deliver_to_platform returns a SendResult, or a plain dict {"success": True, "delivered":
    # False, ...} when the silence-narration filter drops the message.
    send_raw_response = _result_field(send_result, "raw_response")
    delivered_message_id = _result_field(send_result, "message_id")
    _evidence_gap: list = []
    send_success = _confirm_adapter_delivery(send_result, job["id"], _evidence_gap)
    if send_success and _evidence_gap:
        unverified_targets.append(t.where)

    if not send_success:
        if send_result is None:
            err, shape = "no response from adapter", "None"
        elif isinstance(send_result, dict):
            # A filtered drop carries no "error" — name the filter instead of reporting "unknown".
            err = send_result.get("error") or send_result.get("filtered") or "unknown"
            shape = "dict"
        else:
            err, shape = getattr(send_result, "error", None), type(send_result).__name__
        msg = f"live adapter send to {t.where} returned unconfirmed result ({shape}, error={err})"
        t.live_error = str(err) if err else None
        t.live_retryable = (send_result.get("retryable") if isinstance(send_result, dict)
                            else getattr(send_result, "retryable", None))
        _warn_live_lane_failure(job, msg, t.is_relay, flood_held=_live_flood_held(t))
        target_errors.append(msg)
        return False, False, None
    if send_raw_response and t.thread_id and send_raw_response.get("thread_fallback"):
        requested_thread_id = send_raw_response.get("requested_thread_id") or t.thread_id
        _note_target_error(
            job,
            f"configured thread_id {requested_thread_id} for "
            f"{t.where} was not found; delivered without thread_id",
            delivery_errors)
    return True, False, delivered_message_id


def _resolve_named_dm_topic(t: _TargetDelivery, topic_name: str, metadata: dict, delivery_errors: list,
                            n_media: int, *, refresh: bool) -> bool:
    """Resolve a named DM topic to its thread id through the router's resolver (cached by the
    adapter, so after a text send this is the id that send used), writing it to ``t.thread_id``
    (mirroring/seeding key on the numeric id) and ``metadata``. False = media dropped, never General."""
    from agent.async_utils import safe_schedule_threadsafe
    from gateway.delivery import _ensure_named_dm_topic, telegram_topic_owner_options
    future = safe_schedule_threadsafe(
        _ensure_named_dm_topic(t.runtime_adapter, str(t.chat_id), topic_name, refresh=refresh,
                               **telegram_topic_owner_options(metadata)), t.loop)
    try:
        if future is None:
            raise RuntimeError("gateway loop unavailable")
        t.thread_id = future.result(timeout=30)
    except Exception as e:  # any resolver/adapter failure drops the media for this target
        logger.warning("Job '%s': named DM topic %r unresolved", t.job["id"], topic_name, exc_info=True)
        if n_media:
            delivery_errors.append(f"{n_media} media attachment(s) not delivered to {t.where}: {e}")
        return False
    metadata.update(thread_id=t.thread_id, telegram_dm_topic_created_for_send=True)
    return True


def _live_send_media(
    t: _TargetDelivery, media_metadata: dict, media_files: list, delivery_errors: list,
    unverified_targets: list, topic_name: Optional[str] = None) -> None:
    """Send extracted media as native attachments with the same routing as the text send."""
    routed_media_metadata = dict(media_metadata or {})
    if t.is_relay:
        routed_media_metadata["_relay_logical_platform"] = t.platform.value
        logical_home = t.config.get_home_channel(t.platform)
        if logical_home is not None and logical_home.chat_id == t.chat_id:
            if logical_home.user_id:
                routed_media_metadata["user_id"] = logical_home.user_id
            if logical_home.scope_id:
                routed_media_metadata["scope_id"] = logical_home.scope_id
    _media_errors = _send_media_via_adapter(
        t.runtime_adapter, t.chat_id, media_files, routed_media_metadata or None, t.loop, t.job,
        platform=t.platform, force_document=t.force_document,
    )
    from gateway.delivery import telegram_topic_owner_options
    topic_options = telegram_topic_owner_options(routed_media_metadata)
    missing_topic = bool(_media_errors) and len(media_files) == sum("thread not found" in e.lower() for e in _media_errors)
    if topic_name and missing_topic and topic_options["owner_key"]:
        mark_unresolved = getattr(t.runtime_adapter, "mark_telegram_topic_owner_unresolved", None)
        if callable(mark_unresolved):
            mark_unresolved(t.chat_id, topic_options["owner_key"], reason="remote_topic_unavailable")
    elif (topic_name and missing_topic
            and _resolve_named_dm_topic(t, topic_name, routed_media_metadata, delivery_errors,
                                        len(media_files), refresh=True)):
        # Only legacy unowned targets may recreate a missing topic.
        _media_errors = _send_media_via_adapter(
            t.runtime_adapter, t.chat_id, media_files, routed_media_metadata, t.loop, t.job,
            platform=t.platform, force_document=t.force_document)
    if t.job.pop("_media_ack_lost", False) and t.where not in unverified_targets:
        unverified_targets.append(t.where)
    # Surface per-file failures into run status: text delivered but attachment lost is not ok.
    for _me in _media_errors:
        delivery_errors.append(f"{_me} (target {t.where})")


def _seed_live_delivery_sessions(t: _TargetDelivery, delivered_message_id) -> None:
    """After a confirmed live send, seed continuation session(s) and run the generic mirror.
    Thread seeding is deferred here so open-succeeds/deliver-fails never seeds an unseen brief."""
    job = t.job
    origin = t.origin
    seed_kwargs = dict(
        chat_name=origin.get("chat_name"), is_dm=t.is_dm_target, scope_id=origin.get("scope_id"))
    thread_seeded = False
    inchannel_seeded = False
    if t.opened_thread_id:
        _seed_cron_thread_session(
            job, t.runtime_adapter, t.platform_name, t.chat_id, t.opened_thread_id, t.mirror_text,
            **seed_kwargs,
        )
        thread_seeded = True
    # in_channel: CREATE + seed the flat session (the mirror only APPENDS to an existing one). Same
    # `inchannel_continuable` gate as the flatten in _deliver_result (must not drift). Origin
    # seed without mirror opt-in; others only via _inchannel_seed_allowed (user-less seed = orphan).
    if t.in_channel_surface and t.inchannel_continuable and not thread_seeded:
        inchannel_seeded = _seed_cron_channel_session(
            job, t.runtime_adapter, t.platform_name, t.chat_id, t.mirror_text,
            user_id=t.origin_user_id, **seed_kwargs)
        if not inchannel_seeded:
            logger.warning(
                "Job '%s': in_channel seed did NOT land on %s:%s "
                "— a plain reply will not see this brief",
                job["id"], t.platform_name, t.chat_id)
        # Companion THREAD seed: a reply in the brief's own thread keys to (chat, thread=<ts>),
        # which the flat seed never touches. Seed it too so BOTH reply surfaces continue the job.
        if delivered_message_id:
            _seed_cron_thread_session(
                job, t.runtime_adapter, t.platform_name, t.chat_id, str(delivered_message_id),
                t.mirror_text,
                **seed_kwargs)
    elif t.in_channel_surface and not t.inchannel_continuable:
        logger.warning(
            "Job '%s': in_channel delivery to %s:%s is not a "
            "continuable target (origin=%s:%s thread=%s; not the "
            "origin conversation, and not a mirror-eligible "
            "fallback/opted-in target the seed can key) — seed "
            "skipped; the plain mirror below may still apply",
            job["id"], t.platform_name, t.chat_id,
            origin.get("platform"), origin.get("chat_id"), origin.get("thread_id"))
    _maybe_mirror_cron_delivery(
        job, t.platform_name, t.chat_id, t.mirror_text, thread_id=t.thread_id,
        user_id=t.origin_user_id,
        enabled=t.mirror_this_target and not thread_seeded and not inchannel_seeded)


def _deliver_via_live_adapter(
    t: _TargetDelivery, cleaned_text: str, media_files: list, *, target_errors: list,
    delivery_errors: list, unverified_targets: list, copy_blocks: list[str] | None = None,
) -> bool:
    """Deliver one target via the live gateway adapter; True once delivered. ``target_errors`` =
    this lane's soft failures (surfaced only if standalone also fails); ``delivery_errors`` =
    partial failures (media, thread fallback) that surface even on success."""
    job = t.job
    route_thread_id, route_metadata, media_metadata = _live_route_metadata(t)
    delivered = False
    t.live_delivered_text = False
    t.live_delivered_copy_count = 0
    try:
        # Send cleaned text (MEDIA tags stripped) through the gateway's DeliveryRouter so it gets
        # the same platform routing as live messages (Telegram's three-mode topic routing).
        text_to_send = cleaned_text.strip()
        adapter_ok, timed_out, delivered_message_id = True, False, None
        if not text_to_send and not media_files and not copy_blocks:
            # Fail closed so the run reports the empty payload.
            _note_target_error(
                job, f"live adapter send skipped (empty text and no media) for {t.where}",
                target_errors)
            adapter_ok = False
        elif text_to_send:
            adapter_ok, timed_out, delivered_message_id = _live_send_text(
                t, text_to_send, route_thread_id, route_metadata,
                target_errors=target_errors, delivery_errors=delivery_errors,
                unverified_targets=unverified_targets,
            )
            if adapter_ok:
                t.live_delivered_text = bool(text_to_send)

        if adapter_ok:
            for copy_index, copy_block in enumerate(copy_blocks or []):
                copy_metadata = dict(route_metadata or {})
                copy_metadata["copy_block"] = True
                copy_metadata["plain"] = True
                block_ok, block_timed_out, _ = _live_send_text(
                    t, copy_block, route_thread_id, copy_metadata,
                    target_errors=target_errors, delivery_errors=delivery_errors,
                    unverified_targets=unverified_targets)
                if not block_ok:
                    adapter_ok, timed_out = False, block_timed_out
                    break
                t.live_delivered_copy_count = copy_index + 1
                if block_timed_out:
                    adapter_ok, timed_out = False, True
                    break

        # Send extracted media files as native attachments via the live adapter, using the same
        # DM-topic-aware routing as the text send (#22773 — media previously used a bare thread_id and
        # landed in the General lane for private DM topics). Skip on an in-flight confirmation timeout: the
        # gateway loop is contended, so each media send would also block its 30s budget, and the text
        # payload is already assumed delivered (#38922). Record the skipped attachments so the drop is
        # visible rather than silently lost.
        if (topic_name := _named_dm_topic(t)) is not None and adapter_ok and not timed_out:
            adapter_ok = _resolve_named_dm_topic(
                t, topic_name, media_metadata, delivery_errors, len(media_files), refresh=False) or bool(text_to_send)
        if adapter_ok and not timed_out and media_files:
            _live_send_media(t, media_metadata, media_files, delivery_errors, unverified_targets, topic_name)
        elif timed_out and media_files:
            _note_target_error(job, f"{len(media_files)} media attachment(s) not delivered to {t.where} "
                               "(live adapter confirmation timed out)", delivery_errors)

        if adapter_ok:
            logger.info(
                # Log WHERE it went: a wrong-lane ghost delivery looks like a real one without it (#77763).
                "Job '%s': delivered to %s:%s via live adapter thread=%s message_id=%s",
                job["id"], t.platform_name, t.chat_id,
                route_thread_id if route_thread_id is not None else "-",
                delivered_message_id if delivered_message_id is not None else "-")
            delivered = True
            if delivered_message_id is not None:
                job.setdefault("_last_delivery_message_ids", []).append(str(delivered_message_id))
            _seed_live_delivery_sessions(t, delivered_message_id)
    except Exception as e:
        err_msg = f"live adapter delivery to {t.where} failed: {e}"
        if not any(err_msg in err for err in target_errors):
            target_errors.append(err_msg)
        _warn_live_lane_failure(job, err_msg, t.is_relay, flood_held=_live_flood_held(t))
    return delivered


class _StandaloneTimeout(str):
    """Ambiguous standalone outcome: the Bot API request may still be in flight."""


def _standalone_send(
    t: _TargetDelivery, content: str, media_files: list, *, copy_block: bool = False) -> tuple[Any, Optional[str]]:
    """Run the standalone sender for one target: ``(result, None)`` or ``(None, error)`` (already
    logged — WARNING for a shutdown race, ERROR with traceback otherwise)."""
    from gateway.outbound.send import _send_to_platform
    job = t.job
    shutdown_msg = f"delivery to {t.where} skipped — interpreter is shutting down"

    send_timeout = _get_standalone_send_timeout()

    async def _send():
        # The bound lives inside the coroutine: the running-loop fallback below closes ``coro``
        # unstarted, and a wait_for wrapper created out here would be left never awaited.
        # notify: the live lane's metadata["notify"] (cron.delivery.notify), so a brief rings either way.
        return await asyncio.wait_for(_send_to_platform(
            t.platform, t.pconfig, t.chat_id, content, thread_id=t.thread_id,
            media_files=media_files, notify=t.notify_delivery,
            args={"copy_block": True} if copy_block else None), timeout=send_timeout)

    def _warned(msg: str) -> tuple[None, str]:
        logger.warning("Job '%s': %s", job["id"], msg)
        return None, msg

    def _failed(e) -> tuple[None, str]:
        msg = f"delivery to {t.where} failed: {e}"
        logger.error("Job '%s': %s", job["id"], msg, exc_info=True)
        return None, msg

    def _timed_out(seconds: int) -> tuple[None, str]:
        msg = _StandaloneTimeout(
            f"standalone send to {t.where} timed out after {seconds}s "
            "(the send may still be in flight)"
        )
        logger.error("Job '%s': %s", job["id"], msg)
        return None, msg

    # Interpreter finalizing (SIGTERM/restart/OOM): asyncio.run and a fresh ThreadPoolExecutor both
    # raise "cannot schedule new futures after interpreter shutdown" — warn, not ERROR traceback.
    if _sched._interpreter_shutting_down():
        return _warned(shutdown_msg)
    # The live lane failed closed on an empty payload; standalone senders don't (Telegram returns
    # success=True for empty content WITHOUT an API call) — a phantom delivery would result.
    if not content.strip() and not media_files:
        return _warned(f"standalone send skipped (empty text and no media) for {t.where}")
    coro = _send()
    try:
        return asyncio.run(coro), None
    except TimeoutError:
        # The send may still complete on the gateway loop (the dispatch shield keeps an in-flight
        # send un-cancelled); the run is released instead of waiting on it unbounded (#115469).
        return _timed_out(send_timeout)
    except RuntimeError as run_err:
        # asyncio.run() refuses inside a running loop; close the unstarted coro, retry in a thread.
        coro.close()
        if _sched._interpreter_shutting_down(run_err):
            return _warned(shutdown_msg)
        # The fallback can itself raise (SMTP, result timeout); catch it or remaining targets skip.
        try:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                # A fresh thread does NOT inherit the profile ContextVars (home override + secret
                # scope); run in the active context or the sender reads the default bot token.
                return pool.submit(contextvars.copy_context().run, asyncio.run, _send()).result(
                    timeout=30), None
            finally:
                pool.shutdown(wait=False)
        except TimeoutError:
            return _timed_out(30)
        except Exception as e:
            if _sched._interpreter_shutting_down(e):
                return _warned(shutdown_msg)
            return _failed(e)
    except Exception as e:
        return _failed(e)


def _mark_formatting_degraded(t: _TargetDelivery) -> None:
    """Record when Telegram had to use standalone after a transient live-path rejection."""
    if t.platform_name.lower() != "telegram":
        return
    from gateway.delivery_ledger import is_flood_error, is_reconnect_only
    if not (is_reconnect_only(t.live_error) or is_flood_error(t.live_error)):
        return
    targets = t.job.setdefault("_formatting_degraded_targets", [])
    if t.where not in targets:
        targets.append(t.where)
    logger.warning(
        "Job '%s': Telegram standalone fallback used for %s after transient live failure (%s); "
        "formatting_degraded=true",
        t.job.get("id"), t.where, t.live_error,
    )


def _deliver_standalone(
    t: _TargetDelivery, content: str, media_files: list, target_errors: list, delivery_errors: list,
    copy_blocks: list[str] | None = None,
) -> bool:
    """Standalone fallback for a target the live lane did not deliver."""
    job = t.job
    if t.is_relay:
        # Relay owns the destination and credential; a native retry could duplicate — fail closed.
        if not target_errors:
            target_errors.append(f"relay delivery to {t.where} failed")
        delivery_errors.extend(target_errors)
        return False
    if _live_flood_held(t):
        # The live adapter already recorded the platform deadline. Do not enter the standalone
        # sender at all: it cannot improve the outcome and a future fallback implementation must
        # never get a second chance to issue a request during the same penalty.
        msg = f"Telegram delivery deferred for {t.where}: flood-control deadline is active"
        logger.warning("Job '%s': %s", job["id"], msg)
        delivery_errors.extend([*target_errors, msg])
        return False
    payloads = [(content, [] if copy_blocks else media_files, False)]
    if not content and copy_blocks:
        payloads = []
    if copy_blocks:
        payloads.extend((block, [], True) for block in copy_blocks)
        if media_files:
            payloads.append(("", media_files, False))
    combined_warnings = []
    result = None
    err = None
    delivered_text = False
    delivered_copy_count = 0
    last_is_copy_block = False
    for payload_content, payload_media, is_copy_block in payloads:
        last_is_copy_block = is_copy_block
        if is_copy_block:
            result, err = _standalone_send(t, payload_content, payload_media, copy_block=True)
        else:
            result, err = _standalone_send(t, payload_content, payload_media)
        if err is None and result and result.get("error"):
            err = f"delivery error: {result['error']} (target {t.where})"
            from gateway.platforms._shared import NONE, delivery_state
            state = delivery_state(result)
            t.standalone_in_flight = t.standalone_in_flight or state != NONE
            logger.error("Job '%s': %s", job["id"], err)
        if err is not None:
            break
        if is_copy_block:
            delivered_copy_count += 1
        elif payload_content:
            delivered_text = True
        if isinstance(result, dict) and result.get("message_id") is not None:
            job.setdefault("_last_delivery_message_ids", []).append(str(result["message_id"]))
        combined_warnings.extend((result.get("warnings") if isinstance(result, dict) else None) or [])
    if err is None and result is None:
        err = f"standalone send skipped (empty text and no media) for {t.where}"
    if err is not None:
        target_errors.append(err)
        delivery_errors.extend(target_errors)
        # A timeout or an exception after request dispatch is ambiguous. The send implementation
        # marks the target in flight, so treat it as reached and never replay it. Preserve any
        # chunk receipts before returning so replies to landed chunks retain cron framing.
        record_cron_delivery(t.platform_name, t.chat_id, content.strip(), result)
        if t.standalone_in_flight:
            logger.warning("Job '%s': not queueing ambiguous standalone failure for %s", job["id"], t.where)
            return True
        # A definite pre-send failure may be safely handed back to the live reconnect ledger.
        remaining_copy_blocks = (copy_blocks or [])[delivered_copy_count + (1 if err is not None and last_is_copy_block else 0):]
        if (content and not delivered_text) or remaining_copy_blocks or (media_files and last_is_copy_block):
            _queue_for_live_reconnect(
                t, "" if copy_blocks or delivered_text else content, media_files, delivery_errors,
                copy_blocks=remaining_copy_blocks)
        return False
    _mark_formatting_degraded(t)
    # Standalone senders report per-file attachment failures in ``warnings`` while returning
    # success; surface them so a vanished attachment doesn't mark the run ok.
    for _w in combined_warnings:
        msg = f"delivery warning: {_w} (target {t.where})"
        logger.error("Job '%s': %s", job["id"], msg)
        delivery_errors.append(msg)
    logger.info("Job '%s': delivered to %s:%s", job["id"], t.platform_name, t.chat_id)
    record_cron_delivery(t.platform_name, t.chat_id, content.strip(), result)  # replies to ANY chunk framed
    # Thread seeding only happens on the live lane, so no thread_seeded gate applies here.
    _maybe_mirror_cron_delivery(
        job, t.platform_name, t.chat_id, t.mirror_text, thread_id=t.thread_id,
        user_id=t.origin_user_id,
        enabled=t.mirror_this_target)
    return True


def _prepare_target_delivery(
    job: dict, target: dict, *, adapters, loop, config, notify_delivery: bool, mirror_enabled: bool,
    mirror_text: str, delivery_errors: list,
) -> Optional[_TargetDelivery]:
    """Per-target prologue of ``_deliver_result``: origin/mirror/in_channel gates, transport
    resolution, continuable-thread open. None (error noted in ``delivery_errors``) if unservable."""
    from gateway.config import Platform
    platform_name = target["platform"]
    chat_id = target["chat_id"]
    thread_id = target.get("thread_id")

    origin = _resolve_origin(job) or {}
    origin_thread = origin.get("thread_id")
    if origin_thread and not thread_id:
        logger.warning(
            "Job '%s': origin has thread_id=%s but delivery target lost it (deliver=%s, target=%s)",
            job["id"], origin_thread, job.get("deliver", "local"), target)
    elif thread_id:
        logger.debug(
            "Job '%s': delivering to %s:%s thread_id=%s",
            job["id"], platform_name, chat_id, thread_id)

    # Mirror: origin, origin-less home fallback, user-written home, or explicit-target opt-in.
    origin_target = _target_matches_origin(origin, platform_name, chat_id, thread_id)
    mirror_this_target = mirror_enabled and _target_mirror_eligible(
        job, target, global_mirror=mirror_enabled, origin_match=origin_target)
    # Resolved for ANY origin match (not just mirror-enabled): the in_channel seed needs it too.
    origin_user_id = origin.get("user_id") if origin_target else None

    # DM shape for BOTH the flatten gate and seed chat_type (Slack DM ids start with "D").
    origin_chat_type = str(origin.get("chat_type") or "").lower()
    is_dm_target = origin_chat_type == "dm" or (
        not origin_chat_type and str(chat_id).startswith("D"))

    # in_channel gate shared by thread-flatten and flat seed — they MUST match or brief and
    # session land in different places. Origin qualifies unconditionally; others only when the
    # seed can create a resolvable session (_inchannel_seed_allowed).
    inchannel_continuable = origin_target or (
        mirror_this_target and _inchannel_seed_allowed(is_dm=is_dm_target, user_id=origin_user_id))

    # Plugin platform names create dynamic members via Platform._missing_().
    try:
        platform = Platform(platform_name.lower())
    except (ValueError, KeyError):
        _note_target_error(job, f"unknown platform '{platform_name}'", delivery_errors)
        return None

    resolved, resolve_err = _resolve_target_transport(
        job, platform, platform_name, target, adapters, config)
    if resolved is None:
        _note_target_error(job, resolve_err, delivery_errors)
        return None
    transport, pconfig, runtime_adapter, target_adapters = resolved

    # Live send needs a RUNNING loop, not just an adapter. Computed ONCE so the in_channel
    # thread_id clear below stays in lockstep with the seed (standalone cannot seed flat).
    live_adapter_ready = (
        runtime_adapter is not None
        and loop is not None
        and getattr(loop, "is_running", lambda: False)()
    )

    # Continuable surface (D1/D2/D6) from platform config ``extra``; default "thread".
    # ``in_channel`` delivers FLAT so a plain channel reply continues via the shared session
    # ``(platform, chat_id, None)``. Unsupported adapters fail SAFE to thread.
    in_channel_surface = _resolve_cron_surface_mode(pconfig, platform_name) == "in_channel"
    if (
        in_channel_surface
        and runtime_adapter is not None
        and not _inchannel_surface_supported(runtime_adapter, platform_name)
    ):
        logger.debug(
            "Job '%s': cron_continuable_surface=in_channel not supported on %s, using thread",
            job.get("id", "?"), platform_name)
        in_channel_surface = False
    if in_channel_surface and inchannel_continuable and live_adapter_ready:
        # Force flat (D2): an inherited thread_id would never match the flat seed (None). Gated
        # on `inchannel_continuable` (SAME gate as the seed) AND `live_adapter_ready` (fallback
        # never seeds). Stay AFTER mirror_this_target/origin_user_id (need ORIGINAL thread_id).
        thread_id = None

    # Thread-preferred continuable cron: open a DEDICATED thread; its session is seeded after a
    # successful send. DM-only platforms return None → mirror the origin DM. in_channel SKIPS
    # this: it posts flat and _seed_cron_channel_session CREATES the session.
    opened_thread_id: Optional[str] = None
    if (
        mirror_this_target
        and not in_channel_surface
        and runtime_adapter is not None
        and loop is not None
        # Never override a target thread/topic unless the platform opted in AND it is the job's own
        # origin topic (#76548): an origin without a thread matches any thread as a wildcard, so a
        # topic the user named explicitly must not count as the origin's.
        and (not thread_id or (
            origin_target and _origin_thread_is(job, thread_id) and _fresh_thread_overrides_origin_topic(pconfig)))
    ):
        opened_thread_id = _open_continuable_cron_thread(
            job, runtime_adapter, chat_id, loop) or None
        if opened_thread_id:
            thread_id = opened_thread_id
    return _TargetDelivery(
        job=job, platform=platform, platform_name=platform_name, chat_id=chat_id,
        thread_id=thread_id, transport=transport, pconfig=pconfig, runtime_adapter=runtime_adapter,
        target_adapters=target_adapters, config=config, loop=loop, notify_delivery=notify_delivery,
        origin=origin, origin_target=origin_target, origin_user_id=origin_user_id,
        is_dm_target=is_dm_target, mirror_text=mirror_text, mirror_this_target=mirror_this_target,
        in_channel_surface=in_channel_surface, inchannel_continuable=inchannel_continuable,
        opened_thread_id=opened_thread_id, live_adapter_ready=live_adapter_ready)


def _uses_external_delivery_queue(job: dict, adapters, targets: list, external_execution: str) -> bool:
    """Keep pre-commit admission and the actual send lane on the same routing decision."""
    return bool(
        external_execution and adapters is None
        and external_execution == str(job.get("execution_id") or "")
        and any(target["platform"] not in (BOT_CHAT_PLATFORM, ROOM_PLATFORM) for target in targets)
    )


def _unresolved_delivery_outcome(job: dict, for_failure: bool, skipped: list) -> Optional[str]:
    """``_deliver_result`` outcome when no target resolved: None (not a failure) for ``local`` and
    origin-less ``origin`` (CLI jobs never capture an origin — a spurious error every run), else
    an error string carrying ``skipped`` (saved homes whose platform plugin is not loaded)."""
    deliver_value = _normalize_deliver_value(_delivery_lane_value(job, for_failure=for_failure))
    if deliver_value == "local":
        return None
    if deliver_value == "origin" and not skipped:
        logger.info(
            # deliver=origin with no resolvable origin and no configured home channels: treat as local
            # rather than reporting an error. CLI-created jobs never capture a {platform, chat_id} origin,
            # so failing here would make every CLI `deliver=origin` (or auto-detect) job emit a spurious "no
            # delivery target resolved" error on every run (#43014). The output is still persisted in
            # last_output for `cron list`/resume.
            "Job '%s': deliver=origin but no origin or home channels — "
            "skipping delivery (output saved in last_output)",
            job.get("name", job.get("id", "?")))
        return None
    msg = "; ".join([f"no delivery target resolved for deliver={deliver_value}", *skipped])
    logger.warning("Job '%s': %s", job["id"], msg)
    return msg


def _should_wrap_cron_response(job: dict, user_cfg: Any) -> bool:
    """Whether to wrap delivered output in the cron header/footer. A bool per-job
    ``wrap_response`` overrides the global ``cron.wrap_response`` (read from the active
    profile); an unreadable or malformed config falls back to the default (wrap)."""
    if isinstance(job.get("wrap_response"), bool):
        return job["wrap_response"]
    cron_cfg = user_cfg.get("cron") if isinstance(user_cfg, dict) else None
    if not isinstance(cron_cfg, dict):
        return True
    # Truthiness, as the inline check this replaces used; YAML yields real bools here.
    return bool(cron_cfg.get("wrap_response", True))




def _deliver_result(
    job: dict, content: str, adapters=None, loop=None, *, for_failure: bool = False
) -> Optional[str]:
    """Deliver job output to the configured target(s). With ``adapters``/``loop`` (gateway
    running) the live adapter is tried first (E2EE rooms can't use the standalone HTTP path), then
    standalone fallback. ``for_failure=True`` routes failure-category notices through the job's
    ``failure_deliver`` override when present (NS-788). Returns None on success, else an error."""
    job.pop("_bot_chat_delivery_receipts", None)
    job.pop("_notification_all_targets_suppressed", None)
    job.pop("_formatting_degraded_targets", None)
    if (not for_failure and isinstance(job.get("review"), dict)
            and str(job.get("deliver", "local")).strip().lower() == "local"):
        from cron.scheduler_review import _deliver_reviewed_result
        return _deliver_reviewed_result(job, content, adapters, loop)
    skipped: list = []
    targets = _resolve_delivery_targets(job, for_failure=for_failure, skipped=skipped)
    if not targets:
        from cron.scheduler_delivery_origin import unresolved_delivery_outcome
        outcome = (unresolved_delivery_outcome(job, for_failure)
                   if not skipped else _unresolved_delivery_outcome(job, for_failure, skipped))
        job["_delivery_reached_none"] = outcome is not None  # picked up by _record_delivery_verification
        _record_delivery_verification(job, [])
        return outcome

    # Restart-safe workers have no live gateway adapters: hand the send back through a durable
    # queue so the current or replacement gateway performs it with relay/E2EE parity. The execution
    # id is the idempotency key (the queue never retries an uncertain claimed send). Match on THIS
    # job's own attempt: a worker's script may dispatch another job in-process (`hermes cron run`),
    # and that nested delivery must not be keyed under the outer execution id.
    external_execution = os.environ.get("_HERMES_CRON_EXTERNAL_WORKER", "")
    if _uses_external_delivery_queue(job, adapters, targets, external_execution):
        from cron.delivery_queue import enqueue_and_wait

        _record_delivery_verification(job, [])
        error = enqueue_and_wait(external_execution, job, content, for_failure=for_failure)
        from cron.delivery_queue import get_status
        delivery_status = get_status(external_execution)
        if delivery_status and delivery_status["status"] == "suppressed":
            job["_notification_all_targets_suppressed"] = True
        from cron.jobs import get_job
        refreshed = get_job(job["id"]) or {}
        job["last_delivery_queued"] = refreshed.get("last_delivery_queued")
        return error

    from gateway.config import load_gateway_config

    # user_cfg is loaded either way: the wrap decision and the delivery settings below reuse it.
    user_cfg = None
    with contextlib.suppress(Exception):
        user_cfg = _sched.load_config()
    wrap_response = _should_wrap_cron_response(job, user_cfg)
    # Mark live sends FINAL so the platform pushes them (Telegram "important" mode mutes otherwise).
    notify_delivery = _cron_delivery_notify_enabled(user_cfg)
    # Targets acked with NO evidence (bare SendResult(success=True) — Slack/Matrix/Mattermost);
    # persisted as ``last_delivery_unverified`` so `hermes cron list` shows it.
    unverified_targets: list = []
    if wrap_response and not job.get("_review_mirror_session"):
        task_name = job.get("name", job["id"])
        delivery_content = (
            f"Cronjob Response: {task_name}\n"
            f"(job_id: {job.get('id', '')})\n"
            f"-------------\n\n"
            f"{content}\n\n"
            "To stop or manage this job, send me a new message "
            f"(e.g. \"stop reminder {task_name}\")."
        )
    else:
        delivery_content = content

    from gateway.platforms.base import BasePlatformAdapter
    # Bridge media-policy config into the env vars the path validator reads. The gateway does this
    # at boot; standalone runs (`hermes cron run`) did not, silently dropping files. Idempotent.
    from gateway.media_policy import apply_media_policy_env
    apply_media_policy_env(user_cfg)
    from gateway.copy_blocks import extract_copy_blocks, map_outside_copy_blocks, platform_sends_copy_blocks
    # Targets that cannot send a block as byte-exact plain text get it inline in the reply.
    inline_delivery_content = map_outside_copy_blocks(
        delivery_content or "", lambda part: BasePlatformAdapter.extract_media(part)[1])
    delivery_content, copy_blocks = extract_copy_blocks(delivery_content)
    media_files, cleaned_delivery_content = BasePlatformAdapter.extract_media(delivery_content)
    # Redact at this single chokepoint, BEFORE the live-adapter / standalone send lanes below.
    # Shell-job stdout/stderr is already redacted where it is captured, but an LLM cron job's
    # response text reaches delivery unscanned — so a job that surfaced a credential (echoed a
    # failing curl with an API key, summarised a config file) sent it verbatim to the chat.
    cleaned_delivery_content = _redact_cron_payload(cleaned_delivery_content, "delivery content")
    # Copy blocks leave on every lane below too, so they pass the same redaction boundary.
    copy_blocks = [_redact_cron_payload(block, "copy block") for block in copy_blocks]
    if copy_blocks:
        inline_delivery_content = _redact_cron_payload(inline_delivery_content, "delivery content")
    requested_media = len(media_files)
    media_files = BasePlatformAdapter.filter_media_delivery_paths(media_files)
    # Policy-dropped attachments will never be sent on ANY lane — record them in run status.
    _policy_dropped = requested_media - len(media_files)
    policy_drop_errors = [
        f"{_policy_dropped} media attachment(s) dropped by media path "
        "policy (missing file, denied prefix, or strict-mode miss); "
        "see gateway.strict / media_delivery_allow_dirs in config.yaml"
    ] if _policy_dropped > 0 else []

    # Resolve the mirror gate ONCE (default off): successful deliveries are appended to the target
    # chat's session transcript. Mirror the CLEAN, unwrapped output (not the header/footer).
    try:
        mirror_enabled = _cron_mirror_delivery_enabled(job, user_cfg)
    except Exception:
        mirror_enabled = False
    # Independent of the mirror knob: continuable surfaces (in_channel) must seed even when
    # attach_to_session=false and cron.mirror_delivery=false, else the seed gets "" and fails.
    _, mirror_text = BasePlatformAdapter.extract_media(content)
    # Derived from the raw `content`, so it does NOT inherit the redaction above. Without this,
    # enabling the mirror writes an unredacted credential into the session transcript even though
    # the chat message itself was clean — and a transcript outlives the message.
    mirror_text = _redact_cron_payload((mirror_text or "").strip(), "mirror payload")

    try:
        config = load_gateway_config()
    except Exception as e:
        msg = f"failed to load gateway config: {e}"
        logger.error("Job '%s': %s", job["id"], msg)
        return msg

    for error in skipped:
        logger.warning("Job '%s': %s", job["id"], error)
    delivery_errors = list(skipped)
    reached = 0  # targets that received the text (bot chat / room / local count when error-free)
    suppressed_targets = 0  # local: `job` is snapshotted into durable deferred records mid-loop
    for target in targets:
        # A failure notice for a platform that hides warning notifications is a suppressed
        # disposition, not a send; requested (non-failure) results are never gated.
        from gateway.warning_notifications import warning_notifications_enabled
        if (for_failure and target["platform"] != BOT_CHAT_PLATFORM
                and not warning_notifications_enabled(target["platform"], user_cfg)):
            suppressed_targets += 1
            continue
        # Bot Chat owns admission; never concurrently resume a live owner's transcript.
        if target["platform"] == BOT_CHAT_PLATFORM:
            errors_before = len(delivery_errors)
            suppressed_targets = _deliver_bot_chat_result(
                job, target, delivery_content, copy_blocks, suppressed_targets, for_failure=for_failure,
                delivery_errors=delivery_errors, unverified_targets=unverified_targets)
            receipt = job.get("_bot_chat_delivery_receipts", {}).get(
                f"bot-chat:{target['chat_id'] or '(own)'}")
            # No new error = delivered. A queued, claimed or ambiguous send may still arrive (a queued or
            # claimed one adds no error); anything else reached nobody.
            reached += len(delivery_errors) == errors_before or bool(
                receipt and receipt["status"] in ("queued", "claimed", "ambiguous"))
            continue
        if target["platform"] == ROOM_PLATFORM:
            room_error = deliver_to_room(job, content, target["chat_id"], for_failure=for_failure)
            delivery_errors.extend([room_error] if room_error else [])
            reached += not room_error
            continue
        if target["platform"] == "local":
            from gateway.session_cron import deliver_to_local_chat
            from hermes_constants import get_hermes_home
            local_error = deliver_to_local_chat(get_hermes_home(), target["chat_id"],
                                                cleaned_delivery_content, diagnostic=for_failure)
            if local_error:
                delivery_errors.append(local_error)
            reached += not local_error
            continue

        t = _prepare_target_delivery(
            job, target, adapters=adapters, loop=loop, config=config,
            notify_delivery=notify_delivery,
            mirror_enabled=mirror_enabled, mirror_text=mirror_text, delivery_errors=delivery_errors)
        if t is None:
            continue
        t.force_document = "[[as_document]]" in content  # the job output, never the wrapped job name
        target_errors: list = []
        target_content, target_blocks = cleaned_delivery_content, copy_blocks
        if copy_blocks and not platform_sends_copy_blocks(t.platform_name):
            target_content, target_blocks = inline_delivery_content, []
        delivered = t.live_adapter_ready and _deliver_via_live_adapter(
            t, target_content, media_files,
            target_errors=target_errors, delivery_errors=delivery_errors,
            unverified_targets=unverified_targets, copy_blocks=target_blocks,
        )
        if not delivered:
            remaining_content = "" if t.live_delivered_text else target_content
            remaining_blocks = target_blocks[t.live_delivered_copy_count:]
            delivered = bool(_deliver_standalone(
                t, remaining_content, media_files, target_errors, delivery_errors,
                copy_blocks=remaining_blocks))
        reached += bool(delivered)

    # Filter-time drops apply to every target; report them once. A run whose every target was
    # suppressed sent nothing, so there is no drop to report.
    if suppressed_targets == len(targets):
        job["_notification_all_targets_suppressed"] = True
    else:
        delivery_errors.extend(policy_drop_errors)
    job["_delivery_reached_none"] = bool(delivery_errors) and not reached
    _record_delivery_verification(job, unverified_targets)
    return "; ".join(delivery_errors) if delivery_errors else None


# Late-bound origin namespace (see module docstring). Imported LAST so this module is fully
# populated before ``scheduler`` re-exports from it.
from cron import scheduler as _sched
from cron.scheduler_delivery_room import (
    ROOM_PLATFORM, deliver_to_room, parse_room_deliver_token, resolve_room_target)
from cron import scheduler_delivery_origin as _origin
from cron import scheduler_preflight as _preflight
from cron import scheduler_script as _script


# Late-bound standalone lane: the facade remains the seam used by the cron scheduler, while
# the delivery implementation owns timeout ambiguity and reconnect admission.
from cron.scheduler_delivery_standalone import _standalone_send as _standalone_send_imported
from cron import scheduler_delivery_reconnect as _reconnect


def _queue_for_live_reconnect(*args, **kwargs):
    """Late-bound reconnect hand-off so tests and adapters can replace the reconnect policy."""
    return _reconnect.queue_for_live_reconnect(*args, **kwargs)

from cron.scheduler_delivery_sessions import (
    _resolve_cron_surface_mode, _cron_mirror_delivery_enabled, _target_matches_origin,
    _target_mirror_eligible, _inchannel_seed_allowed, _redact_cron_payload, _cron_display_name,
    _cron_mirror_message, _maybe_mirror_cron_delivery, _open_continuable_cron_thread,
    _seed_cron_session, _seed_cron_thread_session, _seed_cron_channel_session,
)
