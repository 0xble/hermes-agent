"""Hindsight memory plugin — MemoryProvider with knowledge graph, entity resolution
and multi-strategy retrieval; cloud (API key), local_external, or local_embedded.

Config: $HERMES_HOME/hindsight/config.json (profile-scoped), else ~/.hindsight/
config.json (legacy, shared), else env: HINDSIGHT_API_KEY / BANK_ID / BUDGET /
API_URL / MODE / TIMEOUT / IDLE_TIMEOUT / RETAIN_TAGS / RETAIN_OBSERVATION_SCOPES /
RETAIN_SOURCE / RETAIN_USER_PREFIX / RETAIN_ASSISTANT_PREFIX, and
HINDSIGHT_EMBED_PORT_HEALTH_GRACE_TIMEOUT (config.json port_health_grace_timeout).
"""

from __future__ import annotations

import asyncio
import atexit
import collections
import concurrent.futures
import contextlib
from contextvars import ContextVar
import inspect
import itertools
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from agent.memory_provider import MemoryProvider, PrefetchGeneration, RecallStatus, ctx_bound, spawn_context_thread
from agent.secret_scope import UnscopedSecretError, get_secret
from hermes_cli.config import cfg_get
from hermes_constants import get_hermes_home
from hermes_time import now as _hermes_now
from tools.registry import tool_error
from utils import read_json_or_empty

from .embedded import (
    _RETRIABLE_CONNECTION_MARKERS, _build_embedded_profile_env,
    _check_local_runtime, _embedded_llm_api_key, _embedded_profile_env_path,
    _export_port_health_grace_timeout, _load_simple_env, _local_runtime_hint, _materialize_embedded_profile_env,
    _may_rewrite_profile_env,
)
from .settings import (
    _DEFAULT_API_URL, _DEFAULT_IDLE_TIMEOUT, _DEFAULT_LOCAL_URL, _DEFAULT_RETAIN_SOURCE,
    _DEFAULT_RETAIN_STRATEGY,
    _DEFAULT_TIMEOUT, _HINDSIGHT_GLYPH, _MIN_CLIENT_VERSION, _MIN_VERSION_FOR_UPDATE_MODE_APPEND,
    _PROVIDER_DEFAULT_MODELS, _VALID_BUDGETS, _daemon_llm_provider,
    _normalize_observation_scopes, _normalize_retain_tags, _parse_int_setting,
    _resolve_bank_id_template,
)
from .retention import PendingRetainOperation, filter_retain_messages

logger = logging.getLogger(__name__)

# Socket/session teardown is not a memory request and must not inherit its 120s timeout.
_CLIENT_CLOSE_TIMEOUT_S = 1.0

# The route (private no-store or public) a queued background recall was requested under.
# A recall must never take the other route because privacy changed while it waited.
_QUEUED_PRIVATE_ROUTE: ContextVar[bool | None] = ContextVar("hindsight_queued_private_route", default=None)
# A ``_do_recall`` count meaning automatic private recall was refused, not empty.
_RECALL_REFUSED = -1


@contextlib.contextmanager
def _public_route():
    token = _QUEUED_PRIVATE_ROUTE.set(False)
    try:
        yield
    finally:
        _QUEUED_PRIVATE_ROUTE.reset(token)

_LOCAL_MODES = {"local", "local_embedded"}
# Retain retry bounds: a failed job is retried with exponential backoff up to this many
# attempts; the backlog holds at most this many jobs (oldest dropped with a warning).
_RETAIN_MAX_ATTEMPTS = 5
_RETAIN_BACKLOG_MAX = 50
_RETAIN_RETRY_BASE_S = 5.0
_RETAIN_RETRY_MAX_S = 300.0
_RETAIN_OP_TRACKING_MAX = 256
_RETAIN_OP_TRACKING_TTL_S = 3600.0
_RETAIN_CONTEXT_DEFAULT = "conversation between Hermes Agent and the User"


def _ensure_client_dependency() -> None:
    """Validate the client declared by this plugin before creating any client."""
    from importlib.metadata import PackageNotFoundError, version
    from packaging.specifiers import SpecifierSet
    from packaging.version import Version
    try:
        installed = version("hindsight-client")
    except PackageNotFoundError as exc:
        raise ImportError("Hindsight client is missing. Run `hermes pm install` to prepare plugin dependencies.") from exc
    if Version(installed) not in SpecifierSet(f">={_MIN_CLIENT_VERSION},<1"):
        raise ImportError(f"Hindsight client {installed} needs >= {_MIN_CLIENT_VERSION},<1. "
                          "Run `hermes pm install` to refresh plugin dependencies.")
    try:
        from hindsight_client import Hindsight as _Hindsight
    except ImportError as exc:
        raise ImportError("Hindsight client cannot be imported. Run `hermes pm repair`, "
                          "then restart Hermes to use the repaired environment.") from exc


def _scoped_setting(name: str, default: str = "") -> str:
    """Profile-scoped read of a retain SHAPING value, with the provider's own default on a miss.

    Under ``gateway.multiplex_profiles`` ``os.environ`` holds the DEFAULT profile's ``.env``, so a miss
    is a miss — never ``os.environ`` (same rule as the daemon's key and base URL in ``embedded.py``).
    Single-profile deployments are unchanged: with no scope installed ``get_secret`` still reads the
    process env, where the value IS this profile's own.

    Deliberately narrower than a bare ``get_secret``: this helper is only for presentation shaping
    (retain source label, speaker prefixes, tags). The isolation-critical values — ``mode``,
    ``apiKey`` and the ``bankId`` data partition — read through bare ``get_secret`` above and so
    still fail loud on a scopeless multiplexed read, matching the other scoped credential readers.
    In ``_load_config`` that read happens FIRST, so a missing scope raises on ``HINDSIGHT_MODE``
    before this helper is ever reached; swallowing here therefore cannot mask an isolation failure.
    What it does avoid is losing the whole memory provider (``initialize`` failing, and the manager
    logging + dropping it) because a speaker prefix could not be resolved.
    """
    try:
        value = get_secret(name, default)
    except UnscopedSecretError:
        return default
    return default if value is None else value


def _cloud_api_key(config: dict) -> str:
    return config.get("apiKey") or config.get("api_key") or get_secret("HINDSIGHT_API_KEY", "")




# update_mode='append' capability (Hindsight >= 0.5.0), cached per (API URL, key fingerprint)
# per process so every provider on the same API+key shares one /version round trip. A failed probe
# caches False, so the key must include the credential or one profile's 401 would silently downgrade
# a sibling profile that shares the URL with a valid key.
_append_capability_cache: dict[tuple[str, str | None], bool] = {}
_append_capability_lock = threading.Lock()


def _fetch_hindsight_api_version(api_url: str, api_key: str | None = None,
                                 timeout: float = 5.0) -> str | None:
    """GET ``<api_url>/version`` -> version string, or None on any failure (= legacy API)."""
    import urllib.request
    if not api_url:
        return None
    url = api_url.rstrip("/") + "/version"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"} if api_key else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        logger.debug("Hindsight /version probe failed for %s: %s", url, exc)
        return None
    version = (data.get("version") or data.get("api_version")) if isinstance(data, dict) else None
    return str(version) if version else None


def _check_api_supports_update_mode_append(api_url: str, api_key: str | None = None) -> bool:
    """Cached ``update_mode='append'`` check for *api_url*. False on any probe failure
    (safe default: per-process document_id, no update_mode = resume-overwrite fix intact).

    Probes once per URL per process. See #6654.
    """
    if not api_url:
        return False
    from agent.credential_persistence import fingerprint_secret_value

    cache_key = (api_url, fingerprint_secret_value(api_key))
    with _append_capability_lock:
        if cache_key in _append_capability_cache:
            return _append_capability_cache[cache_key]
    version = _fetch_hindsight_api_version(api_url, api_key)
    try:  # missing/invalid version -> unsupported
        from packaging.version import Version
        supported = bool(version) and Version(version) >= Version(_MIN_VERSION_FOR_UPDATE_MODE_APPEND)
    except Exception:
        supported = False
    with _append_capability_lock:
        # A concurrent probe may have filled the cache meanwhile; its answer wins.
        supported = _append_capability_cache.setdefault(cache_key, supported)
    if supported:
        logger.debug("Hindsight API %s version %s supports update_mode='append'", api_url, version)
    else:
        logger.warning("Hindsight API at %s reports version %r, older than %s. "
                       "Falling back to per-process document_id — retains across "
                       "processes/sessions create separate documents instead of "
                       "appending to a session-scoped one. Upgrade Hindsight to "
                       "%s+ to enable update_mode='append' deduplication.",
                       api_url, version, _MIN_VERSION_FOR_UPDATE_MODE_APPEND, _MIN_VERSION_FOR_UPDATE_MODE_APPEND)
    return supported


# One long-lived event loop per process for Hindsight async calls; ephemeral
# loops would leak aiohttp sessions.
_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None
_loop_lock = threading.Lock()

# Pushed to the per-provider retain queue to wake the writer for a clean exit.
_WRITER_SENTINEL = object()


def _get_loop() -> asyncio.AbstractEventLoop:
    """Return a long-lived event loop running on a background thread."""
    global _loop, _loop_thread
    with _loop_lock:
        if _loop is not None and _loop.is_running():
            return _loop
        loop = _loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _serve() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            loop.run_forever()

        _loop_thread = threading.Thread(target=_serve, daemon=True, name="hindsight-loop")
        _loop_thread.start()
        # Hold initialization ownership until the loop is actually running: a caller arriving in the
        # startup window would otherwise see is_running() False and replace this loop with another,
        # splitting one cached async client across two loops.
        if not ready.wait(timeout=10.0):
            logger.warning("Hindsight event loop did not start within 10s")
        return _loop


def _run_sync(coro, timeout: float = _DEFAULT_TIMEOUT, *, keep_pending: Callable[[Any], None] | None = None):
    """Schedule *coro* on the shared loop and block until done.

    A timeout stops the wait, not the coroutine. *keep_pending* receives the still-running
    future on timeout so a caller that must not repeat a write can observe its outcome.
    """
    from agent.async_utils import safe_schedule_threadsafe
    future = safe_schedule_threadsafe(coro, _get_loop())
    if future is None:
        raise RuntimeError("Hindsight loop unavailable")
    try:
        return future.result(timeout=timeout)
    except TimeoutError:
        # Keep it even if it finished just now: done() racing the timeout says nothing about success.
        if keep_pending is not None:
            keep_pending(future)
        raise


RETAIN_SCHEMA = {
    "name": "hindsight_retain",
    "description": (
        "Store information to long-term memory. Hindsight automatically "
        "extracts structured facts, resolves entities, and indexes for retrieval."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "The information to store."},
            "context": {"type": "string", "description": "Short label (e.g. 'user preference', 'project decision')."},
            "tags": {"type": "array", "items": {"type": "string"},
                     "description": "Optional per-call tags to merge with configured default retain tags."},
            "occurred_at": {"type": "string", "description": (
                "When the remembered event actually happened, as an ISO-8601 date "
                "or datetime (e.g. '2026-08-20' or '2026-08-20T14:30:00+02:00'). "
                "Pass this whenever the memory references a specific event time "
                "('yesterday', 'last Tuesday', 'on March 3rd') so Hindsight can "
                "anchor it on the timeline. Omit for timeless facts/preferences."
            )},
        },
        "required": ["content"],
    },
}

RECALL_SCHEMA = {
    "name": "hindsight_recall",
    "description": (
        "Search long-term memory. Returns memories ranked by relevance using "
        "semantic search, keyword matching, entity graph traversal, and reranking."
    ),
    "parameters": {"type": "object", "required": ["query"],
                   "properties": {"query": {"type": "string", "description": "What to search for."}}},
}

REFLECT_SCHEMA = {
    "name": "hindsight_reflect",
    "description": (
        "Synthesize a reasoned answer from long-term memories. Unlike recall, "
        "this reasons across all stored memories to produce a coherent response."
    ),
    "parameters": {"type": "object", "required": ["query"],
                   "properties": {"query": {"type": "string", "description": "The question to reflect on."}}},
}


def _load_config() -> dict:
    """$HERMES_HOME/hindsight/config.json (profile-scoped), else ~/.hindsight/config.json
    (legacy, shared), else environment variables."""
    for path in (get_hermes_home() / "hindsight" / "config.json", Path.home() / ".hindsight" / "config.json"):
        # A corrupt (or empty) file falls through to the next source, as before the dedup.
        if path.exists() and (data := read_json_or_empty(path)):
            return data
    # Mode, bank (the data partition), endpoint and retain shaping are per-profile .env values like
    # the key beside them: read through the secret scope so a multiplexed secondary never inherits
    # the default profile's bank/mode. Tuning knobs (timeouts, budget) stay process-global.
    return {
        "mode": get_secret("HINDSIGHT_MODE", "") or "cloud",
        "apiKey": get_secret("HINDSIGHT_API_KEY", ""),
        "timeout": _parse_int_setting(os.environ.get("HINDSIGHT_TIMEOUT"), _DEFAULT_TIMEOUT),
        "idle_timeout": _parse_int_setting(os.environ.get("HINDSIGHT_IDLE_TIMEOUT"), _DEFAULT_IDLE_TIMEOUT),
        "retain_tags": get_secret("HINDSIGHT_RETAIN_TAGS", "") or "",
        "observation_scopes": get_secret("HINDSIGHT_RETAIN_OBSERVATION_SCOPES", "") or "",
        "retain_source": _scoped_setting("HINDSIGHT_RETAIN_SOURCE", _DEFAULT_RETAIN_SOURCE),
        "retain_strategy": _scoped_setting("HINDSIGHT_RETAIN_STRATEGY", _DEFAULT_RETAIN_STRATEGY),
        "retain_user_prefix": _scoped_setting("HINDSIGHT_RETAIN_USER_PREFIX", "User"),
        "retain_assistant_prefix": _scoped_setting("HINDSIGHT_RETAIN_ASSISTANT_PREFIX", "Assistant"),
        "banks": {"hermes": {"bankId": get_secret("HINDSIGHT_BANK_ID", "") or "hermes",
                             "budget": os.environ.get("HINDSIGHT_BUDGET", "mid"), "enabled": True}},
    }


def _event_timestamp() -> str:
    """Configured Hermes event time with an explicit UTC offset."""
    event_time = _hermes_now()
    # hermes_time.now() is aware; guard a replacement clock emitting offset-less dates.
    if event_time.tzinfo is None or event_time.utcoffset() is None:
        event_time = event_time.astimezone()
    return event_time.isoformat(timespec="seconds")


def _lineage_parent(session_id: str, parent_session_id: object) -> str:
    """The parent to tag, or "" when there is none or it names the session itself."""
    parent = str(parent_session_id or "").strip()
    return "" if parent == session_id else parent


def _mint_document_id(session_id: str) -> str:
    """Per-process document id: reusing session_id alone overwrote the document on
    /resume (the reloaded session's first retain replaced the stored content)."""
    return f"{session_id}-{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"


# First-person words that leave a recall query without a subject entity (see _owner_subject_query).
# "us" is case-sensitive so the country abbreviation "US" does not count as a pronoun.
_FIRST_PERSON = re.compile(r"\b(?:(?i:i|me|my|mine|we|our|ours)|us|Us)\b")

# initialize() kwargs copied verbatim (str, stripped) onto ``self._<name>``.
_SESSION_KWARGS = (
    "platform", "user_id", "user_name", "chat_id", "chat_name", "chat_type",
    "thread_id", "agent_identity", "agent_workspace",
)
# Retain metadata keys, each stamped from the attribute of the same name when set.
_METADATA_ATTRS = (
    "session_id", "platform", "user_id", "user_name", "chat_id", "chat_name",
    "chat_type", "thread_id", "agent_identity",
)
_SYSTEM_PROMPT_TAILS = {
    "context": "Relevant memories are automatically injected into context.",
    "tools": ("Use hindsight_recall to search, hindsight_reflect for synthesis, "
              "hindsight_retain to store facts."),
    "hybrid": ("Relevant memories are automatically injected into context. "
               "Use hindsight_recall to search, hindsight_reflect for synthesis, "
               "hindsight_retain to store facts."),
}


class HindsightMemoryProvider(MemoryProvider):
    """Hindsight long-term memory with knowledge graph and multi-strategy retrieval."""

    # Each server-side op status poll is a round trip — coarser than the 0.05s queue poll.
    _RETAIN_OP_POLL_INTERVAL_S = 0.5
    _RETAIN_LATE_POLL_INTERVAL_S = 5.0

    def backup_paths(self) -> list[str]:
        """Legacy shared config + embedded-mode profile env files live under ~/.hindsight."""
        with contextlib.suppress(Exception):
            return [str(Path.home() / ".hindsight")]
        return []

    def __init__(self):
        self._config = self._api_key = self._client = None
        self._api_url, self._llm_base_url, self._mode = _DEFAULT_API_URL, "", "cloud"
        self._timeout, self._idle_timeout = _DEFAULT_TIMEOUT, _DEFAULT_IDLE_TIMEOUT
        self._bank_id, self._budget, self._bank_id_template = "hermes", "mid", ""
        self._bank_mission, self._bank_retain_mission = "", None
        self._memory_mode = "hybrid"  # "context", "tools", or "hybrid"
        # get_tool_schemas() reads this, and MemoryManager.add_provider() calls that BEFORE
        # initialize() runs — so the cron value set there arrives too late for the first read.
        # Defaulting to False here keeps a pre-initialize call on the non-cron path (retain tool
        # offered), which is what every provider gets until initialize() says otherwise.
        self._cron_skipped = False
        self._prefetch_method = "recall"  # "recall" or "reflect"
        for name in _SESSION_KWARGS:
            setattr(self, f"_{name}", "")
        self._session_id = self._parent_session_id = self._document_id = ""
        self._status_callback: Optional[Callable[[str], None]] = None

        # Retain: single-writer model — sync_turn() enqueues, one writer thread
        # drains sequentially (ad-hoc threads raced interpreter shutdown:
        # "cannot schedule new futures" / "Unclosed client session").
        self._retain_queue: queue.Queue = queue.Queue()
        # Failed retain jobs, oldest first, as [job, attempts]. Writer-thread only. A job leaves
        # the backlog on success or after _RETAIN_MAX_ATTEMPTS; new jobs queue behind it so
        # append-mode deltas still reach the document in order.
        self._retain_backlog: collections.deque = collections.deque()
        self._retain_backlog_next_at = 0.0
        self._writer_thread: threading.Thread | None = None
        self._census_lifetime_ns = time.monotonic_ns()  # Disambiguate recycled object IDs within this process.
        self._sync_thread = None  # legacy alias external callers may join; points at the writer
        self._shutting_down = threading.Event()
        self._atexit_registered = False
        self._retain_tags: list[str] = []
        self._tags: list[str] | None = None
        self._retain_source = _DEFAULT_RETAIN_SOURCE
        self._retain_strategy = _DEFAULT_RETAIN_STRATEGY
        self._retain_user_prefix, self._retain_assistant_prefix = "User", "Assistant"
        self._turn_counter = self._turn_index = 0
        self._session_turns: list[str] = []  # ALL turns for the session
        self._last_retained_turn_count = 0  # append-mode delta watermark
        # Server-side async retain ops still in flight: aretain_batch returns on
        # *acceptance*, not durability, so the prefetch gates on these via
        # get_operation_status (a drained local queue is not a read-after-write signal).
        self._pending_retain_ops: dict[str, PendingRetainOperation] = {}
        self._pending_retain_ops_lock = threading.Lock()
        self._retain_visibility_waiters = 0
        self._retain_status_next_at = 0.0
        self._apply_retain_policy({})

        # Recall: pending prefetch block + count, and the indicator state (recall_status()).
        self._prefetch_result, self._prefetch_count = "", 0
        self._prefetch_lock = threading.Lock()
        # Each queued request is its own generation; a discard obsoletes the worker in flight.
        self._prefetch_generation = PrefetchGeneration(self._prefetch_lock)
        # Per-bank mission application (once per bank per process). The event is set when the
        # attempt finishes (success or failure); other callers for that bank wait for it.
        self._mission_banks: dict[str, threading.Event] = {}
        self._mission_lock = threading.Lock()
        self._prefetch_thread = None
        self._prefetch_worker_lock = threading.Lock()
        self._prefetch_running = False
        self._prefetch_pending = None
        self._last_recall_returned, self._last_recall_count = False, 0
        self._last_recall_refused = False
        self._apply_recall_settings({})

    @property
    def name(self) -> str:
        return "hindsight"

    def is_available(self) -> bool:
        try:
            _ensure_client_dependency()
            cfg = _load_config()
            mode = cfg.get("mode", "cloud")
            if mode in _LOCAL_MODES:
                return _check_local_runtime()[0]
            return mode == "local_external" or bool(
                _cloud_api_key(cfg) or cfg.get("api_url") or get_secret("HINDSIGHT_API_URL", ""))
        except Exception:
            return False

    def unavailable_reason(self) -> str:
        """Explain missing client or embedded prerequisites without starting a client."""
        try:
            _ensure_client_dependency()
        except ImportError as exc:
            return str(exc)
        try:
            if _load_config().get("mode", "cloud") not in _LOCAL_MODES:
                return ""
        except Exception:
            return ""
        available, reason = _check_local_runtime()
        return "" if available else _local_runtime_hint(reason).strip()

    def save_config(self, values, hermes_home):
        """Merge *values* into $HERMES_HOME/hindsight/config.json."""
        from utils import atomic_json_write
        config_path = Path(hermes_home) / "hindsight" / "config.json"
        atomic_json_write(config_path, {**read_json_or_empty(config_path), **values}, mode=0o600)

    def post_setup(self, hermes_home: str, config: dict) -> None:
        """Custom setup wizard — installs only the deps needed for the selected mode."""
        from .setup import run_setup
        run_setup(self, hermes_home, config)

    def get_config_schema(self):
        return [
            {"key": "mode", "description": "Connection mode", "default": "cloud", "choices": ["cloud", "local_embedded", "local_external"]},
            # Cloud mode
            {"key": "api_url", "description": "Hindsight Cloud API URL", "default": _DEFAULT_API_URL, "when": {"mode": "cloud"}},
            {"key": "api_key", "description": "Hindsight Cloud API key", "secret": True, "env_var": "HINDSIGHT_API_KEY", "url": "https://ui.hindsight.vectorize.io", "when": {"mode": "cloud"}},
            # Local external mode
            {"key": "api_url", "description": "Hindsight API URL", "default": _DEFAULT_LOCAL_URL, "when": {"mode": "local_external"}},
            {"key": "api_key", "description": "API key (optional)", "secret": True, "env_var": "HINDSIGHT_API_KEY", "when": {"mode": "local_external"}},
            # Local embedded mode
            {"key": "llm_provider", "description": "LLM provider", "default": "openai", "choices": ["openai", "anthropic", "gemini", "groq", "openrouter", "minimax", "ollama", "lmstudio", "openai_compatible"], "when": {"mode": "local_embedded"}},
            {"key": "llm_base_url", "description": "Endpoint URL (e.g. http://192.168.1.10:8080/v1)", "default": "", "when": {"mode": "local_embedded", "llm_provider": "openai_compatible"}},
            {"key": "llm_api_key", "description": "LLM API key (optional for openai_compatible)", "secret": True, "env_var": "HINDSIGHT_LLM_API_KEY", "when": {"mode": "local_embedded"}},
            {"key": "llm_model", "description": "LLM model", "default": "gpt-4o-mini", "default_from": {"field": "llm_provider", "map": _PROVIDER_DEFAULT_MODELS}, "when": {"mode": "local_embedded"}},
            {"key": "bank_id", "description": "Memory bank name (static fallback when bank_id_template is unset)", "default": "hermes"},
            {"key": "bank_id_template", "description": "Optional template to derive bank_id dynamically. Placeholders: {profile}, {workspace}, {platform}, {user}, {session}. Example: hermes-{profile}", "default": ""},
            {"key": "bank_mission", "description": "Mission/purpose description for the memory bank"},
            {"key": "bank_retain_mission", "description": "Custom extraction prompt for memory retention"},
            {"key": "recall_budget", "description": "Recall thoroughness", "default": "mid", "choices": ["low", "mid", "high"]},
            {"key": "memory_mode", "description": "Memory integration mode", "default": "hybrid", "choices": ["hybrid", "context", "tools"]},
            {"key": "recall_prefetch_method", "description": "Auto-recall method", "default": "recall", "choices": ["recall", "reflect"]},
            {"key": "retain_tags", "description": "Default tags applied to retained memories (comma-separated)", "default": ""},
            {"key": "observation_scopes", "description": "How observations are scoped during consolidation: 'combined' (default — one pass over all tags), 'per_tag' (one isolated observation per tag), 'all_combinations' (every tag subset — expensive), or a JSON list of tag-lists for explicit custom scopes. Empty uses Hindsight's 'combined' default.", "default": ""},
            {"key": "retain_source", "description": "Metadata source value attached to retained memories (identifies the client that stored them)", "default": _DEFAULT_RETAIN_SOURCE},
            {"key": "retain_strategy", "description": "Named retain strategy applied to every stored item, steering extraction for this content type. The bank must define the name under retain_strategies; an unknown name is silently ignored by the server and the item falls back to unmissioned extraction. Empty means let the bank decide.", "default": _DEFAULT_RETAIN_STRATEGY},
            {"key": "retain_user_prefix", "description": "Label used before user turns in retained transcripts", "default": "User"},
            {"key": "retain_assistant_prefix", "description": "Label used before assistant turns in retained transcripts", "default": "Assistant"},
            {"key": "recall_tags", "description": "Tags to filter when searching memories (comma-separated)", "default": ""},
            {"key": "recall_tags_match", "description": "Tag matching mode for recall", "default": "any", "choices": ["any", "all", "any_strict", "all_strict"]},
            {"key": "recall_types", "description": "Fact types to surface on recall — applies to both auto-recall and the hindsight_recall tool (comma-separated or list). Defaults to observation-only — observations are Hindsight's consolidated, deduplicated, evidence-grounded knowledge layer; raw world/experience facts are the supporting evidence observations already summarize. Set to e.g. 'observation,world,experience' to also include raw facts.", "default": "observation"},
            {"key": "auto_recall", "description": "Automatically recall memories before each turn", "default": True},
            {"key": "recall_sync", "description": "Recall synchronously against the current message before each turn (higher relevance, adds recall latency to the turn). Default off: recall runs in the background and is injected on the next turn.", "default": False},
            {"key": "recall_indicator", "description": "Show a '👁️ Hindsight — recalled N memories' status line when auto-recall injects memory (turn off for customer-facing agents)", "default": True},
            {"key": "retain_indicator", "description": "Show a '👁️ Hindsight — saving to memory…' status line when a turn is saved to memory (turn off for customer-facing agents)", "default": True},
            {"key": "auto_retain", "description": "Automatically retain conversation turns", "default": True},
            {"key": "retain_every_n_turns", "description": "Retain every N turns (1 = every turn)", "default": 1},
            {"key": "retain_async","description": "Process retain asynchronously on the Hindsight server", "default": True},
            {"key": "prefetch_waits_for_retain", "description": "Have the background next-turn prefetch wait for the just-completed retain to become recall-visible on the server (local queue drain + async operation completion) before recalling, so recall includes the just-completed turn (runs off the reply path, adds no response latency)", "default": True},
            {"key": "prefetch_retain_drain_timeout", "description": "Max seconds the background prefetch waits for the retain to become recall-visible (queue drain + server-side completion) before recalling anyway", "default": 10.0},
            {"key": "retain_context", "description": "Context label for retained memories", "default": "conversation between Hermes Agent and the User"},
            {"key": "recall_max_tokens", "description": "Maximum tokens for recall results", "default": 4096},
            {"key": "recall_max_input_chars", "description": "Maximum input query length for auto-recall", "default": 800},
            {"key": "recall_owner_subject", "description": "Bank owner's name. When set, a first-person auto-recall query (I/my/we/our...) is also recalled with the name appended, and the two result lists are merged, so personal facts surface for \"my car\". Empty disables it."},
            {"key": "recall_prompt_preamble", "description": "Custom preamble for recalled memories in context"},
            {"key": "timeout", "description": "API request timeout in seconds", "default": _DEFAULT_TIMEOUT},
            {"key": "idle_timeout", "description": "Embedded daemon idle timeout in seconds (0 disables auto-shutdown)", "default": _DEFAULT_IDLE_TIMEOUT, "when": {"mode": "local_embedded"}},
            {"key": "port_health_grace_timeout", "description": "Seconds to wait for a slow daemon /health before treating it as stale (raise on busy/low-resource hosts; blank uses the 30s default)", "default": "", "when": {"mode": "local_embedded"}},
        ]

    # -- client -------------------------------------------------------------

    def _int_setting(self, key: str, env_var: str, default: int, env_default=None) -> int:
        """Config value if set (explicit 0 preserved), else env var, else default."""
        value = self._config.get(key)
        return _parse_int_setting(os.environ.get(env_var, env_default) if value is None else value, default)

    def _new_embedded_client(self):
        available, reason = _check_local_runtime()
        if not available:
            raise RuntimeError("Hindsight local runtime is unavailable" + (f": {reason}" if reason else ""))
        _ensure_client_dependency()
        from hindsight import HindsightEmbedded
        HindsightEmbedded.__del__ = lambda self: None
        cfg = self._config
        llm_provider = _daemon_llm_provider(cfg.get("llm_provider", ""))
        logger.debug("Creating HindsightEmbedded client (profile=%s, provider=%s)",
                     cfg.get("profile", "hermes"), llm_provider)
        self._idle_timeout = self._int_setting(
            "idle_timeout", "HINDSIGHT_IDLE_TIMEOUT", _DEFAULT_IDLE_TIMEOUT, env_default=self._idle_timeout,
        )
        kwargs = dict(profile=cfg.get("profile", "hermes"), llm_provider=llm_provider,
                      llm_api_key=_embedded_llm_api_key(cfg), llm_model=cfg.get("llm_model", ""),
                      idle_timeout=self._idle_timeout)
        if self._llm_base_url:
            kwargs["llm_base_url"] = self._llm_base_url
        return HindsightEmbedded(**kwargs)

    def _new_cloud_client(self):
        _ensure_client_dependency()
        from hindsight_client import Hindsight
        kwargs = {"base_url": self._api_url, "timeout": float(self._timeout or _DEFAULT_TIMEOUT)}
        if self._api_key:
            kwargs["api_key"] = self._api_key
        logger.debug("Creating Hindsight cloud client (url=%s, has_key=%s, timeout=%s)",
                     self._api_url, bool(self._api_key), kwargs["timeout"])
        return Hindsight(**kwargs)

    def _get_client(self):
        """Return the cached Hindsight client (created once, reused)."""
        if self._mode == "disabled":
            # Never fall through to the cloud client for a provider that disabled itself.
            raise RuntimeError("Hindsight is disabled (local runtime unavailable)")
        if self._client is None:
            self._client = self._new_embedded_client() if self._mode == "local_embedded" else self._new_cloud_client()
        return self._client

    def _run_sync(self, coro, *, keep_pending: Callable[[Any], None] | None = None, timeout: float | None = None):
        """Schedule *coro* on the shared loop using the configured timeout (or a tighter *timeout*)."""
        limit = self._timeout if timeout is None else min(float(self._timeout or _DEFAULT_TIMEOUT), timeout)
        return _run_sync(coro, timeout=limit, keep_pending=keep_pending)

    def _run_hindsight_operation(self, operation, *, keep_pending: Callable[[Any], None] | None = None,
                                 timeout: float | None = None):
        """Run an async client operation; for local_embedded, a stale-daemon
        connection failure recreates the client and retries once. A *timeout* is one budget
        for the whole operation: the retry gets only what the first attempt left, or none."""
        private = _QUEUED_PRIVATE_ROUTE.get()
        if private is None:
            private = self.read_only
        if private:
            from agent.incognito import incognito_scope
            from .private_reads import PrivateReadClient
            with incognito_scope(True, getattr(self, "_session_id", None)):
                client = PrivateReadClient(base_url=self._api_url, api_key=self._api_key,
                                           timeout=float(self._timeout or _DEFAULT_TIMEOUT),
                                           session_id=str(getattr(self, "_session_id", "") or ""),
                                           epoch=getattr(self, "_privacy_epoch", 0))
                return self._run_sync(operation(client), timeout=timeout)
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            return self._run_sync(operation(self._get_client()), keep_pending=keep_pending, timeout=timeout)
        except Exception as exc:
            text = f"{type(exc).__name__}: {exc}".lower()
            if self._mode != "local_embedded" or not any(m in text for m in _RETRIABLE_CONNECTION_MARKERS):
                raise
            logger.info("Hindsight embedded daemon appears unreachable; recreating client and retrying once: %s", exc)
            self._client = None
            self._client = client = self._get_client()
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                raise
            return self._run_sync(operation(client), keep_pending=keep_pending, timeout=left)

    # -- retain writer thread + server-side visibility -------------------------

    def _ensure_writer(self) -> None:
        """Lazy-start the single retain-writer thread (tools-only providers never pay for it)."""
        if (thread := self._writer_thread) is not None and thread.is_alive():
            return
        # A previous writer may have exited after shutdown(); allow the fresh one to drain.
        self._shutting_down.clear()
        # The dispatcher outlives its initiating turn. Each job below carries its
        # own provenance, while the dispatcher keeps the owning profile/secrets.
        from agent.incognito import shared_worker_context
        thread = shared_worker_context().run(spawn_context_thread, self._writer_loop, name="hindsight-writer")
        thread._census_started_ns = time.monotonic_ns()  # Disambiguate replacement writers and reused OS IDs.
        self._writer_thread = self._sync_thread = thread
        thread.start()

    def _register_atexit(self) -> None:
        """Idempotent atexit drain: a CLI exit that skips MemoryManager.shutdown_all()
        must not race interpreter teardown."""
        if not self._atexit_registered:
            self._atexit_registered = True
            atexit.register(self._atexit_shutdown)

    def _writer_loop(self) -> None:
        """Drain the retain queue serially until the sentinel. A failing job can't
        kill the writer; task_done() always fires so queue.join() works. A failed job
        is kept (bounded) and retried in order instead of being discarded: append-mode
        deltas are dropped from ``_session_turns`` once queued, so the job is the only copy."""
        while True:
            try:
                job = self._retain_queue.get(timeout=1.0)
            except queue.Empty:
                if self._shutting_down.is_set():
                    return
                if self._retain_backlog and time.monotonic() >= self._retain_backlog_next_at:
                    self._drain_retain_backlog()
                self._poll_late_retain_ops()
                continue
            try:
                if job is _WRITER_SENTINEL:
                    if self._retain_backlog:
                        self._drain_retain_backlog()  # one last attempt before exit
                    if self._retain_backlog:
                        logger.warning("Hindsight shutting down with %d unretained job(s) after retries",
                                       len(self._retain_backlog))
                    return
                if len(self._retain_backlog) >= _RETAIN_BACKLOG_MAX:
                    self._retain_backlog.popleft()
                    logger.warning("Hindsight retain backlog full (%d); dropped the oldest failed retain",
                                   _RETAIN_BACKLOG_MAX)
                waiting = bool(self._retain_backlog) and time.monotonic() < self._retain_backlog_next_at
                self._retain_backlog.append([job, 0])
                # Behind a failed job still inside its backoff, a new job just queues (order is
                # preserved); only the idle poll or shutdown retries the head.
                if not waiting:
                    self._drain_retain_backlog()
            finally:
                self._retain_queue.task_done()

    def _drain_retain_backlog(self) -> None:
        """Run backlog jobs oldest-first; stop at the first failure to keep their order."""
        while self._retain_backlog:
            entry = self._retain_backlog[0]
            try:
                entry[0]()
            except Exception as exc:
                entry[1] += 1
                if entry[1] >= _RETAIN_MAX_ATTEMPTS:
                    self._retain_backlog.popleft()
                    logger.warning("Hindsight retain failed %d times; giving up on it: %s",
                                   entry[1], exc, exc_info=True)
                    continue
                delay = min(_RETAIN_RETRY_MAX_S, _RETAIN_RETRY_BASE_S * 2 ** (entry[1] - 1))
                self._retain_backlog_next_at = time.monotonic() + delay
                logger.warning("Hindsight retain failed (attempt %d/%d, %d pending); retrying in %.0fs: %s",
                               entry[1], _RETAIN_MAX_ATTEMPTS, len(self._retain_backlog), delay, exc)
                return
            self._retain_backlog.popleft()

    def _atexit_shutdown(self) -> None:
        try:
            if not self._shutting_down.is_set():
                self.shutdown()
        except Exception as exc:
            logger.debug("Hindsight atexit shutdown failed: %s", exc)

    def _track_retain_ops(self, retain_response, bank_id: str) -> None:
        """Record the async ``operation_id``/``operation_ids`` of an aretain_batch reply
        (pending until recall-visible). No id (older API / sync completion) leaves
        only the local queue drain as a signal."""
        raw_ids = [getattr(retain_response, "operation_id", None), *(getattr(retain_response, "operation_ids", None) or [])]
        if ids := [str(op) for op in raw_ids if op]:
            with self._pending_retain_ops_lock:
                self._expire_retain_ops_locked()
                for op_id in ids:
                    self._pending_retain_ops.setdefault(op_id, PendingRetainOperation(
                        bank_id, time.monotonic() + _RETAIN_OP_TRACKING_TTL_S))
                dropped = max(0, len(self._pending_retain_ops) - _RETAIN_OP_TRACKING_MAX)
                for _ in range(dropped):
                    oldest = min(self._pending_retain_ops, key=lambda key: self._pending_retain_ops[key].expires_at)
                    self._pending_retain_ops.pop(oldest)
                if dropped:
                    logger.warning("Hindsight retain visibility tracking full; expired %d oldest op(s)", dropped)

    def _expire_retain_ops_locked(self) -> None:
        expired = [op_id for op_id, op in self._pending_retain_ops.items()
                   if op.expires_at <= time.monotonic()]
        for op_id in expired:
            self._pending_retain_ops.pop(op_id)
        if expired:
            logger.warning("Hindsight retain visibility expired for %d unresolved op(s)", len(expired))

    def _poll_late_retain_ops(self) -> None:
        """Bounded idle polling preserves accepted operations after their first wait."""
        with self._pending_retain_ops_lock:
            if time.monotonic() < self._retain_status_next_at:
                return
            self._retain_status_next_at = time.monotonic() + self._RETAIN_LATE_POLL_INTERVAL_S
            self._expire_retain_ops_locked()
            # Tools-only, synchronous recall, disabled prefetch waits, and the
            # final turn before idle never reach the prefetch barrier.
            timeout = self._prefetch_retain_drain_timeout
            unbounded_wait = (timeout <= 0 and self._prefetch_waits_for_retain
                              and not self._recall_sync and not self._recall_disabled())
            if not self._retain_visibility_waiters and not unbounded_wait:
                for op in self._pending_retain_ops.values():
                    first_wait_deadline = op.expires_at - _RETAIN_OP_TRACKING_TTL_S + max(0.0, timeout)
                    if time.monotonic() >= first_wait_deadline:
                        op.wait_for_visibility = False
            pending = [(op_id, op) for op_id, op in self._pending_retain_ops.items()
                       if not op.wait_for_visibility]
        deadline = time.monotonic() + 2.0
        for op_id, op in pending:
            left = deadline - time.monotonic()
            if left <= 0 or self._shutting_down.is_set():
                return
            with self._pending_retain_ops_lock:
                if self._pending_retain_ops.get(op_id) is not op:
                    continue
                # A slow status endpoint must not starve later operations.
                self._pending_retain_ops.pop(op_id)
                self._pending_retain_ops[op_id] = op
            if self._is_retain_op_complete(op.bank_id, op_id, timeout=left):
                with self._pending_retain_ops_lock:
                    if self._pending_retain_ops.get(op_id) is op:
                        self._pending_retain_ops.pop(op_id)

    def _is_retain_op_complete(self, bank_id: str, op_id: str, timeout: float | None = None) -> bool:
        """True when a server-side retain op is done or gone (completed ops are evicted,
        so 404 = no longer pending). Transient errors (and a status request that outlives
        *timeout*) -> False, caller keeps waiting."""
        from hindsight_client_api.exceptions import NotFoundException

        try:
            resp = self._run_hindsight_operation(
                lambda client: client.operations.get_operation_status(bank_id=bank_id, operation_id=op_id),
                timeout=timeout,
            )
        except NotFoundException:
            return True
        except Exception as exc:
            logger.debug("Prefetch: operation status check failed for %s: %s", op_id, exc)
            return False
        status = str(getattr(resp, "status", "") or "").lower()
        if status == "failed":
            logger.warning("Hindsight retain operation failed: op=%s bank=%s", op_id, bank_id)
        return status in {"completed", "failed"}

    def _wait_for_retains_drained(self, timeout: float) -> bool:
        """Block up to *timeout* s for the last retain to become recall-visible
        (prefetch thread only, never the reply path). Two barriers on one budget:
        (1) the writer queue drains — polls ``unfinished_tasks`` rather than
        ``queue.join()`` so a wedged write can't hang the prefetch; (2) the
        server-side async ops complete (async retain returns on acceptance, not
        durability). False on timeout/shutdown."""
        deadline = None if timeout <= 0 else time.monotonic() + timeout
        expired = lambda: deadline is not None and time.monotonic() >= deadline
        # The budget bounds each status request and poll sleep too, not only the loop checks.
        remaining = lambda: None if deadline is None else max(0.0, deadline - time.monotonic())
        # A failed retain leaves the queue (task_done) but stays in the retry backlog until it
        # succeeds or is abandoned, so the backlog is part of the barrier too.
        while self._retain_queue.unfinished_tasks > 0 or self._retain_backlog:
            if self._shutting_down.is_set():
                return False
            if expired():
                logger.debug("Prefetch: retain drain timed out after %.1fs (%d queued, %d awaiting retry)",
                             timeout, self._retain_queue.unfinished_tasks, len(self._retain_backlog))
                return False
            time.sleep(0.05)
        return self._wait_for_server_retain_ops(expired, timeout, remaining)

    def _wait_for_server_retain_ops(self, _expired: Callable[[], bool], timeout: float,
                                    _remaining: Callable[[], float | None] = lambda: None) -> bool:
        with self._pending_retain_ops_lock:
            self._retain_visibility_waiters += 1
        try:
            return self._poll_server_retain_ops(_expired, timeout, _remaining)
        finally:
            with self._pending_retain_ops_lock:
                self._retain_visibility_waiters -= 1

    def _poll_server_retain_ops(self, _expired: Callable[[], bool], timeout: float,
                               _remaining: Callable[[], float | None]) -> bool:
        """Wait once per accepted op, then leave late completion to idle polling."""
        while True:
            with self._pending_retain_ops_lock:
                self._expire_retain_ops_locked()
                pending = [(op_id, op) for op_id, op in self._pending_retain_ops.items()
                           if op.wait_for_visibility]
            if not pending:
                return True
            if self._shutting_down.is_set():
                return False
            done: set[str] = set()
            for op_id, op in pending:
                if self._shutting_down.is_set():
                    return False
                if _expired():
                    break
                if self._is_retain_op_complete(op.bank_id, op_id, timeout=_remaining()):
                    done.add(op_id)
            with self._pending_retain_ops_lock:
                for op_id in done:
                    self._pending_retain_ops.pop(op_id, None)
                unresolved = [op_id for op_id, _ in pending if op_id in self._pending_retain_ops]
                if not any(op.wait_for_visibility for op in self._pending_retain_ops.values()):
                    return True
                late = len(unresolved) if _expired() else 0
                if late:
                    for op_id in unresolved:
                        self._pending_retain_ops[op_id].wait_for_visibility = False
            if late:
                logger.warning("Prefetch: server retain visibility timed out after %.1fs; "
                               "tracking %d unresolved op(s) in background "
                               "(recall may miss the just-completed turn)", timeout, late)
                return False
            left = _remaining()
            time.sleep(self._RETAIN_OP_POLL_INTERVAL_S if left is None else min(self._RETAIN_OP_POLL_INTERVAL_S, left))

    # -- retain target -----------------------------------------------------------

    def _resolve_retain_target(self, fallback_document_id: str) -> tuple[str, str | None]:
        """(document_id, update_mode) from live API capability: >= 0.5.0 reuses the
        stable session-scoped id with ``update_mode='append'``; older APIs get
        *fallback_document_id* (per-process unique) and no update_mode — the only
        way the resume-overwrite fix works there. The /version probe targets the
        embedded client's dynamic per-profile port when running, else api_url.

        On Hindsight ≥ 0.5.0 the API supports ``update_mode='append'``, which lets us reuse a stable
        session-scoped ``document_id`` across process lifecycles without overwriting prior turns. On older
        APIs we fall back to *fallback_document_id* (the per-process unique ``f"{session_id}-{start_ts}"``
        minted at initialize / switch time) and don't pass ``update_mode`` at all — that's the only way the
        resume-overwrite fix (#6654) keeps working on legacy servers.
        """
        url = getattr(self._client, "url", None) if self._mode == "local_embedded" else None
        probe_url = str(url) if url else (self._api_url or "")
        if self._session_id and _check_api_supports_update_mode_append(probe_url, self._api_key):
            return self._session_id, "append"
        return fallback_document_id, None

    # -- lifecycle ---------------------------------------------------------------

    def initialize(self, session_id: str, **kwargs) -> None:
        self._cron_skipped = (
            kwargs.get("agent_context", "") == "cron" or kwargs.get("platform", "") == "cron"
        )
        self._session_id = str(session_id or "").strip()
        self._parent_session_id = _lineage_parent(self._session_id, kwargs.get("parent_session_id"))
        # Status channel for the retain indicator (recall reports via recall_status()).
        if callable(kwargs.get("status_callback")):
            self._status_callback = kwargs["status_callback"]
        # Gated presentation for automatic startup warnings (agent._emit_warning on CLI).
        self._warning_callback = kwargs.get("warning_callback") if callable(kwargs.get("warning_callback")) else None
        self._platform = str(kwargs.get("platform") or "cli")
        # session_id stays in tags so processes for one session remain filterable together.
        self._document_id = _mint_document_id(self._session_id)

        self._config = cfg = _load_config()
        for name in _SESSION_KWARGS:
            setattr(self, f"_{name}", str(kwargs.get(name) or "").strip())
        self._turn_index = self._last_retained_turn_count = 0
        self._session_turns = []
        if self._cron_skipped:
            logger.debug("Hindsight retain skipped: cron context")
        self._mode = cfg.get("mode", "cloud")
        self._timeout = self._int_setting("timeout", "HINDSIGHT_TIMEOUT", _DEFAULT_TIMEOUT)
        self._idle_timeout = self._int_setting("idle_timeout", "HINDSIGHT_IDLE_TIMEOUT", _DEFAULT_IDLE_TIMEOUT)
        if self._mode == "local":  # legacy alias
            self._mode = "local_embedded"
        if self._mode == "local_embedded":
            # Must precede the daemon_embed_manager import, which reads it at import time.
            _export_port_health_grace_timeout(cfg)
            available, reason = _check_local_runtime()
            if not available:
                logger.warning("Hindsight local mode disabled because its runtime could not be imported: %s.%s",
                               reason, _local_runtime_hint(reason))
                self._mode = "disabled"
                return
        self._apply_connection_settings(cfg)
        self._apply_retain_settings(cfg)
        self._apply_recall_settings(cfg)

        client_version = "unknown"
        with contextlib.suppress(Exception):
            from importlib.metadata import version as pkg_version
            client_version = pkg_version("hindsight-client")
        logger.info("Hindsight initialized: mode=%s, api_url=%s, bank=%s, budget=%s, memory_mode=%s, prefetch_method=%s, client=%s",
                    self._mode, self._api_url, self._bank_id, self._budget, self._memory_mode, self._prefetch_method, client_version)
        if self._bank_id_template:
            logger.debug("Hindsight bank resolved from template %r: profile=%s workspace=%s platform=%s user=%s -> bank=%s",
                         self._bank_id_template, self._agent_identity, self._agent_workspace,
                         self._platform, self._user_id, self._bank_id)
        logger.debug("Hindsight config: auto_retain=%s, auto_recall=%s, retain_every_n=%d, "
                     "retain_async=%s, retain_context=%s, recall_max_tokens=%d, recall_max_input_chars=%d, tags=%s, recall_tags=%s",
                     self._auto_retain, self._auto_recall, self._retain_every_n_turns,
                     self._retain_async, self._retain_context, self._recall_max_tokens, self._recall_max_input_chars,
                     self._tags, self._recall_tags)

        if self._mode == "local_embedded":
            self._start_embedded_daemon()

    def _apply_connection_settings(self, cfg: dict) -> None:
        """Endpoint, bank and mode selectors from *cfg* (env fallbacks where documented)."""
        self._api_key = _cloud_api_key(cfg)
        default_url = _DEFAULT_LOCAL_URL if self._mode in {"local_embedded", "local_external"} else _DEFAULT_API_URL
        self._api_url = cfg.get("api_url") or get_secret("HINDSIGHT_API_URL", "") or default_url
        self._llm_base_url = cfg.get("llm_base_url", "")

        banks = cfg_get(cfg, "banks", "hermes", default={})
        self._bank_id_template = cfg.get("bank_id_template", "") or ""
        self._bank_id = _resolve_bank_id_template(
            self._bank_id_template,
            fallback=cfg.get("bank_id") or banks.get("bankId", "hermes"),
            profile=self._agent_identity, workspace=self._agent_workspace,
            platform=self._platform, user=self._user_id, session=self._session_id,
        )
        budget = cfg.get("recall_budget") or cfg.get("budget") or banks.get("budget", "mid")
        self._budget = budget if budget in _VALID_BUDGETS else "mid"
        memory_mode = cfg.get("memory_mode", "hybrid")
        self._memory_mode = memory_mode if memory_mode in _SYSTEM_PROMPT_TAILS else "hybrid"
        prefetch_method = cfg.get("recall_prefetch_method") or cfg.get("prefetch_method", "recall")
        self._prefetch_method = prefetch_method if prefetch_method in {"recall", "reflect"} else "recall"
        self._bank_mission = cfg.get("bank_mission", "")
        self._bank_retain_mission = cfg.get("bank_retain_mission") or None

    def _apply_retain_settings(self, cfg: dict) -> None:
        def _cfg_or_env(key: str, env_var: str, default: str = "") -> Any:
            # The env half is the same per-profile value ``_load_config`` resolves through the scope;
            # a raw read here handed a multiplexed secondary the DEFAULT profile's retain shaping back.
            return cfg.get(key) or _scoped_setting(env_var, default)

        self._retain_tags = _normalize_retain_tags(_cfg_or_env("retain_tags", "HINDSIGHT_RETAIN_TAGS"))
        self._tags = self._retain_tags or None
        self._observation_scopes = _normalize_observation_scopes(
            _cfg_or_env("observation_scopes", "HINDSIGHT_RETAIN_OBSERVATION_SCOPES"))
        self._retain_source = str(_cfg_or_env("retain_source", "HINDSIGHT_RETAIN_SOURCE", _DEFAULT_RETAIN_SOURCE)).strip()
        self._retain_strategy = str(_cfg_or_env("retain_strategy", "HINDSIGHT_RETAIN_STRATEGY", _DEFAULT_RETAIN_STRATEGY)).strip()
        self._retain_user_prefix = str(_cfg_or_env("retain_user_prefix", "HINDSIGHT_RETAIN_USER_PREFIX", "User")).strip() or "User"
        self._retain_assistant_prefix = (
            str(_cfg_or_env("retain_assistant_prefix", "HINDSIGHT_RETAIN_ASSISTANT_PREFIX", "Assistant")).strip()
            or "Assistant"
        )
        self._apply_retain_policy(cfg)

    def _apply_retain_policy(self, cfg: dict) -> None:
        """Pure-config retain knobs (no env/secret reads; ``{}`` yields the defaults)."""
        self._auto_retain = cfg.get("auto_retain", True)
        self._retain_every_n_turns = max(1, int(cfg.get("retain_every_n_turns", 1)))
        self._retain_context = cfg.get("retain_context", _RETAIN_CONTEXT_DEFAULT)
        self._retain_async = cfg.get("retain_async", True)
        # On by default so the user SEES memory working whether or not the model
        # mentions it; off switch for customer-facing agents (recall_indicator too).
        self._retain_indicator = bool(cfg.get("retain_indicator", True))
        # The next turn's warm prefetch could read BEFORE an async retain is
        # recall-visible; when True it first waits (bounded, off the reply path)
        # for the queue to drain AND the server-side op(s) to complete.
        self._prefetch_waits_for_retain = cfg.get("prefetch_waits_for_retain", True)
        self._prefetch_retain_drain_timeout = float(cfg.get("prefetch_retain_drain_timeout", 10.0))

    def _apply_recall_settings(self, cfg: dict) -> None:
        """Recall knobs are pure config too (``{}`` yields the defaults)."""
        # The schema documents a comma-separated string; the SDK's RecallRequest needs a list.
        self._recall_tags = _normalize_retain_tags(cfg.get("recall_tags")) or None
        self._recall_tags_match = cfg.get("recall_tags_match", "any")
        self._auto_recall = cfg.get("auto_recall", True)
        self._recall_sync = bool(cfg.get("recall_sync", False))
        self._recall_max_tokens = int(cfg.get("recall_max_tokens", 4096))
        self._recall_max_input_chars = int(cfg.get("recall_max_input_chars", 800))
        self._recall_owner_subject = str(cfg.get("recall_owner_subject") or "").strip()
        # None -> observation-only (Hindsight's consolidated, deduplicated layer; raw
        # world/experience facts re-ship the evidence they summarize and burn the
        # recall_max_tokens budget); a comma-separated string is accepted for parity
        # with recall_tags; an explicit list broadens or disables the filter.
        configured_types = cfg.get("recall_types")
        if isinstance(configured_types, str):
            self._recall_types = [t.strip() for t in configured_types.split(",") if t.strip()]
        else:
            # Only an unset key gets the default; an explicit empty list disables the filter.
            self._recall_types = ["observation"] if configured_types is None else list(configured_types)
        self._recall_prompt_preamble = cfg.get("recall_prompt_preamble", "")
        self._recall_indicator = bool(cfg.get("recall_indicator", True))

    def _start_embedded_daemon(self) -> None:
        """Start the embedded daemon on a background thread (Rich output -> log file)."""
        # PostgreSQL's initdb refuses root; without this guard the start thread
        # retries forever, reloading embedding models (~958MB RAM, ~33% CPU)
        # with no user-visible error.
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            msg = ("Hindsight local_embedded mode cannot run as root "
                   "(PostgreSQL initdb refuses root). Skipping the embedded "
                   "memory daemon. Run Hermes as a non-root user, or switch "
                   "to cloud / local_external mode via 'hermes memory setup'.")
            logger.warning(msg)
            # Surface to the terminal too — a daemon that never starts would otherwise fail silently and
            # the user would only see Hermes get sluggish (issue #13125). This is an automatic
            # startup diagnostic: it goes through the agent's gated warning sink when wired,
            # otherwise through the shared render boundary; the log line above never does.
            with contextlib.suppress(Exception):
                cb = getattr(self, "_warning_callback", None)
                if cb is not None:
                    cb(msg)
                else:
                    from gateway.warning_notifications import render_notification
                    render_notification(lambda: print(f"  ⚠ {msg}", file=sys.stderr, flush=True),
                                        platform=getattr(self, "_platform", "cli"))
            self._mode = "disabled"
            return
        spawn_context_thread(self._daemon_start_worker, name="hindsight-daemon-start").start()

    def _daemon_start_worker(self) -> None:
        import traceback
        log_path = get_hermes_home() / "logs" / "hindsight-embed.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        def _log(text: str) -> None:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(text)

        try:
            # Rich console -> our log file (redirecting global fds would capture other threads).
            import hindsight_embed.daemon_embed_manager as dem
            from rich.console import Console
            dem.console = Console(file=open(log_path, "a", encoding="utf-8"), force_terminal=False)

            client = self._get_client()
            profile = self._config.get("profile", "hermes")
            # Profile .env out of sync with config -> rewrite and restart a running daemon.
            # Fail-closed on key material: when this process holds no key (no secret
            # scope on this thread) but the file does, a rewrite would destroy the
            # only key copy the daemon subprocess can read. Skip the write AND the
            # stop: restarting the daemon now would boot it keyless, which is the
            # exact outage this guards against. _get_client() above already passed
            # whatever key WAS available into the in-process client kwargs.
            if _load_simple_env(_embedded_profile_env_path(self._config)) != _build_embedded_profile_env(self._config):
                if _may_rewrite_profile_env(self._config):
                    _materialize_embedded_profile_env(self._config)
                    if client._manager.is_running(profile):
                        _log("\n=== Config changed, restarting daemon ===\n")
                        client._manager.stop(profile)
                else:
                    logger.warning(
                        "Hindsight profile env for %r holds an LLM API key this process cannot see "
                        "(no secret scope); leaving the file untouched so the daemon keeps its key.",
                        profile)
                    _log("\n=== Profile env has a key this process cannot see; left untouched ===\n")
            client._ensure_started()
            _log("\n=== Daemon started successfully ===\n")
        except Exception as e:
            _log(f"\n=== Daemon startup failed: {e} ===\n" + traceback.format_exc())

    def system_prompt_block(self) -> str:
        if self._mode == "disabled":
            return ""  # Don't advertise memory that can't be reached.
        mode = self._memory_mode if self._memory_mode in _SYSTEM_PROMPT_TAILS else "hybrid"
        label = "" if mode == "hybrid" else f" ({mode} mode)"
        return f"# Hindsight Memory\nActive{label}. Bank: {self._bank_id}, budget: {self._budget}.\n{_SYSTEM_PROMPT_TAILS[mode]}"

    # -- recall ------------------------------------------------------------------

    def _recall_disabled(self) -> bool:
        """Guards shared by the async and synchronous recall paths."""
        why = ("provider disabled" if self._mode == "disabled"
               else "tools-only mode" if self._memory_mode == "tools" else "auto_recall disabled" if not self._auto_recall
               else "shutting down" if self._shutting_down.is_set() else None)
        if why:
            logger.debug("Prefetch: skipped (%s)", why)
        return why is not None

    def _recall(self, query: str) -> list:
        return self._recall_response(query).results or []

    def _recall_response(self, query: str):
        kwargs: dict = {"bank_id": self._bank_id, "query": query, "budget": self._budget, "max_tokens": self._recall_max_tokens}
        if self._recall_tags:
            kwargs.update(tags=self._recall_tags, tags_match=self._recall_tags_match)
        if self._recall_types:
            kwargs["types"] = self._recall_types
        return self._run_hindsight_operation(lambda client: client.arecall(**kwargs))

    def _apply_bank_missions(self, bank_id: str) -> None:
        """Apply configured ``bank_mission``/``bank_retain_mission`` to *bank_id* through the
        Banks API, once per bank (dynamic banks included). Best effort: a failure is logged
        and not retried, so an unavailable endpoint never taxes every retain."""
        if self.read_only or not (self._bank_mission or self._bank_retain_mission) or not bank_id:
            return
        with self._mission_lock:
            done = self._mission_banks.get(bank_id)
            owner = done is None
            if owner:
                done = self._mission_banks[bank_id] = threading.Event()
        if not owner:
            # Another caller is applying this bank's missions: don't reach the bank before that
            # attempt has finished. The owner's attempt is bounded by one explicit budget (below)
            # and always sets the event, so waiting for it rather than a separate clock can't
            # let this caller overtake a slow but successful application.
            done.wait()
            return
        kwargs: dict[str, Any] = {"bank_id": bank_id}
        if self._bank_mission:
            kwargs["reflect_mission"] = self._bank_mission
        if self._bank_retain_mission:
            kwargs["retain_mission"] = self._bank_retain_mission
        budget = float(self._timeout or _DEFAULT_TIMEOUT)
        pending: list = []
        try:
            # One budget for the whole attempt, including an embedded reconnect retry.
            self._run_hindsight_operation(lambda client: client.acreate_bank(**kwargs),
                                          keep_pending=pending.append, timeout=budget)
        except TimeoutError:
            # The wait timed out, not the request: it may still land. Waiters are released only
            # once it has actually finished (or a final cap passes), so none overtakes it.
            if pending:
                concurrent.futures.wait(pending[-1:], timeout=budget)
            if not pending or not pending[-1].done():
                logger.warning("Hindsight: mission update for bank %s still unresolved after %.1fs; "
                               "proceeding without confirmation", bank_id, 2 * budget)
            elif pending[-1].cancelled() or pending[-1].exception() is not None:
                logger.warning("Hindsight: could not apply configured missions to bank %s: %s", bank_id,
                               "cancelled" if pending[-1].cancelled() else pending[-1].exception())
        except Exception as exc:
            logger.warning("Hindsight: could not apply configured missions to bank %s: %s", bank_id, exc)
        finally:
            done.set()

    def _reflect(self, query: str) -> str | None:
        return self._reflect_response(query).text

    def _reflect_response(self, query: str):
        self._apply_bank_missions(self._bank_id)
        return self._run_hindsight_operation(
            lambda client: client.areflect(bank_id=self._bank_id, query=query, budget=self._budget)
        )

    def _owner_subject_query(self, query: str) -> str | None:
        """The owner-anchored twin of a first-person query, or None when it doesn't apply.

        "my car" carries no subject entity, so the owner's facts never enter Hindsight's
        candidate pool; naming the owner does. The twin supplements the user's words, it
        never replaces them (see ``_recall_with_owner_subject``).
        """
        owner = self._recall_owner_subject
        if (not owner or not _FIRST_PERSON.search(query)
                or re.search(rf"(?<!\w){re.escape(owner)}(?!\w)", query, re.IGNORECASE)):
            return None
        return f"{query} ({owner})"

    def _recall_with_owner_subject(self, query: str, owner_query: str) -> list:
        """Recall the user's words and the owner-anchored twin, merged round-robin.

        Interleaving keeps the original ranking's head (generic first-person questions such
        as "how do I fix this build" stay answered) while the twin adds the owner's personal
        facts. The merge is capped at roughly one recall's token budget so auto-recall does
        not double the injected context.
        """
        def kwargs(q: str) -> dict:
            kw: dict = {"bank_id": self._bank_id, "query": q, "budget": self._budget,
                        "max_tokens": self._recall_max_tokens}
            if self._recall_tags:
                kw.update(tags=self._recall_tags, tags_match=self._recall_tags_match)
            if self._recall_types:
                kw["types"] = self._recall_types
            return kw

        async def _both(client):
            responses = await asyncio.gather(client.arecall(**kwargs(query)), client.arecall(**kwargs(owner_query)),
                                             return_exceptions=True)
            # Raise inside the operation so _run_hindsight_operation's reconnect retry still sees
            # a dead embedded daemon; one failed request alone must not discard the other's results.
            if all(isinstance(resp, BaseException) for resp in responses):
                raise responses[0]
            return responses

        original, owner = ([] if isinstance(resp, BaseException) else resp.results or []
                           for resp in self._run_hindsight_operation(_both))
        merged, seen, used = [], set(), 0
        for pair in itertools.zip_longest(original, owner):
            for result in pair:
                key = getattr(result, "id", None) or getattr(result, "text", None)
                if result is None or not getattr(result, "text", None) or key in seen:
                    continue
                cost = len(result.text) // 4 + 1
                if merged and used + cost > self._recall_max_tokens:
                    return merged
                seen.add(key)
                merged.append(result)
                used += cost
        return merged

    def _do_recall(self, query: str) -> tuple[str, int]:
        """One recall/reflect for *query* (background prefetch and ``recall_sync`` paths)
        -> (text, memory count); the count is 0 for reflect (synthesis) and on error."""
        if self._recall_max_input_chars:
            query = query[:self._recall_max_input_chars]
        try:
            if self._prefetch_method == "reflect":
                logger.debug("Recall: calling reflect (bank=%s, query_len=%d)", self._bank_id, len(query))
                return self._reflect(query) or "", 0
            logger.debug("Recall: calling recall (bank=%s, query_len=%d, budget=%s)",
                         self._bank_id, len(query), self._budget)
            owner_query = self._owner_subject_query(query)
            cap = self._recall_max_input_chars
            if owner_query and cap and len(owner_query) > cap:
                # The owner twin is a second outbound query: trim the base so the twin, suffix
                # included, stays inside the same cap.
                room = cap - (len(owner_query) - len(query))
                owner_query = self._owner_subject_query(query[:room]) if room > 0 else None
            results = self._recall_with_owner_subject(query, owner_query) if owner_query else self._recall(query)
            logger.debug("Recall: returned %d results", len(results))
            return "\n".join(f"- {r.text}" for r in results if r.text), len(results)
        except Exception as e:
            from .private_reads import PrivateReadError
            if isinstance(e, PrivateReadError):
                # Content-free by construction. Report it instead of a silent empty recall.
                logger.warning("Hindsight private recall refused: %s", e)
                return "", _RECALL_REFUSED
            logger.debug("Hindsight recall failed: %s", e, exc_info=True)
            return "", 0

    def _finish_prefetch(self, result: str, count: int) -> str:
        """Record indicator state (cleared on empty turns, never a stale count); format the block."""
        self._last_recall_refused = count == _RECALL_REFUSED
        self._last_recall_returned, self._last_recall_count = bool(result), count if result else 0
        if not result:
            logger.debug("Prefetch: no results available")
            return ""
        logger.debug("Prefetch: returning %d chars of context", len(result))
        header = self._recall_prompt_preamble or (
            "# Hindsight Memory (persistent cross-session context)\n"
            "Use this to answer questions about the user and prior sessions. "
            "Do not call tools to look up information that is already present here."
        )
        return f"{header}\n\n{result}"

    def _join_prefetch(self, timeout: float, *, log: bool = False) -> None:
        if not (self._prefetch_thread and self._prefetch_thread.is_alive()):
            return
        if log:
            logger.debug("Prefetch: waiting for background thread to complete")
        self._prefetch_thread.join(timeout=timeout)

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        # Opt-in: recall synchronously against the *current* message so the
        # injected memories match this turn's query, not the previous turn's.
        # See NousResearch/hermes-agent#5820.
        if self._recall_sync:
            return self._finish_prefetch(*(("", 0) if self._recall_disabled() else self._do_recall(query)))
        # Default: the background worker's result for the previous turn (capped join).
        self._join_prefetch(3.0, log=True)
        with self._prefetch_lock:
            result, count = self._prefetch_result, self._prefetch_count
            self._prefetch_result, self._prefetch_count = "", 0
        return self._finish_prefetch(result, count)

    def recall_status(self) -> Optional[RecallStatus]:
        """Count injected by the last prefetch; None if nothing injected or ``recall_indicator=false``."""
        if self._last_recall_refused:
            # A degraded private recall is shown even with the count indicator off.
            return RecallStatus(provider_label="Hindsight", count=0, glyph=_HINDSIGHT_GLYPH,
                                detail="private recall unavailable, no memories used")
        if not self._recall_indicator or not self._last_recall_returned:
            return None
        return RecallStatus(provider_label="Hindsight", count=self._last_recall_count, glyph=_HINDSIGHT_GLYPH)

    def _reset_prefetch_result(self) -> None:
        self._prefetch_result, self._prefetch_count = "", 0

    def discard_prefetch(self) -> None:
        """Drop the buffered result; a worker still in flight belongs to a superseded generation."""
        with self._prefetch_worker_lock:
            self._prefetch_pending = None
            self._prefetch_generation.discard(self._reset_prefetch_result)

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        # Sync mode recalls live each turn — nothing to prime in the background.
        if self._recall_sync or self._recall_disabled() or self._shutting_down.is_set():
            return

        # Each queued request is its own generation: a worker that outlived prefetch()'s capped
        # join must not publish over a newer request's result, not only across session switches.
        # An older worker's result that landed after prefetch()'s capped join belongs to a
        # superseded query; it must not be injected for this one.
        with self._prefetch_worker_lock:
            if self._shutting_down.is_set():
                return
            generation = self._prefetch_generation.begin(self._reset_prefetch_result)
            self._prefetch_pending = (query, generation, self.read_only)
            if self._prefetch_running:
                return
            self._prefetch_running = True
            self._prefetch_thread = spawn_context_thread(self._run_prefetch, name="hindsight-prefetch")
            try:
                self._prefetch_thread.start()
            except Exception:
                self._prefetch_running = False
                self._prefetch_thread = None
                raise

    def _run_prefetch(self) -> None:
        """One in-flight recall plus one latest-wins slot, rather than a thread per turn."""
        try:
            while True:
                with self._prefetch_worker_lock:
                    pending, self._prefetch_pending = self._prefetch_pending, None
                    if pending is None or self._shutting_down.is_set():
                        self._prefetch_running = False
                        return
                query, generation, private = pending
                route = _QUEUED_PRIVATE_ROUTE.set(private)
                try:
                    if self._prefetch_waits_for_retain:
                        self._wait_for_retains_drained(self._prefetch_retain_drain_timeout)
                    # A newer query queued during the drain wait supersedes this one: skip its
                    # recall so the latest query is not held behind a result nobody will read.
                    with self._prefetch_generation.publishing(generation) as current:
                        if not current:
                            continue
                    text, count = self._do_recall(query)
                    with self._prefetch_generation.publishing(generation) as current:
                        if current:
                            self._prefetch_result, self._prefetch_count = (
                                (text, count) if text or count == _RECALL_REFUSED else ("", 0))
                except Exception:
                    logger.debug("Hindsight prefetch failed", exc_info=True)
                finally:
                    _QUEUED_PRIVATE_ROUTE.reset(route)
        except BaseException:
            # A BaseException escaping the worker must not leave ``_prefetch_running`` stuck True,
            # or every later queue_prefetch() would wait on a worker that no longer exists.
            with self._prefetch_worker_lock:
                if self._prefetch_thread is threading.current_thread():
                    self._prefetch_running = False
            raise

    # -- retain ------------------------------------------------------------------

    def _build_turn_messages(self, user_content: str, assistant_content: str, *,
                             display_kind: Optional[str] = None, platform: Optional[str] = None) -> list[dict[str, str]]:
        user_content, assistant_content = filter_retain_messages(
            user_content, assistant_content, display_kind=display_kind, platform=platform)
        if not user_content and not assistant_content:
            return []
        now = _event_timestamp()  # one turn -> both messages share the event timestamp
        messages: list[dict[str, str]] = []
        for role, prefix, content in (
            ("user", self._retain_user_prefix, user_content),
            ("assistant", self._retain_assistant_prefix, assistant_content),
        ):
            if content:
                messages.append({"role": role, "content": f"{prefix}: {content}", "timestamp": now})
        return messages

    def _build_metadata(self, *, message_count: int, turn_index: int) -> dict[str, str]:
        metadata: dict[str, str] = {
            # UTC write/audit time (event time lives on the item timestamp).
            "retained_at": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "message_count": str(message_count),
            "turn_index": str(turn_index),
        }
        if self._retain_source:
            metadata["source"] = self._retain_source
        metadata.update({name: value for name in _METADATA_ATTRS if (value := getattr(self, f"_{name}"))})
        return metadata

    def _build_retain_kwargs(self, content: str, *, context: str | None = None,
                             metadata: dict[str, str] | None = None, tags: list[str] | None = None,
                             occurred_at: str | None = None, update_mode: str | None = None) -> dict[str, Any]:
        """Build one aretain_batch item. The server resolves occurred_start/end (incl.
        relative phrases in content) from the item timestamp: explicit occurred_at
        wins, else the configured event clock."""
        item: dict[str, Any] = {
            # See #93568.
            "content": content,
            "metadata": metadata or self._build_metadata(message_count=1, turn_index=self._turn_index),
            "timestamp": (occurred_at or "").strip() or _event_timestamp(),
        }
        merged_tags = _normalize_retain_tags(list(self._retain_tags) + _normalize_retain_tags(tags))
        item.update({k: v for k, v in (("context", context), ("update_mode", update_mode)) if v is not None})
        item.update({k: v for k, v in (("tags", merged_tags), ("observation_scopes", self._observation_scopes)) if v})
        # Per-item strategy: overrides the bank default for this item only. Omitted when
        # unset so the bank keeps deciding.
        if self._retain_strategy:
            item["strategy"] = self._retain_strategy
        return item

    def _retain_batch(self, item: dict, *, bank_id: str, document_id: str | None = None,
                      retain_async: bool | None = None, keep_pending: Callable[[Any], None] | None = None,
                      request_id: str | None = None):
        """Dispatch one item via aretain_batch (bank_id/document_id/retain_async are
        call-level args, never item keys)."""
        # A job queued while public keeps its public route after a later boundary.
        private = _QUEUED_PRIVATE_ROUTE.get()
        if private is None:
            private = self.read_only
        if private:
            return None
        self._apply_bank_missions(bank_id)
        kwargs: dict[str, Any] = {"bank_id": bank_id, "items": [item], "document_id": document_id, "retain_async": retain_async}
        kwargs = {k: v for k, v in kwargs.items() if v is not None}
        # One id for the whole save, logged before the send so a cut-off dispatch is still
        # traceable. The server echoes it on its timing and outcome lines. A retry of a send that
        # may have landed keeps the same id: the server treats it as idempotent and returns the
        # original operation instead of storing the item twice.
        if retain_async:
            from hindsight_client import Hindsight

            if "operation_id" in inspect.signature(Hindsight.aretain_batch).parameters:
                request_id = request_id or str(uuid.uuid4())
                kwargs["operation_id"] = request_id
        request_id = kwargs.get("operation_id")
        started = time.monotonic()
        logger.info("Hindsight retain dispatch: id=%s bank=%s async=%s", request_id or "-", bank_id, retain_async)
        try:
            resp = self._run_hindsight_operation(lambda client: client.aretain_batch(**kwargs),
                                                 keep_pending=keep_pending)
        except Exception:
            logger.warning("Hindsight retain dispatch failed: id=%s bank=%s after=%.1fs",
                           request_id or "-", bank_id, time.monotonic() - started)
            raise
        logger.info("Hindsight retain accepted: id=%s bank=%s after=%.1fs",
                    request_id or "-", bank_id, time.monotonic() - started)
        return resp


    def _make_turn_retain_job(self, turns: list[str], *, document_id: str, update_mode: str | None,
                              label: str, track_ops: bool = True) -> Callable[[], None]:
        """Writer job shipping *turns* as one document. Inputs are snapshotted NOW: the
        writer runs after later sync_turn() calls mutate _session_turns/_turn_index/_session_id."""
        content = "[" + ",".join(turns) + "]"
        message_count = 0
        for turn in turns:
            try:
                message_count += len(json.loads(turn))
            except (TypeError, json.JSONDecodeError):
                # Keep the helper usable for tests and legacy callers that
                # supply opaque turn labels instead of serialized messages.
                message_count += 2
        metadata = self._build_metadata(message_count=message_count, turn_index=self._turn_index)
        lineage = (("session", self._session_id), ("parent", self._parent_session_id))
        tags = [f"{kind}:{sid}" for kind, sid in lineage if sid] or None
        bank_id, retain_async = self._bank_id, self._retain_async
        # Retries rerun this closure. The next append to the same document is a
        # different write and must not replay the earlier operation's result.
        request_id = str(uuid.uuid4()) if retain_async else None
        # This item is a chat transcript, not an explicit hindsight_retain call.
        # Context is per item, so these instructions do not alter other bank uses.
        retain_context = (
            f"{self._retain_context}\n\nChat-session extraction: Keep confirmed decisions, "
            "stable user preferences, facts about the world, and concrete outcomes. "
            "Attribute claims to the speaker; an assistant proposal is not a user decision. "
            "Skip delegation/reviewer/process notices, acknowledgements, transient status, "
            "recalled context, and procedural tool chatter unless they establish an outcome."
        )
        # A timed-out send keeps running on the shared loop. Re-sending it while it may still land
        # would append the same turns twice, so a retry first settles the earlier attempt.
        in_flight: list = []
        # Snapshotted public turns stay public. A job built while private never sends.
        route = _QUEUED_PRIVATE_ROUTE.get()
        built_private = self.read_only if route is None else route

        def _job() -> None:
            if built_private:
                return
            if in_flight:
                earlier = in_flight[0]
                # Give the earlier send one more timeout to settle, then judge it by its own outcome
                # (never by a wait's TimeoutError, which can race its completion). Still running:
                # fail this attempt so the backlog backs off without resending.
                concurrent.futures.wait([earlier], timeout=self._timeout)
                if not earlier.done():
                    raise TimeoutError(f"Hindsight {label} from an earlier attempt is still in flight")
                in_flight.clear()
                failure = BaseException("cancelled") if earlier.cancelled() else earlier.exception()
                if failure is None:
                    if retain_async and track_ops:
                        self._track_retain_ops(earlier.result(), bank_id)
                    logger.debug("Hindsight %s landed after its timeout; not resending", label)
                    return
                logger.debug("Hindsight %s earlier attempt failed; sending again: %s", label, failure)
            item = self._build_retain_kwargs(content, context=retain_context, metadata=metadata,
                                             tags=tags, update_mode=update_mode)
            logger.debug("Hindsight %s: bank=%s, doc=%s, mode=%s, async=%s, content_len=%d, num_turns=%d",
                         label, bank_id, document_id, update_mode, retain_async, len(content), len(turns))
            resp = self._retain_batch(item, bank_id=bank_id, document_id=document_id, retain_async=retain_async,
                                      keep_pending=in_flight.append, request_id=request_id)
            # Async retains are only *accepted* here; track the op id(s) so the
            # next-turn prefetch can wait for true server-side completion.
            if retain_async and track_ops:
                self._track_retain_ops(resp, bank_id)
            logger.debug("Hindsight %s succeeded", label)

        return _job

    def sync_turn(self, user_content: str, assistant_content: str, *, session_id: str = "",
                  display_kind: Optional[str] = None, platform: Optional[str] = None) -> None:
        """Enqueue a retain for the current turn (non-blocking; writer thread). Dropped
        once shutdown() fired so post-exit retains never reach aiohttp during teardown."""
        if self._cron_skipped:
            logger.debug("sync_turn: skipped (cron context)")
            return
        why = ("provider disabled" if self._mode == "disabled" else "auto_retain disabled" if not self._auto_retain
               else "shutting down" if self._shutting_down.is_set() else None)
        if why:
            logger.debug("sync_turn: skipped (%s)", why)
            return
        if session_id:
            self._session_id = str(session_id).strip()

        messages = self._build_turn_messages(user_content, assistant_content,
                                             display_kind=display_kind, platform=platform)
        if not messages:
            logger.debug("sync_turn: skipped (no durable messages after retain filtering)")
            return
        self._session_turns.append(json.dumps(messages, ensure_ascii=False))
        self._turn_counter = self._turn_index = self._turn_counter + 1
        if remainder := self._turn_counter % self._retain_every_n_turns:
            logger.debug("sync_turn: buffered turn %d (will retain at turn %d)",
                         self._turn_counter, self._turn_counter + (self._retain_every_n_turns - remainder))
            return

        document_id, update_mode = self._resolve_retain_target(self._document_id)
        # Append-capable APIs get only the delta since the last retain; legacy /
        # overwrite APIs need the whole session because each retain replaces the document.
        start = self._last_retained_turn_count if update_mode == "append" else 0
        turns_to_retain = self._session_turns[start:]
        if not turns_to_retain:
            logger.debug("sync_turn: skipped append retain; no new turns since last retain")
            return
        logger.debug("sync_turn: retaining %d/%d turns, payload %d chars",
                     len(turns_to_retain), len(self._session_turns), sum(len(t) for t in turns_to_retain))

        job = self._make_turn_retain_job(turns_to_retain, document_id=document_id,
                                         update_mode=update_mode, label="retain")
        # Indicator fires only past every skip/buffer gate: solely on turns that persist.
        # Model-independent status line; no-op without retain_indicator/status channel.
        if self._retain_indicator and self._status_callback is not None:
            try:
                self._status_callback(f"{_HINDSIGHT_GLYPH} Hindsight — saving to memory…")
            except Exception:
                logger.debug("Retain indicator emit failed (non-fatal)", exc_info=True)
        self._enqueue_retain(job)
        # Advance the watermark only after the delta is queued so a later retain
        # doesn't re-ship turns already handed to the writer.
        if update_mode == "append":
            # The job above holds its own copy, and append retains (here and flush-on-switch) only
            # ever read the un-retained tail — so drop shipped turns instead of pinning every turn
            # of a never-ending session (#62950). Overwrite mode resends the whole session and
            # must keep them all.
            self._session_turns.clear()
            self._last_retained_turn_count = 0

    def _privacy_changed(self) -> None:
        # Recall queued or buffered under the other privacy state never crosses the boundary.
        self.discard_prefetch()
        if not getattr(self, "_read_only", False):
            return
        # Entering private: buffered public turns are public work. Queue the unsent tail now,
        # on the public route, instead of holding it in a buffer the interval cannot flush.
        if (not self._shutting_down.is_set() and not self._cron_skipped and self._auto_retain
                and self._session_turns and self._turn_counter % self._retain_every_n_turns):
            document_id, update_mode = self._resolve_retain_target(self._document_id)
            start = self._last_retained_turn_count if update_mode == "append" else 0
            turns = list(self._session_turns[start:])
            if turns:
                with _public_route():
                    job = self._make_turn_retain_job(turns, document_id=document_id,
                                                     update_mode=update_mode, label="flush-on-private")
                self._enqueue_retain(job, public=True)
                if update_mode == "append":
                    self._session_turns.clear()
                    self._last_retained_turn_count = 0

    def _enqueue_retain(self, job: Callable[[], None], *, public: bool = False) -> None:
        """Hand *job* to the (lazily started) writer and arm the atexit drain.

        Only public work is queued, and it keeps the public route when it runs or retries
        after a privacy boundary. ``public`` is for the boundary's own flush of public turns.
        """
        if self.read_only and not public:
            return
        original_job = job
        def guarded_job():
            with _public_route():
                original_job()
        self._ensure_writer()
        self._register_atexit()
        self._retain_queue.put(ctx_bound(guarded_job))

    # -- tools -------------------------------------------------------------------

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        if self._memory_mode == "context" or self._mode == "disabled":
            return []
        if self._cron_skipped:
            return [RECALL_SCHEMA, REFLECT_SCHEMA]
        return [RETAIN_SCHEMA, RECALL_SCHEMA, REFLECT_SCHEMA]

    def _tool_retain(self, args: dict) -> str:
        if self.read_only:
            return tool_error("Memory writes are disabled in incognito mode.")
        content, context = args["content"], args.get("context")
        item = self._build_retain_kwargs(content, context=context, tags=args.get("tags"),
                                         occurred_at=args.get("occurred_at"))
        logger.debug("Tool hindsight_retain: bank=%s, content_len=%d, context=%s",
                     self._bank_id, len(content), context)
        self._retain_batch(item, bank_id=self._bank_id)
        logger.debug("Tool hindsight_retain: success")
        return json.dumps({"result": "Memory stored successfully."})

    def _tool_recall(self, args: dict) -> str:
        query = args["query"]
        logger.debug("Tool hindsight_recall: bank=%s, query_len=%d, budget=%s",
                     self._bank_id, len(query), self._budget)
        response = self._recall_response(query) if self.read_only else None
        results = (response.results or []) if response is not None else self._recall(query)
        logger.debug("Tool hindsight_recall: %d results", len(results))
        text = "\n".join(f"{i}. {r.text}" for i, r in enumerate(results, 1)) or "No relevant memories found."
        return self._private_tool_result(response, text)

    def _tool_reflect(self, args: dict) -> str:
        query = args["query"]
        logger.debug("Tool hindsight_reflect: bank=%s, query_len=%d, budget=%s",
                     self._bank_id, len(query), self._budget)
        response = self._reflect_response(query) if self.read_only else None
        text = (response.text if response is not None else self._reflect(query)) or ""
        logger.debug("Tool hindsight_reflect: response_len=%d", len(text))
        return self._private_tool_result(response, text or "No relevant memories found.")

    def _private_tool_result(self, response, text: str) -> str:
        if response is None:
            return json.dumps({"result": text})
        from .private_reads import PrivateReadError, PrivateReadResponse
        if not isinstance(response, PrivateReadResponse):
            raise PrivateReadError("Private Hindsight read was not acknowledged.")
        return response.tool_result(text)

    # tool name -> (required arg, handler, user-facing failure prefix, timeout caveat)
    # A timeout stops the client's wait, not the request (see _run_sync), so a write
    # that timed out may still land and its message must not claim it failed.
    _TOOL_HANDLERS = {
        "hindsight_retain": ("content", _tool_retain, "Failed to store memory",
                             " (the write may still finish on the server)"),
        "hindsight_recall": ("query", _tool_recall, "Failed to search memory", ""),
        "hindsight_reflect": ("query", _tool_reflect, "Failed to reflect", ""),
    }

    def _tool_failure_reason(self, exc: Exception, timeout_caveat: str) -> str:
        """Readable reason for a failed tool call. A bare ``TimeoutError()`` from the
        client wait, or any other exception without a message, would otherwise
        render as an empty reason."""
        detail = str(exc).strip()
        if isinstance(exc, TimeoutError):
            if detail:
                # Raised by the client itself (e.g. a socket timeout), not by our wait: keep its own words.
                return f"timed out waiting for Hindsight: {detail}{timeout_caveat}"
            # A bare TimeoutError is _run_sync's wait expiring at the configured limit.
            limit = self._timeout if self._timeout is not None else _DEFAULT_TIMEOUT
            return f"timed out after {limit:g}s waiting for Hindsight{timeout_caveat}"
        return detail or type(exc).__name__

    def handle_tool_call(self, tool_name: str, args: dict, **kwargs) -> str:
        if self._mode == "disabled":
            return tool_error("Hindsight is disabled (local runtime unavailable).")
        if self.read_only and tool_name == "hindsight_retain":
            return tool_error("Memory writes are disabled in incognito mode.")
        if self._cron_skipped and tool_name == "hindsight_retain":
            return tool_error("Hindsight retain is disabled in cron context.")
        if tool_name not in self._TOOL_HANDLERS:
            return tool_error(f"Unknown tool: {tool_name}")
        required, handler, failure, timeout_caveat = self._TOOL_HANDLERS[tool_name]
        if not args.get(required, ""):
            return tool_error(f"Missing required parameter: {required}")
        try:
            # Every handler returns the native JSON tool envelope. A private read
            # already carries its dispatch-bound proof and must not be wrapped again.
            return handler(self, args)
        except Exception as e:
            reason = self._tool_failure_reason(e, timeout_caveat)
            logger.warning("%s failed: %s", tool_name, reason, exc_info=True)
            return tool_error(f"{failure}: {reason}")

    # -- session lifecycle -------------------------------------------------------

    def on_session_switch(self, new_session_id: str, *, parent_session_id: str = "",
                          reset: bool = False, **kwargs) -> None:
        """Rotate per-session state (/resume, /branch, /reset, /new, compression) so
        writes don't land in the previous session's document. Always: flush buffered
        turns under the OLD ids first (``retain_every_n_turns > 1`` would silently
        lose them), join the in-flight prefetch and drop its result (no stale recall
        for the new session), then set ``_session_id``, mint a fresh ``_document_id``
        and clear the batch buffers. ``reset`` is accepted but unneeded: buffer
        clearing is correct for every switch.

        Without this hook, initialize()-cached state (``_session_id``, ``_document_id``, ``_session_turns``,
        ``_turn_counter``) would keep pointing at the previous session and writes would land in the wrong
        document. See hermes-agent#6672.
        Always update ``_session_id`` so metadata and tags on subsequent retains reflect the active session.
        Always clear the accumulated batch buffers (``_session_turns``, ``_turn_counter``, ``_turn_index``)
        — even for /resume and /branch, the new session's batching must start from zero so an in-flight
        retain doesn't flush under the wrong ``_document_id``. See #1303.
        """
        new_id = str(new_session_id or "").strip()
        if not new_id:
            return

        # 1. Flush buffered turns under the OLD identifiers, resolved BEFORE the
        # rotation (legacy: per-process unique; >=0.5.0: session-scoped + append).
        if self._session_turns and not self._cron_skipped:
            old_document_id, old_update_mode = self._resolve_retain_target(self._document_id)
            job = self._make_turn_retain_job(list(self._session_turns), document_id=old_document_id,
                                             update_mode=old_update_mode, label="flush-on-switch",
                                             track_ops=False)

            # Same writer queue as sync_turn: FIFO behind queued old-session retains,
            # no two threads racing aretain_batch on one document, shutdown drain intact.
            # Failures propagate to the writer, which keeps and retries the job.
            if not self._shutting_down.is_set():
                self._enqueue_retain(job)

        # 2. Drain the old session's in-flight prefetch and drop its result.
        self._join_prefetch(3.0)
        self.discard_prefetch()

        # 3. Rotate to the new session.
        # An explicit empty parent on a real switch clears the old lineage (an unrelated resumed
        # session must not inherit the previous branch's parent). A rewind keeps the same session,
        # and its caller passes no parent, so the existing lineage stays.
        # In-place compaction reports the session as its own parent. Treat that as "no new
        # parent": a self-parent tag would appear and vanish across compactions and restarts,
        # and Hindsight re-consolidates a whole document whenever its tag set changes.
        new_parent = _lineage_parent(new_id, parent_session_id)
        if new_parent or (new_id != self._session_id and not kwargs.get("rewound")):
            self._parent_session_id = new_parent
        self._session_id, self._document_id = new_id, _mint_document_id(new_id)
        if self._bank_id_template:
            cfg = self._config or {}
            banks = cfg_get(cfg, "banks", "hermes", default={})
            self._bank_id = _resolve_bank_id_template(
                self._bank_id_template,
                fallback=cfg.get("bank_id") or banks.get("bankId", "hermes"),
                profile=self._agent_identity, workspace=self._agent_workspace,
                platform=self._platform, user=self._user_id, session=new_id,
            )
        self._session_turns = []
        self._turn_counter = self._turn_index = self._last_retained_turn_count = 0
        logger.debug("Hindsight on_session_switch: new_session=%s parent=%s reset=%s doc=%s",
                     self._session_id, self._parent_session_id, reset, self._document_id)

    def _close_client(self) -> None:
        client = self._client
        assert client is not None
        deadline = time.monotonic() + _CLIENT_CLOSE_TIMEOUT_S
        def cancel_close(future):
            future.cancel()
            logger.warning("Hindsight client close exceeded %.2fs cap; cancelled pending close", _CLIENT_CLOSE_TIMEOUT_S)
        if self._mode != "local_embedded":
            _run_sync(client.aclose(), timeout=_CLIENT_CLOSE_TIMEOUT_S, keep_pending=cancel_close)
            return
        # HindsightEmbedded.close() closes its sync client from this thread ("attached
        # to a different loop" before aiohttp releases the session): aclose the inner
        # client on the shared loop first, then let the wrapper clean up bookkeeping.
        inner_client = getattr(client, "_client", None)
        if inner_client is not None and hasattr(inner_client, "aclose"):
            _run_sync(inner_client.aclose(), timeout=max(0, deadline - time.monotonic()), keep_pending=cancel_close)
            with contextlib.suppress(Exception):
                client._client = None
        # A few embedded SDK versions also do synchronous wrapper cleanup.
        # Keep that bookkeeping inside the same close cap, not a fresh request timeout.
        def close_wrapper():
            try:
                client.close()
            except RuntimeError:
                pass  # The SDK may report its already-closed inner event loop.
            except Exception as exc:
                logger.warning("Hindsight embedded wrapper close failed: %s", exc)
        closer = spawn_context_thread(close_wrapper, name="hindsight-close")
        closer.start()
        closer.join(timeout=max(0, deadline - time.monotonic()))
        if closer.is_alive():
            logger.warning("Hindsight embedded wrapper close exceeded %.2fs cap", _CLIENT_CLOSE_TIMEOUT_S)

    def shutdown(self) -> None:
        logger.debug("Hindsight shutdown: stopping writer + waiting for background threads")
        # Flush a partial batch while jobs can still enter the FIFO writer queue.
        # Append-mode buffers contain only unsent turns; legacy mode keeps the
        # entire session, so only a non-boundary tail needs another write.
        if (not self._shutting_down.is_set() and not self._cron_skipped and self._auto_retain
                and self._session_turns and self._turn_counter % self._retain_every_n_turns):
            document_id, update_mode = self._resolve_retain_target(self._document_id)
            self._enqueue_retain(self._make_turn_retain_job(
                list(self._session_turns), document_id=document_id,
                update_mode=update_mode, label="flush-on-shutdown", track_ops=False,
            ))
        # Stop accepting retain jobs so late sync_turn() calls are dropped.
        self._shutting_down.set()
        self.discard_prefetch()
        # The writer finishes in-flight work then exits on the sentinel; the
        # bounded join keeps shutdown predictable even if the daemon is wedged.
        if (writer := self._writer_thread) is not None and writer.is_alive():
            self._retain_queue.put(_WRITER_SENTINEL)
            writer.join(timeout=10.0)
            if writer.is_alive():
                logger.warning("Hindsight writer did not stop within 10s; abandoning %d pending retain(s)",
                               self._retain_queue.qsize())
        self._join_prefetch(5.0)
        if self._client is not None:
            if any(t is not None and t.is_alive() for t in (self._writer_thread, self._prefetch_thread)):
                logger.warning("Hindsight skipped client close: background writer/prefetch is still active")
            else:
                with contextlib.suppress(Exception):
                    self._close_client()
                self._client = None
        # Drop the bound atexit callback: it strongly references this provider, so an evicted
        # gateway session (and its transcript buffers) would otherwise live until process exit.
        # A later retain re-registers through _register_atexit().
        if self._atexit_registered:
            with contextlib.suppress(Exception):
                atexit.unregister(self._atexit_shutdown)
            self._atexit_registered = False
        # The module-global loop is intentionally NOT stopped: it's shared by every
        # provider in the process (one per gateway chat session); stopping it would
        # strand siblings' aiohttp sessions ("Unclosed client session"). Daemon
        # thread, reclaimed at process exit.


# The module-global background event loop (_loop / _loop_thread) is intentionally NOT stopped here. It is
# shared across every HindsightMemoryProvider instance in the process — the plugin loader creates a new
# provider per AIAgent, and the gateway creates one AIAgent per concurrent chat session. Stopping the loop
# from one provider's shutdown() strands the aiohttp ClientSession + TCPConnector owned by every sibling
# provider on a dead loop, which surfaces as the "Unclosed client session" / "Unclosed connector" warnings
# reported in #11923. The loop runs on a daemon thread and is reclaimed on process exit; per-session cleanup
# happens via self._client.aclose() above.
def register(ctx) -> None:
    """Register Hindsight as a memory provider plugin."""
    ctx.register_memory_provider(HindsightMemoryProvider())


# ---- BEGIN PLUGIN-COMPAT (revert-scheduled; see COMPAT_MANIFEST.md) ----
# Names external plugins imported from this module before the Sep 2026 decomposition.
# Internal code MUST NOT use these (scripts/check_compat_pointers.py fails CI if it does).
# The whole block is removed by reverting the commit that added it.
from dataclasses import dataclass
import importlib
# ---- END PLUGIN-COMPAT ----
