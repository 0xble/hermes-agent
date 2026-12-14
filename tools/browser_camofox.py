"""Camofox browser backend — local anti-detection browser via REST API.

Camofox-browser (https://github.com/jo-inc/camofox-browser) is a self-hosted Node.js
server wrapping Camoufox (Firefox fork with C++ fingerprint spoofing); its REST API maps
1:1 to our browser tool interface (accessibility snapshots with element refs, click/type/
scroll by ref, screenshots). Setup: ``npm start`` in a checkout or ``docker run -p 9377:9377
-e CAMOFOX_PORT=9377 jo-inc/camofox-browser``, then ``CAMOFOX_URL=http://localhost:9377`` in
``~/.hermes/.env`` (Docker: see ``CAMOFOX_REWRITE_LOOPBACK_URLS`` below).
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import functools
import inspect
import ipaddress
import json
import logging
import os
import re
import threading
import uuid
from typing import Any, Callable, Iterable, Optional
from urllib.parse import SplitResult, urlsplit, urlunsplit

import requests

from agent.secret_scope import get_secret
from hermes_cli.config import cfg_get, load_config, read_raw_config
from hermes_constants import get_hermes_home_override, hermes_home_key
from tools.browser_camofox_state import (
    get_camofox_account_aliases,
    get_camofox_account_identity,
    get_camofox_account_server,
    get_camofox_identity,
    get_camofox_server_key_env,
)
from tools.registry import tool_error

logger = logging.getLogger(__name__)

# ---- Configuration ----

_DEFAULT_TIMEOUT = 30  # fallback when config is unreadable
_NO_SESSION_ERROR = "No browser session. Call browser_navigate first."
_STALE_TAB_ERROR = "Browser tab is gone (closed by the browser server). Call browser_navigate to open a new tab."
_EVAL_CAPABILITY_ERROR = ("JavaScript evaluation is not supported by this Camofox server. "
                          "Use browser_snapshot or browser_vision to inspect page state.")
_TAB_MISSING_CODES = frozenset({"tab_destroyed", "tab_timeout", "tab_not_found", "unknown_tab",
                                "tab_gone", "page_crashed", "browser_restarted"})


def classify_camofox_http_error(exc: BaseException, *, endpoint: str = "mandatory") -> str:
    """Distinguish a destroyed tab from an optional evaluate route missing on older servers."""
    response = getattr(exc, "response", None)
    if not isinstance(exc, requests.HTTPError) or response is None:
        return "other"
    status = response.status_code
    if status == 410:
        return "stale"
    if status in (405, 501) and endpoint == "evaluate":
        return "capability"
    if status != 404:
        return "other"
    try:
        payload = response.json()
    except (ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    code = str(payload.get("code") or "").lower()
    text = " ".join(str(payload.get(key) or "") for key in ("error", "message")).lower()
    missing = (code in _TAB_MISSING_CODES or payload.get("recovery") == "create_new_tab" or
               any(token in text for token in ("tab not found", "unknown tab", "tab destroyed",
                                                "no such tab", "tab_destroyed", "page_crashed")) or
               bool(re.search(r"\btab\b.{0,80}\b(?:not found|does not exist|missing)\b", text)))
    if missing:
        return "stale"
    return "capability" if endpoint == "evaluate" else "other"


def _clear_stale_tab(session: dict[str, Any], exc: BaseException, *, endpoint: str = "mandatory") -> bool:
    if classify_camofox_http_error(exc, endpoint=endpoint) != "stale":
        return False
    tab_id = session.get("tab_id")
    if tab_id:  # the server's tab list may still show it
        with _sessions_lock:
            # Keep the stale fence until the server listing proves the tab is gone.  An
            # adopted tab has no _owned_tabs record, so dropping this binding must also
            # release the process-local OS lease (the same rule as _drop_session_locked).
            if session.get("tab_id") == tab_id:
                _stale_tab_ids.setdefault(session["user_id"], set()).add(tab_id)
                session["tab_id"] = None
                session.get("tab_ids", set()).discard(tab_id)
                # Stale errors detach ownership, but crashes/restarts can leave the tab
                # listed. Keep durable quarantine until listing absence or successful DELETE.
                for key, record in list(_owned_tabs.items()):
                    if (key[0] == hermes_home_key() and key[2:] == (get_camofox_url(), tab_id)
                            and record["user_id"] == session["user_id"]):
                        _owned_tabs.pop(key, None)
                _protected_tab_owners.pop(tab_id, None)
                _release_unused_tab_lease(tab_id, session["user_id"])
    # A captured tab can go stale after the task has protected a different tab.
    if not session.get("tab_only_snapshot"):
        from agent.redact import clear_vault_date_components
        clear_vault_date_components(session.get("task_id", "default"))
    return True


def _tab_error(session: dict[str, Any], exc: BaseException, *, endpoint: str = "mandatory") -> str:
    if _clear_stale_tab(session, exc, endpoint=endpoint):
        return tool_error(_STALE_TAB_ERROR, success=False)
    if classify_camofox_http_error(exc, endpoint=endpoint) == "capability":
        return tool_error(_EVAL_CAPABILITY_ERROR, success=False)
    return tool_error(str(exc), success=False)
_vnc_url: Optional[str] = None  # cached from /health response
_vnc_url_checked = False  # only probe once per process
# Routed profiles (multiplexed gateway) each point CAMOFOX_URL at their own server, so the one-shot
# slot above would hand the launch profile's VNC address to every other profile: memo per server URL.
_vnc_url_by_camofox_url: dict[str, Optional[str]] = {}
# browser.command_timeout, resolved lazily like browser_tool; keyed by profile home because the
# multiplexed gateway serves every profile from one process.
_cached_cmd_timeout: Optional[dict[str, int]] = None
_cmd_timeout_resolved = False


def _get_command_timeout() -> int:
    """``browser.command_timeout`` (floor 5s, default 30s), cached per profile home after first read."""
    global _cached_cmd_timeout, _cmd_timeout_resolved
    home = hermes_home_key()
    if _cached_cmd_timeout is None:
        _cached_cmd_timeout = {}
    if _cmd_timeout_resolved and home in _cached_cmd_timeout:
        return _cached_cmd_timeout[home]
    timeout = _DEFAULT_TIMEOUT
    try:
        val = cfg_get(read_raw_config(), "browser", "command_timeout")
        if val is not None:
            timeout = max(int(val), 5)
    except Exception as exc:
        logger.debug("Could not read browser.command_timeout: %s", exc)
    _cached_cmd_timeout[home] = timeout
    _cmd_timeout_resolved = True
    return timeout


def _auth_headers(server: Optional[str] = None) -> dict[str, str]:
    """Bearer header for ``server`` (default: the active one). A dedicated server uses only its
    own key and never the default ``CAMOFOX_API_KEY``, so a key cannot cross servers."""
    url = get_camofox_url() if server is None else server
    key_env = get_camofox_server_key_env(url)
    if url != get_default_camofox_url() and key_env is None:
        raise ValueError("Camofox server no longer has a dedicated key configuration")
    if url == get_default_camofox_url() and key_env is not None:
        raise ValueError("A dedicated Camofox server cannot share the default server URL")
    key_env = key_env or "CAMOFOX_API_KEY"
    key = (get_secret(key_env, "") or "").strip()
    return {"Authorization": f"Bearer {key}"} if key else {}


# Server the current call is pinned to. Unset means the default ``CAMOFOX_URL``. A task bound to a
# dedicated server (``browser.camofox.servers``) pins every request, tab key, lease and cleanup
# to that URL for the whole call, so nothing can fall back to the default server.
_active_server: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("camofox_active_server", default=None)


def get_default_camofox_url() -> str:
    return (get_secret("CAMOFOX_URL", "") or "").rstrip("/")


def get_camofox_url() -> str:
    """Return the Camofox server URL this call is pinned to, else the default URL (or "")."""
    return _active_server.get() or get_default_camofox_url()


def _pinned_server(task_id: Optional[str]) -> Optional[str]:
    with _sessions_lock:
        session = _sessions.get(task_id or "default")
        return session.get("server") if session else None


@contextlib.contextmanager
def _on_server(server: Optional[str]):
    """Pin the call to ``server`` (``None`` is the default server)."""
    token = _active_server.set(server)
    try:
        yield
    finally:
        _active_server.reset(token)


def task_server(task_id: Optional[str]):
    """Pin the call to the server the task's session was bound to at selection."""
    return _on_server(_pinned_server(task_id))


def task_pinned(func: Callable) -> Callable:
    """Run a public task-scoped entry point on the server its task is bound to. An explicit
    ``account`` selects that account's dedicated server (or the default server); an existing
    binding is never re-routed."""
    sig = inspect.signature(func)

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any):
        bound = sig.bind_partial(*args, **kwargs).arguments
        task_id, account = bound.get("task_id"), bound.get("account")
        server = _pinned_server(task_id)
        if account is not None:
            try:
                dedicated = get_camofox_account_server(_resolve_account(account))
            except ValueError as exc:
                return tool_error(str(exc), success=False)
            server = dedicated["url"] if dedicated else None
        token = _active_server.set(server)
        try:
            return func(*args, **kwargs)
        finally:
            _active_server.reset(token)
    return wrapper


def _config_cdp_url() -> str:
    """Persistent ``browser.cdp_url`` from config.yaml, or "" (read here, not via
    ``browser_tool_cdp._get_cdp_override`` — circular import)."""
    try:
        from hermes_cli.config import read_raw_config  # late-bound: tests patch the source module
        browser_cfg = read_raw_config().get("browser", {})
        if isinstance(browser_cfg, dict):
            return str(browser_cfg.get("cdp_url", "") or "").strip()
    except Exception:
        pass
    return ""


def is_camofox_mode() -> bool:
    """True when the Camofox backend is selected and no CDP override is active.

    Selection is ``browser.cloud_provider: camofox``; ``CAMOFOX_URL`` is only the address
    and never overrides a different stored selection (legacy: with no selection ever
    written, a set ``CAMOFOX_URL`` still activates Camofox). A CDP override (``BROWSER_CDP_URL``
    env or ``browser.cdp_url``, same precedence as ``browser_tool_cdp._get_cdp_override()``) wins.
    """
    from tools.browser_tool_cdp import env_cdp_url, live_cdp_override
    if live_cdp_override() or env_cdp_url() or _config_cdp_url():
        return False
    try:
        from tools.tool_backend_helpers import read_selection
        selected = read_selection("browser")
    except Exception:  # pragma: no cover — helpers are in-repo
        selected = None
    if selected is not None:
        return selected == "camofox"
    return bool(get_camofox_url())


def _vnc_url_from_health(url: str, resp: Any) -> Optional[str]:
    try:
        vnc_port = resp.json().get("vncPort")
        if isinstance(vnc_port, int) and 1 <= vnc_port <= 65535:
            return f"http://{urlsplit(url).hostname or 'localhost'}:{vnc_port}"
    except (ValueError, KeyError):
        pass
    return None


def _vnc_cached_per_server(url: str) -> bool:
    """A dedicated server, or any server under a profile override, caches its own VNC URL."""
    return get_hermes_home_override() is not None or url != get_default_camofox_url()


def check_camofox_available() -> bool:
    """Verify the Camofox server is reachable (and cache its VNC URL once per server).

    A dedicated server's health probe never follows a redirect, so another host's
    ``vncPort`` cannot be trusted for it."""
    global _vnc_url, _vnc_url_checked
    url = get_camofox_url()
    if not url:
        return False
    dedicated = url != get_default_camofox_url()
    try:
        resp = requests.get(f"{url}/health", timeout=5, allow_redirects=not dedicated)
    except Exception:
        return False
    if resp.status_code == 200:
        if _vnc_cached_per_server(url):
            if url not in _vnc_url_by_camofox_url:
                _vnc_url_by_camofox_url[url] = _vnc_url_from_health(url, resp)
        elif not _vnc_url_checked:
            _vnc_url = _vnc_url_from_health(url, resp) or _vnc_url
            _vnc_url_checked = True
    return resp.status_code == 200


def get_vnc_url() -> Optional[str]:
    """Return the VNC URL if the Camofox server exposes one, or None."""
    url = get_camofox_url()
    if _vnc_cached_per_server(url):
        if url not in _vnc_url_by_camofox_url:
            check_camofox_available()
        return _vnc_url_by_camofox_url.get(url)
    if not _vnc_url_checked:
        check_camofox_available()
    return _vnc_url


def _get_camofox_config() -> dict[str, Any]:
    """Return the ``browser.camofox`` config block, or an empty dict."""
    try:
        camofox_cfg = load_config().get("browser", {}).get("camofox", {})
    except Exception as exc:
        logger.warning("camofox config check failed, defaulting to disabled: %s", exc)
        return {}
    return camofox_cfg if isinstance(camofox_cfg, dict) else {}


def _managed_persistence_enabled(camofox_cfg: Optional[dict[str, Any]] = None) -> bool:
    """``browser.camofox.managed_persistence``: stable profile-scoped userId vs random per session."""
    return bool((_get_camofox_config() if camofox_cfg is None else camofox_cfg).get("managed_persistence"))


def _env_or_cfg(env_name: str, camofox_cfg: dict[str, Any], cfg_key: str, *, secret: bool = False) -> str:
    """Env/secret-scope value first, then the ``browser.camofox`` config key, else ""."""
    raw = get_secret(env_name, "") if secret else os.getenv(env_name, "")
    return (raw or "").strip() or str(camofox_cfg.get(cfg_key) or "").strip()


def _camofox_identity_override(task_id: Optional[str], camofox_cfg: dict[str, Any]) -> Optional[dict[str, str]]:
    """Externally configured identity (integrations owning the visible Camofox browser
    share a user ID so Hermes uses the same profile), or None."""
    user_id = _env_or_cfg("CAMOFOX_USER_ID", camofox_cfg, "user_id", secret=True)
    if not user_id:
        return None
    session_key = _env_or_cfg("CAMOFOX_SESSION_KEY", camofox_cfg, "session_key", secret=True)
    return {"user_id": user_id, "session_key": session_key or f"task_{(task_id or 'default')[:16]}"}


def _flag(env_name: str, camofox_cfg: dict[str, Any], cfg_key: str) -> bool:
    """Boolean toggle: env var wins when set to a valid value, else config key."""
    raw = os.getenv(env_name, "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw:
        logger.debug("Ignoring invalid boolean env %s=%r", env_name, raw)
    return bool(camofox_cfg.get(cfg_key))


def _is_loopback_hostname(hostname: Optional[str]) -> bool:
    if not hostname:
        return False
    host = hostname.strip().strip("[]").lower()
    if host in {"localhost", "localhost.localdomain"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _rewrite_loopback_url_for_camofox(url: str) -> tuple[str, Optional[dict[str, str]]]:
    """Rewrite loopback page URLs for Docker-hosted Camofox, if configured.

    ``CAMOFOX_URL`` may point at a host-published Docker port, but page URLs are opened by
    the browser *inside* the container, where loopback is the container, not the host.
    Opt-in (``CAMOFOX_REWRITE_LOOPBACK_URLS`` / config) because non-Docker installs run the
    browser on the host. Returns ``(rewritten_url, metadata)``; ``metadata`` is present only
    when a rewrite happened so the tool result can disclose the change to the model.
    """
    camofox_cfg = _get_camofox_config()
    if not _flag("CAMOFOX_REWRITE_LOOPBACK_URLS", camofox_cfg, "rewrite_loopback_urls"):
        return url, None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url, None
    alias = _env_or_cfg("CAMOFOX_LOOPBACK_HOST_ALIAS", camofox_cfg, "loopback_host_alias") or "host.docker.internal"
    if parsed.scheme not in {"http", "https"} or not _is_loopback_hostname(parsed.hostname) or not alias:
        return url, None
    userinfo = (parsed.username + (f":{parsed.password}" if parsed.password else "") + "@") if parsed.username else ""
    host_part = f"[{alias}]" if ":" in alias and not alias.startswith("[") else alias
    port_part = f":{parsed.port}" if parsed.port else ""
    rewritten = urlunsplit(
        SplitResult(parsed.scheme, f"{userinfo}{host_part}{port_part}", parsed.path, parsed.query, parsed.fragment))
    return rewritten, {"from": parsed.hostname or "", "to": alias, "original_url": url, "rewritten_url": rewritten}


# ---- Session management ----
# Camofox's tab group for a shared identity's visible pages (``browser_handoff``).
SHARED_IDENTITY_GROUP = "__shared_identity__"
_sessions: dict[str, dict[str, Any]] = {}  # task_id -> {"user_id": str, "tab_id": str|None, ...}
_sessions_lock = threading.RLock()
# Cleanup epochs invalidate identity lookups that started before a task was released.
_task_release_epochs: dict[str, int] = {}
_active_identity_lookups: dict[str, int] = {}
# Only successful POST /tabs creates ownership. Bindings may be replaced or carried;
# keep the exact identity and profile separately until close is confirmed.
_owned_tabs: dict[tuple[str, str, str, str], dict[str, Any]] = {}
# Independent of the server listing: an in-flight DELETE must never become adoptable.
_closing_tabs: set[tuple[str, str, str]] = set()
# A managed tab containing a filled date must never be adopted under another task.
_protected_tab_ids: set[str] = set()
# tab_id -> the task whose live protection covers it; only that task may keep the binding.
# In memory only: after a restart no task holds protection, so every quarantined tab is refused.
_protected_tab_owners: dict[str, str] = {}
# userId -> tabs the server reported destroyed; adoption never rebinds one. Pruned to the
# server's current listing on each adoption, so it stays bounded.
_stale_tab_ids: dict[str, set[str]] = {}
# userId -> handoffs awaiting the server's shared tab; adoption leaves that group alone meanwhile.
_handoffs_in_flight: dict[str, int] = {}


def _protected_tabs_path():
    """Directory of quarantine records, one create-only file per tab: concurrent
    processes never read-modify-write a shared list, so no record can be lost."""
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "camofox_protected_tabs"


def _protected_tabs_on_disk() -> set[str] | None:
    """Persist tab quarantine across gateway restarts and processes; unreadable state
    (``None``) forbids adoption."""
    try:
        path = _protected_tabs_path()
        if not path.exists():
            return set()
        return {record.read_text(encoding="utf-8-sig") for record in path.iterdir()
                if not record.name.startswith(".")}
    except (OSError, ValueError):
        return None


def _quarantine_protected_tab(tab_id: str) -> None:
    import hashlib
    from pathlib import Path
    import tempfile
    _protected_tab_ids.add(tab_id)
    path = _protected_tabs_path()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = path / hashlib.sha256(tab_id.encode("utf-8")).hexdigest()
    fd, temp = tempfile.mkstemp(prefix=".camofox-protected-", dir=str(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(tab_id)
        os.chmod(temp, 0o600)
        os.replace(temp, record)
    finally:
        Path(temp).unlink(missing_ok=True)


def _clear_tab_protection(tab_id: str) -> None:
    """Forget quarantine only after the server confirms this tab was destroyed."""
    import hashlib
    _protected_tab_ids.discard(tab_id)
    _protected_tab_owners.pop(tab_id, None)
    try:
        (_protected_tabs_path() / hashlib.sha256(tab_id.encode("utf-8")).hexdigest()).unlink(missing_ok=True)
    except OSError as exc:
        logger.debug("Camofox destroyed-tab quarantine cleanup failed: %s", exc)


def quarantine_current_protected_tab(task_id: str) -> None:
    """Durably mark the tab before a protected fill can write into it, and detach every
    other task bound to it: their protection state is empty, so they must not read it."""
    with _sessions_lock:
        session = _sessions.get(task_id)
        if not session or not session.get("tab_id"):
            raise OSError("protected Camofox tab is unavailable")
        tab_id = session["tab_id"]
        _quarantine_protected_tab(tab_id)
        _protected_tab_owners[tab_id] = task_id
        for other_task, other in _sessions.items():
            if other_task != task_id and other.get("tab_id") == tab_id:
                other["tab_id"] = None


def _release_protected_tab_binding(task_id: str, session: dict[str, Any]) -> None:
    """Drop a binding to a protected tab this task does not own (caller holds the lock).

    Consults the persistent quarantine too: another Hermes process (CLI beside the
    gateway) may have filled the tab, and this process holds no protection for it.
    Unreadable quarantine state fails closed for every non-owner."""
    tab_id = session.get("tab_id")
    if not tab_id or _protected_tab_owners.get(tab_id) == task_id:
        return
    quarantined = _protected_tabs_on_disk()
    if quarantined is None or tab_id in (_protected_tab_ids | quarantined):
        session["tab_id"] = None



def _url_origin(url: Any) -> str:
    """Normalized ``scheme://host[:port]`` for an http(s) URL, else ``""``."""
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
        if not parsed or parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return ""
        port = parsed.port
    except ValueError:
        return ""
    default_port = {"http": 80, "https": 443}[parsed.scheme]
    return f"{parsed.scheme}://{parsed.hostname.lower()}" + (f":{port}" if port and port != default_port else "")


def _adopt_existing_tab(session: dict[str, Any], target_url: Optional[str] = None) -> dict[str, Any]:
    """Bind an unbound managed session to a safe existing tab of its userId instead of opening one.

    Gateway restarts and session changes empty Hermes's bindings while Camofox keeps the tabs,
    including the one a user logged into after ``browser_handoff``. Eligible tabs are not
    protected or quarantined, not reported stale, and not bound to another task in this process
    (``GET /tabs`` exposes no lock state, so a binding held by a live task is the busy signal).
    Preference: ``target_url``'s origin, then the shared identity group, then this task's own
    tab group; newest first (the server lists tabs oldest-first). Any other tab belongs to
    another task and is left alone, except for an external identity that opted into adoption
    (``adopt_existing_tab``), which may take any eligible tab. Selection and binding happen under the sessions lock so two
    tasks cannot adopt the same tab."""
    if session.get("tab_id") or not session.get("adopt_existing_tab") or not get_camofox_url():
        return session
    try:
        tabs = _get("/tabs", params=_user_params(session), timeout=5).get("tabs", [])
    except Exception as exc:
        logger.debug("Camofox tab adoption failed for %s: %s", session.get("user_id"), exc)
        return session
    quarantined = _protected_tabs_on_disk()
    if quarantined is None or not isinstance(tabs, list):
        return session  # fail closed if persistent quarantine cannot be read
    target_origin = _url_origin(target_url)
    task_id = session.get("task_id", "default")
    with _sessions_lock:
        if session.get("tab_id") or _sessions.get(task_id, session) is not session:
            return session  # bound meanwhile, or replaced (account switch / release)
        listed = {tab.get("tabId") for tab in tabs if isinstance(tab, dict)}
        previous_stale = _stale_tab_ids.pop(session["user_id"], set())
        for tab_id in previous_stale - listed:
            _clear_tab_protection(tab_id)
        stale = previous_stale & listed
        if stale:
            _stale_tab_ids[session["user_id"]] = stale
        refused = _protected_tab_ids | quarantined | stale | {
            tab for key, other in _sessions.items() if key != task_id for tab in _session_tab_ids(other)}
        refused |= {key[3] for key, record in _owned_tabs.items()
                    if key[1] != task_id and key[2] == get_camofox_url()
                    and record["user_id"] == session["user_id"] and not record.get("kept")}
        refused |= {tab_id for server, user_id, tab_id in _closing_tabs
                    if server == get_camofox_url() and user_id == session["user_id"]}
        handoff_pending = _handoffs_in_flight.get(session["user_id"], 0) > 0
        ranked = []
        for index, tab in enumerate(tabs):
            tab_id = tab.get("tabId") if isinstance(tab, dict) else None
            if not isinstance(tab_id, str) or not tab_id or tab_id in refused:
                continue
            if handoff_pending and tab.get("listItemId") == SHARED_IDENTITY_GROUP:
                continue  # the handoff in progress is about to bind it
            rank = (bool(target_origin) and _url_origin(tab.get("url")) == target_origin,
                    tab.get("listItemId") == SHARED_IDENTITY_GROUP,
                    tab.get("listItemId") == session.get("session_key"),
                    bool(session.get("adopt_any")))
            if any(rank):
                ranked.append((rank, index, tab_id))
        from tools import browser_camofox_leases as leases
        for _rank, _index, tab_id in sorted(ranked, reverse=True):
            if leases.claim(get_camofox_url(), session["user_id"], tab_id):
                session["tab_id"] = tab_id
                session.pop("fresh", None)
                logger.debug("Adopted existing Camofox tab %s for %s", tab_id, session.get("user_id"))
                break
    return session


def _resolve_account(account: Optional[str]) -> Optional[str]:
    """Validate the model-facing account alias without exposing Camofox IDs."""
    if account is None:
        return None
    alias = str(account).strip().lower()
    allowed = get_camofox_account_aliases()
    if alias not in allowed:
        raise ValueError(
            f"Unknown Camofox account {account!r}; choose one of: {', '.join(allowed)}"
        )
    return alias


def get_session_account(task_id: Optional[str]) -> Optional[str]:
    """The named account the task's Camofox session is bound to, or None (default/unbound)."""
    with _sessions_lock:
        session = _sessions.get(task_id or "default")
        return session.get("account") if session else None


def _owned_tab_key(task_id: Optional[str], tab_id: str) -> tuple[str, str, str, str]:
    """Key ownership by served profile, task lineage, and exact server tab id."""
    return (hermes_home_key(), task_id or "default", get_camofox_url(), tab_id)


def _record_owned_tab(session: dict[str, Any], tab_id: Optional[str]) -> None:
    if not isinstance(tab_id, str) or not tab_id:
        return
    with _sessions_lock:
        _owned_tabs[_owned_tab_key(session.get("task_id"), tab_id)] = {
            "user_id": session["user_id"], "session_key": session.get("session_key"),
            "kept": False,
        }


def keep_task_tabs(task_id: Optional[str], keep: bool = True) -> int:
    """Keep or release cleanup protection for tabs created by a task.

    This is intentionally exact-task and exact-tab state: adopted, shared, and unknown tabs
    cannot become owned merely because they are visible in the same Camofox identity.
    """
    task = task_id or "default"
    changed = 0
    with _sessions_lock:
        for (profile, owner, _server, _tab_id), record in _owned_tabs.items():
            if profile == hermes_home_key() and owner == task and record.get("kept") != keep:
                record["kept"] = keep
                changed += 1
    return changed


def _delete_owned_tabs(task_id: Optional[str]) -> None:
    """Close disposable owned tabs without holding the binding lock over HTTP I/O.

    Candidates are fenced under ``_sessions_lock`` before DELETE: ownership is removed and
    the tab is marked stale so another task cannot adopt it while the server call is in flight.
    A failed DELETE restores the ownership record and binding for the next cleanup attempt.
    """
    from tools import browser_camofox_leases as leases
    task = task_id or "default"
    candidates = []
    from agent.redact import has_vault_scoped_components
    with _sessions_lock:
        protected = _protected_tabs_on_disk()
        if protected is None:
            return
        # Quarantine forbids adoption, not destruction by the exact creator. Only a live
        # task's protection keeps an owned tab open; after close/drop no reader needs it.
        live_protected = {
            session["tab_id"] for owner, session in _sessions.items()
            if session.get("tab_id") and (has_vault_scoped_components(owner)
                                         or _protected_tab_owners.get(session["tab_id"]) == owner)
        }
        live_protected |= {tab_id for tab_id, owner in _protected_tab_owners.items()
                           if owner in _sessions}
        live_other_tabs = {
            tab for owner, session in _sessions.items() if owner != task
            for tab in _session_tab_ids(session)
        }
        for key, record in list(_owned_tabs.items()):
            profile, owner, server, tab_id = key
            if (profile != hermes_home_key() or owner != task or server != get_camofox_url()
                    or record.get("kept") or record.get("session_key") == SHARED_IDENTITY_GROUP
                    or record["user_id"] in _handoffs_in_flight
                    or tab_id in live_other_tabs or tab_id in live_protected
                    or not leases.claim(server, record["user_id"], tab_id)):
                continue
            stale = _stale_tab_ids.setdefault(record["user_id"], set())
            was_stale = tab_id in stale
            stale.add(tab_id)
            _closing_tabs.add((server, record["user_id"], tab_id))
            _owned_tabs.pop(key, None)
            session = _sessions.get(task)
            if session and session.get("tab_id") == tab_id:
                # A concurrent tool call may create a replacement tab, but it must not
                # continue using the tab that is fenced for deletion.
                session["tab_id"] = None
                session["closing_tab_id"] = tab_id
            candidates.append((key, dict(record), was_stale))

    for key, record, was_stale in candidates:
        _profile, owner, server, tab_id = key
        try:
            _delete(f"/tabs/{tab_id}", params={"userId": record["user_id"]}, timeout=10, server=server)
        except Exception as exc:
            with _sessions_lock:
                _owned_tabs.setdefault(key, record)
                _closing_tabs.discard((server, record["user_id"], tab_id))
                stale = _stale_tab_ids.setdefault(record["user_id"], set())
                if not was_stale:
                    stale.discard(tab_id)
                session = _sessions.get(owner)
                if session and session.get("closing_tab_id") == tab_id:
                    if session.get("tab_id") is None:
                        session["tab_id"] = tab_id
                    session.pop("closing_tab_id", None)
            logger.warning("Camofox owned tab close failed for %s; retaining ownership: %s", tab_id, exc)
            continue

        with _sessions_lock:
            _closing_tabs.discard((server, record["user_id"], tab_id))
            # Keep the post-delete stale fence even if a concurrent GET pruned it.
            _stale_tab_ids.setdefault(record["user_id"], set()).add(tab_id)
            session = _sessions.get(owner)
            if session and session.get("closing_tab_id") == tab_id:
                session.pop("closing_tab_id", None)
                if session.get("tab_id") is None:
                    session["carried"] = True
            if session:
                session.get("tab_ids", set()).discard(tab_id)
            _clear_tab_protection(tab_id)
            leases.release(server, record["user_id"], tab_id)


def _refuse_account_switch(session: dict[str, Any], account: Optional[str]) -> None:
    """The account is fixed within a turn. A binding carried over from an earlier turn, or an
    empty one from a read-only preflight, yields to the requested account."""
    bound_account = session.get("account")
    if (account is not None and bound_account != account and not session.get("carried")
            and (session.get("tab_id") or bound_account is not None)):
        raise ValueError(
            f"Camofox account is already bound to {bound_account or 'the default identity'} "
            f"for this task; cannot switch to {account!r}. Start a new task instead."
        )


def _get_session(task_id: Optional[str], account: Optional[str] = None) -> dict[str, Any]:
    """Get or create the task's session. Identity precedence: external override
    (CAMOFOX_USER_ID / config) → profile-scoped identity when managed persistence
    is on → random ephemeral userId."""
    task_id = task_id or "default"
    account = _resolve_account(account)
    with _sessions_lock:
        prior = _sessions.get(task_id)
        release_epoch = _task_release_epochs.get(task_id, 0)
        _active_identity_lookups[task_id] = _active_identity_lookups.get(task_id, 0) + 1
        bound_account = prior.get("account") if prior is not None else None
        bound_user_id = prior.get("user_id") if prior is not None else None
    try:
        # Refuse a fixed binding's switch before any identity lookup, so the requested
        # account's server is never contacted for a task bound elsewhere.
        if prior is not None:
            _refuse_account_switch(prior, account)
        # Registry HTTP must not serialize unrelated tasks or their cleanup. Resolve before
        # dropping even a carried binding so a registry failure leaves it intact.
        identity_account = account if account is not None else bound_account
        if prior is not None and bound_account is not None and identity_account == bound_account:
            configured = get_camofox_account_server(bound_account)
            if (configured["url"] if configured else None) != prior.get("server"):
                raise ValueError(f"Camofox account {bound_account!r} server changed; start a new task")
        identity = get_camofox_account_identity(identity_account, task_id) if identity_account is not None else None
        with _sessions_lock:
            if (_sessions.get(task_id) is not prior
                    or _task_release_epochs.get(task_id, 0) != release_epoch
                    or (prior is not None and (prior.get("account") != bound_account
                                               or prior.get("user_id") != bound_user_id))):
                raise ValueError("Camofox task binding changed while resolving its identity; retry the browser operation")
            if task_id in _sessions:
                session = _sessions[task_id]
                bound_account = session.get("account")
                if account is not None and bound_account != account:
                    _refuse_account_switch(session, account)
                    if session.get("tab_id"):
                        # Release the old tab on its own server, not the target server.
                        with task_server(task_id):
                            _drop_session_locked(task_id)
                    else:
                        _sessions.pop(task_id, None)
                else:
                    if identity is not None and identity["user_id"] != session["user_id"]:
                        raise ValueError(f"Camofox account {bound_account!r} persistent mapping changed; start a new task")
                    session.pop("carried", None)
                    session.pop("carried_from", None)  # in use now: its own agent releases it
                    _release_protected_tab_binding(task_id, session)
                    return session
            camofox_cfg = _get_camofox_config()
            # Positive provenance only: external userIds and their groups may belong to another app.
            hermes_identity = identity is not None
            managed, adopt, adopt_any = True, True, False  # Hermes-derived identities own their tabs
            if identity is None:
                identity = _camofox_identity_override(task_id, camofox_cfg)
                if identity is not None:  # another app's userId: adopting its tabs stays opt-in
                    adopt = adopt_any = _flag("CAMOFOX_ADOPT_EXISTING_TAB", camofox_cfg, "adopt_existing_tab")
            if identity is None and _managed_persistence_enabled(camofox_cfg):
                identity = get_camofox_identity(task_id)
                hermes_identity = True
            if identity is None:
                identity = {"user_id": f"hermes_{uuid.uuid4().hex[:10]}", "session_key": f"task_{task_id[:16]}"}
                hermes_identity = True
                managed, adopt = False, False
            # ``fresh``: never bound in this process (new task or gateway restart), so a page action
            # may adopt its tab. A binding cleared later (stale tab, quarantine, release, another
            # task's handoff) is rebound only by navigation, never silently replaced.
            session = {"user_id": identity["user_id"], "tab_id": None, "session_key": identity["session_key"],
                       "task_id": task_id or "default", "managed": managed, "adopt_existing_tab": adopt,
                       "adopt_any": adopt_any, "hermes_identity": hermes_identity, "account": account, "fresh": True,
                       "server": get_camofox_url() if get_camofox_account_server(account) else None}
            _sessions[task_id] = session
            return session
    finally:
        with _sessions_lock:
            remaining = _active_identity_lookups.get(task_id, 0) - 1
            if remaining > 0:
                _active_identity_lookups[task_id] = remaining
            else:
                _active_identity_lookups.pop(task_id, None)
                _task_release_epochs.pop(task_id, None)


def _ensure_tab(task_id: Optional[str], url: Optional[str] = None, account: Optional[str] = None,
                *, target_url: Optional[str] = None) -> dict[str, Any]:
    """Ensure a tab exists for the session: adopt a safe existing tab of a managed identity
    (preferring ``target_url``'s origin), else create one.

    Without ``url`` the tab is created blank: Camofox only accepts http(s) URLs on
    ``POST /tabs`` (it rejects ``about:blank`` with 400 after registering the tab) and skips
    navigation when the field is absent."""
    session = _get_session(task_id, account) if account is not None else _get_session(task_id)
    if not session["tab_id"]:
        _adopt_existing_tab(session, target_url or url)
    if not session["tab_id"]:
        session.pop("fresh", None)
        body = {"userId": session["user_id"], "listItemId": session["session_key"]}
        if url:
            body["url"] = url
        data = _post("/tabs", body)
        session["tab_id"] = data.get("tabId")
        _record_owned_tab(session, session.get("tab_id"))
        from tools import browser_camofox_leases as leases
        if session["tab_id"] and not leases.claim(get_camofox_url(), session["user_id"], session["tab_id"]):
            session["tab_id"] = None
            raise RuntimeError("Camofox tab is in use by another process; navigate again after it releases the tab")
    return session


def _session_tab_ids(session: dict[str, Any]) -> set[str]:
    """Selected tabs stay reserved while their task can switch back to them."""
    return set(session.get("tab_ids", ())) | ({session["tab_id"]} if session.get("tab_id") else set())


def _release_unused_tab_lease(tab_id: Optional[str], user_id: str) -> None:
    if not tab_id:
        return
    server = get_camofox_url()
    owned = any(k[2:] == (server, tab_id) and r["user_id"] == user_id for k, r in _owned_tabs.items())
    bound = any(tab_id in _session_tab_ids(s) and s.get("user_id") == user_id for s in _sessions.values())
    closing = (server, user_id, tab_id) in _closing_tabs
    if not owned and not bound and not closing:
        from tools import browser_camofox_leases as leases
        leases.release(server, user_id, tab_id)


def _drop_session_locked(key: str) -> Optional[dict[str, Any]]:
    """Remove a session (caller holds the lock); quarantine a protected managed tab before
    dropping its scope."""
    from agent.redact import clear_vault_date_components, has_vault_scoped_components
    session = _sessions.pop(key, None)
    if session and session.get("tab_id") and has_vault_scoped_components(key):
        _quarantine_protected_tab(session["tab_id"])
    for tab_id in [t for t, owner in _protected_tab_owners.items() if owner == key]:
        del _protected_tab_owners[tab_id]
    clear_vault_date_components(key)
    if session:
        for tab_id in _session_tab_ids(session):
            _release_unused_tab_lease(tab_id, session["user_id"])
    return session


def _drop_session(task_id: Optional[str]) -> Optional[dict[str, Any]]:
    """Remove session; quarantine a protected managed tab before dropping its scope."""
    with _sessions_lock:
        return _drop_session_locked(task_id or "default")


@task_pinned
def camofox_soft_cleanup(task_id: Optional[str] = None) -> bool:
    """End-of-turn cleanup closes disposable owned tabs every turn.

    Only kept, adopted, or handoff tabs survive. Managed bindings retain their account and vault
    protection across turns; ephemeral sessions return ``False`` for dedicated-session cleanup.
    """
    camofox_cfg = _get_camofox_config()
    key = task_id or "default"
    with _sessions_lock:
        session = _sessions.get(key)
        # Named accounts are managed even when persistence is off for unnamed sessions.
        persistent = (bool(session and session.get("managed"))
                      or _managed_persistence_enabled(camofox_cfg)
                      or _camofox_identity_override(task_id, camofox_cfg))
        if not persistent:
            return False
        if session is not None and session.get("superseded"):
            _drop_session_locked(key)
        elif session is not None:
            session["carried"] = True
    _delete_owned_tabs(key)
    logger.debug("Camofox soft cleanup for task %s (managed persistence)", task_id)
    return True


def carry_task_binding(old_task_id: str, new_task_id: str, *, move: bool = False) -> None:
    """Hand a managed binding to a continuation task id.

    Compression rotates the session id that gateway and CLI turns use as their task id: the old
    entry serves the rest of the current turn, then its soft cleanup drops it. With ``move`` (a
    caller that passes no task id gets a new one each turn) the old entry is dropped now. Vault
    protection stays with the old id, so a protected tab is quarantined when the old entry goes
    and is detached from the new id."""
    if not old_task_id or not new_task_id or old_task_id == new_task_id:
        return
    from agent.redact import has_vault_scoped_components
    with _sessions_lock:
        old = _sessions.get(old_task_id)
        if old is None or not old.get("managed") or new_task_id in _sessions:
            return
        protected = bool(old.get("tab_id")) and has_vault_scoped_components(old_task_id)
        old["superseded"] = True
        # A protected tab stays with the id that holds its protection; the continuation keeps
        # only the account and rebinds by navigating.
        _sessions[new_task_id] = {**old, "task_id": new_task_id, "carried": True, "superseded": False,
                                  "carried_from": old_task_id, "tab_id": None if protected else old.get("tab_id")}
        _sessions[new_task_id]["tab_ids"] = set() if protected else set(old.get("tab_ids", ()))
        if not protected:
            for key, record in list(_owned_tabs.items()):
                if key[:2] == (hermes_home_key(), old_task_id):
                    _owned_tabs.pop(key)
                    _owned_tabs[(key[0], new_task_id, key[2], key[3])] = record
        if move:
            with _on_server(old.get("server")):
                _drop_session_locked(old_task_id)


def _release_retained_tab_ownership(task_ids: set[str]) -> None:
    """Abandon retained or failed-delete ownership after its agent has ended.

    Quarantine stays until destruction is confirmed, but dead agents must not pin OS leases.
    Live sibling bindings/ownership still hold their lease.
    """
    from tools import browser_camofox_leases as leases
    released = []
    with _sessions_lock:
        for key, record in list(_owned_tabs.items()):
            profile, owner, server, tab_id = key
            if profile == hermes_home_key() and owner in task_ids and owner not in _sessions:
                _owned_tabs.pop(key, None)
                still_bound = any(tab_id in _session_tab_ids(session) and
                                  session.get("user_id") == record["user_id"]
                                  for session in _sessions.values())
                still_owned = any(other[2:] == (server, tab_id) and
                                  value["user_id"] == record["user_id"]
                                  for other, value in _owned_tabs.items())
                if not still_bound and not still_owned:
                    released.append((server, record["user_id"], tab_id))
        for server, user_id, tab_id in released:
            leases.release(server, user_id, tab_id)


def release_task_bindings(task_ids: Iterable[str], *, close_created_tabs: bool = False) -> None:
    """Release this agent's bindings, including unused compression continuations.

    ``close_created_tabs`` closes exact POST-created ownership, including replaced bindings and
    retryable turn-cleanup failures. Kept, user/adopted and live sibling tabs survive;
    protected owned tabs close once their protection-holding session ends.
    Every agent close enables it; temporary agents with no task ownership cannot close siblings.
    """
    keys = {key or "default" for key in task_ids}
    with _sessions_lock:
        pins = {key: session.get("server") for key, session in _sessions.items()}
        # Include unused compression continuations before closing their transferred ownership.
        while carried := {key for key, session in _sessions.items()
                          if key not in keys and session.get("carried")
                          and session.get("carried_from") in keys}:
            keys |= carried
        for key in keys:
            if key in _active_identity_lookups:
                _task_release_epochs[key] = _task_release_epochs.get(key, 0) + 1
            else:
                _task_release_epochs.pop(key, None)
        for key in keys:
            with _on_server(pins.get(key)):  # release leases under the session's own server
                _drop_session_locked(key)  # quarantine before destroying tabs
    # The DELETE calls must not run while the process-wide session lock is held.
    if close_created_tabs:
        for key in keys:
            with _on_server(pins.get(key)):
                _delete_owned_tabs(key)
    # Surviving tabs (including failed DELETEs) no longer have an agent to retry cleanup.
    # Abandon ownership/leases without removing their protected-data quarantine.
    _release_retained_tab_ownership(keys)


# ---- HTTP helpers ----
def _request(method: str, path: str, timeout: Optional[int] = None, *,
             server: Optional[str] = None, pinned_headers: Optional[dict[str, str]] = None,
             **kwargs: Any) -> requests.Response:
    """Issue an authenticated request, optionally pinned to a captured server."""
    server = get_camofox_url() if server is None else server
    if not server:
        raise requests.ConnectionError("No Camofox server configured for this account")
    dedicated = server != get_default_camofox_url()
    if dedicated or pinned_headers is not None:
        kwargs["allow_redirects"] = False
    headers = _auth_headers(server) if pinned_headers is None else pinned_headers
    resp = getattr(requests, method)(f"{server}{path}", headers=headers,
                                     timeout=_get_command_timeout() if timeout is None else timeout, **kwargs)
    if dedicated and 300 <= resp.status_code < 400:
        raise requests.HTTPError("Dedicated Camofox server redirected the request", response=resp)
    resp.raise_for_status()
    return resp


def _post(path: str, body: dict, timeout: Optional[int] = None, *, allow_redirects: bool = True) -> dict:
    response = _request("post", path, timeout, json=body, allow_redirects=allow_redirects)
    if not allow_redirects and response.status_code != 200:
        raise RuntimeError("Camofox request refused")
    return response.json()


def _get(path: str, params: dict | None = None, timeout: Optional[int] = None, *, server: Optional[str] = None) -> dict:
    return _request("get", path, timeout, params=params, server=server).json()


def _get_raw(path: str, params: dict | None = None, timeout: Optional[int] = None) -> requests.Response:
    """GET and return the raw response (for binary data)."""
    return _request("get", path, timeout, params=params)


def _delete(path: str, body: dict | None = None, timeout: Optional[int] = None, *, params: dict | None = None,
            server: Optional[str] = None) -> dict:
    return _request("delete", path, timeout, json=body, params=params, server=server).json()


# ---- Tool implementations ----
def _tab_path(session: dict[str, Any], suffix: str) -> str:
    return f"/tabs/{session['tab_id']}/{suffix}"


def _user_params(session: dict[str, Any]) -> dict[str, str]:
    return {"userId": session["user_id"]}


def _snapshot_data(session: dict[str, Any]) -> dict:
    return _get(_tab_path(session, "snapshot"), params=_user_params(session))


def _parse_snapshot_images(snapshot: str) -> list[dict[str, str]]:
    """Images from an accessibility snapshot: ``img "alt" [eN]`` entries with the URL on
    the following ``/url:`` line (Camofox has no /images endpoint)."""
    images = []
    lines = snapshot.split("\n")
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith(("- img ", "img ")):
            continue
        alt_match = re.search(r'img\s+"([^"]*)"', stripped)
        url_match = re.search(r'/url:\s*(\S+)', lines[i + 1].strip()) if i + 1 < len(lines) else None
        alt, src = (alt_match.group(1) if alt_match else ""), (url_match.group(1) if url_match else "")
        if alt or src:
            images.append({"src": src, "alt": alt})
    return images


def _fetch_snapshot(session: dict[str, Any], scope: Optional[str] = None) -> tuple[str, int]:
    """``(snapshot_text, refs_count)`` truncated like the main browser tool (line boundaries,
    full tree stored to cache/web, read_file pointer appended). ``scope`` narrows the redacted
    tree to one subtree first. Lazy import: ``browser_tool`` imports this module."""
    from tools.browser_tool_snapshot import _truncate_snapshot, count_refs, scope_snapshot
    from tools.browser_tool import get_browser_snapshot_threshold
    data = _snapshot_data(session)
    from agent.redact import has_vault_scoped_components, redact_registered_vault_snapshot
    task = session.get("task_id", "default")
    origin = ""
    if has_vault_scoped_components(task):
        from tools.browser_vault_tool import _current_page_origin
        origin = _current_page_origin(task) or ""
    snapshot = redact_registered_vault_snapshot(data.get("snapshot", ""), tab=task, origin=origin)
    refs_count = data.get("refsCount", 0)
    if scope:
        snapshot = scope_snapshot(snapshot, scope)
        refs_count = count_refs(snapshot)
    threshold = get_browser_snapshot_threshold()
    if len(snapshot) > threshold:
        snapshot = _truncate_snapshot(snapshot, max_chars=threshold)
    return snapshot, refs_count


def _navigate_tab(task_id: Optional[str], browser_url: str, account: Optional[str] = None) -> tuple[dict[str, Any], dict]:
    """Navigate explicitly even for newly created/adopted tabs; retry one stale tab.

    New tabs open without a URL so the explicit navigate is the only load of the target URL
    (a create-with-URL followed by navigate would load one-time links twice)."""
    session = _get_session(task_id, account) if account is not None else _get_session(task_id)
    if not session["tab_id"]:
        session = _ensure_tab(task_id, None, account, target_url=browser_url)
    for attempt in range(2):
        try:
            data = _post(_tab_path(session, "navigate"),
                         {"userId": session["user_id"], "url": browser_url}, timeout=60)
            return session, data
        except requests.HTTPError as exc:
            if not _clear_stale_tab(session, exc):
                raise
            if attempt:
                raise RuntimeError(_STALE_TAB_ERROR) from None
            session = _ensure_tab(task_id, None, account, target_url=browser_url)
    raise RuntimeError(_STALE_TAB_ERROR)  # unreachable


@task_pinned
def camofox_handoff(account: str, task_id: Optional[str] = None, release: bool = False) -> str:
    """Open/focus a shared identity, or release it back to headless-by-default."""
    from tools.browser_camofox_handoff import http_failure_message, post_lifecycle, user_view

    try:
        session = _get_session(task_id, account)
        # Headless-to-visible restart and clean shutdown can exceed the ordinary 30s command timeout.
        lifecycle_timeout = max(_get_command_timeout(), 90)
        if release:
            from tools.browser_camofox_handoff import release_identity
            return release_identity(session, task_id, timeout=lifecycle_timeout)
        prior_tab_id = session.get("tab_id")
        user_id = session["user_id"]
        open_body = {"tabId": prior_tab_id} if prior_tab_id else {}
        detached_from_other_task = False
        protected_detached = False
        ownership_detached = False
        with _sessions_lock:
            _handoffs_in_flight[user_id] = _handoffs_in_flight.get(user_id, 0) + 1
        try:
            data = post_lifecycle(f"/browser/identities/{user_id}/open", open_body,
                                  release=False, timeout=lifecycle_timeout)
            tab_id = data.get("tabId")
            if data.get("ok") is not True or not isinstance(tab_id, str) or not tab_id:
                return tool_error("Camofox did not return a shared tab; the task's tab was not changed", success=False)
            # Handoff shows the page to the user, but a quarantined protected tab (from an
            # earlier task or before a restart) must never become this task's model-readable
            # tab: its protection state is gone, so reads and screenshots would expose it.
            # Only the task that still holds that tab's live protection may keep it.
            from agent.redact import has_vault_scoped_components
            with _sessions_lock:
                quarantined = _protected_tabs_on_disk()
                is_protected = quarantined is None or tab_id in (_protected_tab_ids | quarantined)
                owns_protection = (_protected_tab_owners.get(tab_id) == (task_id or "default")
                                   and has_vault_scoped_components(task_id or "default"))
                from tools import browser_camofox_leases as leases
                bound_to_other = any(other is not session and tab_id in _session_tab_ids(other)
                                     for other in _sessions.values())
                if bound_to_other:
                    detached_from_other_task = True
                elif is_protected and not owns_protection:
                    protected_detached = True
                    session["tab_id"] = None
                elif ((get_camofox_url(), user_id, tab_id) in _closing_tabs or
                      not leases.claim(get_camofox_url(), user_id, tab_id)):
                    ownership_detached = True
                else:
                    session["tab_id"] = tab_id
                    session.pop("fresh", None)
                # Any tab explicitly shown to the user is retained, even if the model cannot bind it.
                for key, record in _owned_tabs.items():
                    if key[2:] == (get_camofox_url(), tab_id) and record["user_id"] == user_id:
                        record["kept"] = True
                _release_unused_tab_lease(prior_tab_id, user_id)
        finally:
            with _sessions_lock:
                remaining = _handoffs_in_flight.get(user_id, 1) - 1
                if remaining > 0:
                    _handoffs_in_flight[user_id] = remaining
                else:
                    _handoffs_in_flight.pop(user_id, None)
        focused = data.get("focused") is True
        result = {"success": True, "account": session["account"], "focused": focused,
                  "tabId": tab_id}
        result.update(user_view(data))
        if detached_from_other_task:
            result["modelDetached"] = True
            result["note"] = ("The visible window is showing another task's tab. Keep working in your "
                              "own bound tab; do not use the visible window for this task.")
        elif ownership_detached:
            result["modelDetached"] = True
            result["note"] = ("The visible tab's ownership could not be confirmed. Keep working in your "
                              "own bound tab; do not use the visible window for this task.")
        elif protected_detached or session["tab_id"] is None:
            result["modelDetached"] = True
            result["note"] = ("Shown to the user only: this tab holds protected data from an earlier "
                              "session. Navigate to open a fresh tab for further browser work.")
        if prior_tab_id and prior_tab_id != tab_id and not (detached_from_other_task or ownership_detached):
            result["replacedTab"] = True
        if isinstance(data.get("restarted"), bool):
            result["restarted"] = data["restarted"]
        for field in ("url", "title", "warning"):
            if isinstance(data.get(field), str):
                result[field] = data[field]
        return json.dumps(result)
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        return tool_error(http_failure_message(status, release=release), success=False)
    except requests.RequestException:
        return tool_error("Camofox account handoff/release failed; check the server connection", success=False)
    except ValueError as exc:
        return tool_error(str(exc), success=False)


def _navigate_title(session: dict[str, Any], data: dict) -> str:
    """Return the navigation title, looking up only this task's owned account and tab."""
    response_title = data.get("title")
    if isinstance(response_title, str) and response_title:
        return response_title
    try:
        tabs = _get("/tabs", params=_user_params(session)).get("tabs", [])
        for tab in tabs if isinstance(tabs, list) else []:
            if isinstance(tab, dict) and tab.get("tabId") == session["tab_id"]:
                title = tab.get("title")
                return title if isinstance(title, str) else ""
    except Exception as exc:
        logger.debug("Camofox title lookup failed for tab %s: %s", session.get("tab_id"), exc)
    return ""


@task_pinned
def camofox_navigate(url: str, task_id: Optional[str] = None, account: Optional[str] = None) -> str:
    """Navigate to a URL via Camofox."""
    try:
        browser_url, rewrite_info = _rewrite_loopback_url_for_camofox(url)
        session, data = _navigate_tab(task_id, browser_url, account)
        result = {"success": True, "url": data.get("url", browser_url), "title": _navigate_title(session, data)}
        if session.get("account") is not None:
            result["account"] = session["account"]
        if rewrite_info:
            result["requested_url"], result["url_rewrite"] = url, rewrite_info
            result["warning"] = ("Rewrote loopback URL for Docker-hosted Camofox: "
                                 f"{rewrite_info['from']} -> {rewrite_info['to']}")
        vnc = get_vnc_url()
        if vnc:
            result["vnc_url"] = vnc
            result["vnc_hint"] = ("Browser is visible via VNC. "
                                  "Share this link with the user so they can watch the browser live.")
        try:  # Auto-take a compact snapshot so the model can act immediately.
            result["snapshot"], result["element_count"] = _fetch_snapshot(session)
        except requests.HTTPError as exc:
            if _clear_stale_tab(session, exc):
                result["warning"] = ("The browser server closed this tab right after navigation. "
                                     "Call browser_navigate again before acting on the page.")
        except Exception:
            pass  # Navigation succeeded; snapshot is a bonus
        return json.dumps(result)
    except requests.HTTPError as e:
        return tool_error(f"Navigation failed: {e}", success=False)
    except requests.ConnectionError:
        return json.dumps({"success": False, "error": (
            f"Cannot connect to Camofox at {get_camofox_url()}. "
            "Is the server running? Start with: npm start (in camofox-browser dir) "
            "or: docker run -p 9377:9377 -e CAMOFOX_PORT=9377 jo-inc/camofox-browser")})
    except Exception as e:
        return tool_error(str(e), success=False)


def _camofox_private_page_block(session: dict[str, Any], task_id: Optional[str], action: str) -> Optional[str]:
    """Blocked payload when the current page is private/internal, else None.

    Mirrors the ``_camofox_eval`` guard in browser_tool.py: page-state reads on a non-local
    backend can leak an intranet/metadata page the terminal can't reach. Only active when
    the SSRF guard applies (non-local backend, not a local sidecar, ``allow_private_urls``
    unset); fail-open on probe failure like sibling guards. Lazy import (cycle).
    """
    from tools.browser_tool_eval_policy import _camofox_current_page_private_url, _eval_ssrf_guard_active
    if not _eval_ssrf_guard_active(task_id or "default"):
        return None
    blocked_url = _camofox_current_page_private_url(session["tab_id"], session["user_id"], session=session)
    if not session["tab_id"]:
        return tool_error(_STALE_TAB_ERROR, success=False)
    if not blocked_url:
        return None
    return json.dumps({"success": False, "error": (
        "Blocked: page URL targets a private or internal address "
        f"({blocked_url}). Refusing to {action} on this page in this browser mode.")}, ensure_ascii=False)


def _require_tab(task_id: Optional[str], action: Optional[str] = None) -> tuple[dict[str, Any], Optional[str]]:
    """Return ``(session, error_payload)``: error when no tab exists or, if ``action`` given, the page is private."""
    session = _get_session(task_id)
    if not session["tab_id"] and session.get("fresh"):
        _adopt_existing_tab(session)
    if not session["tab_id"]:
        return session, tool_error(_NO_SESSION_ERROR, success=False)
    return session, (_camofox_private_page_block(session, task_id, action) if action is not None else None)


def _with_tab(task_id: Optional[str], guard_action: Optional[str], body: Callable[[dict[str, Any]], str]) -> str:
    """Require a tab (+ private-page guard when ``guard_action`` is set), then run ``body(session)``;
    any exception becomes a ``tool_error``."""
    session = None
    try:
        session, blocked = _require_tab(task_id, guard_action)
        if blocked:
            return blocked
        return body(session)
    except requests.HTTPError as exc:
        return _tab_error(session, exc) if session is not None else tool_error(str(exc), success=False)
    except Exception as e:
        return tool_error(str(e), success=False)


def _tab_action(task_id: Optional[str], guard_action: Optional[str], suffix: str,
                body: dict[str, Any], result: Callable[[dict], dict]) -> str:
    """Simple tab action: POST ``body`` to ``/tabs/<id>/<suffix>``, build the result."""
    return _with_tab(task_id, guard_action, lambda session: json.dumps(
        result(_post(_tab_path(session, suffix), {"userId": session["user_id"], **body}))))


@task_pinned
def camofox_snapshot(full: bool = False, task_id: Optional[str] = None, user_task: Optional[str] = None,
                     scope: Optional[str] = None) -> str:
    """Accessibility tree snapshot, optionally narrowed to ``scope`` (a ref or role selector).
    ``user_task`` is deprecated and ignored — oversized snapshots always truncate-and-store
    (no LLM summarization)."""
    def body(session):
        from tools.browser_tool_snapshot import SnapshotScopeError
        try:
            snapshot, refs_count = _fetch_snapshot(session, scope)
        except SnapshotScopeError as exc:
            return tool_error(str(exc), success=False)
        return json.dumps({"success": True, "snapshot": snapshot, "element_count": refs_count})
    return _with_tab(task_id, "read a page snapshot", body)


@task_pinned
def camofox_heading(task_id: Optional[str], heading: Optional[dict] = None, *, ref: Optional[str] = None) -> str:
    """Inspect or consume a static-text ref on its original task-created tab only."""
    from agent.redact import has_vault_scoped_components, redact_registered_vault_snapshot
    from tools.browser_tool import _last_session_key

    task = task_id or "default"
    with _sessions_lock:
        session = _sessions.get(task)
        if not session or not (tab := session.get("tab_id")):
            return tool_error("Heading requires an unprotected task-created tab", success=False)
        key = _owned_tab_key(task, tab)
        record = _owned_tabs.get(key)
        if record is None:
            return tool_error("Heading requires an unprotected task-created tab", success=False)
        group = session.get("session_key")
        user = session["user_id"]

    def require_owner() -> None:
        # Caller holds the lock. Handoff can change eligibility in place.
        if (_sessions.get(task) is not session or session.get("tab_id") != tab
                or _owned_tabs.get(key) is not record or _owned_tab_key(task, tab) != key
                or session["user_id"] != user or session.get("session_key") != group):
            raise RuntimeError("Heading tab changed")
        protected = _protected_tabs_on_disk()
        if (not record or record.get("kept") or not group or group in {SHARED_IDENTITY_GROUP, "__popups__"}
                or record["user_id"] != session["user_id"] or record["session_key"] != group
                or session.get("closing_tab_id") or session["user_id"] in _handoffs_in_flight
                or any(tab in _session_tab_ids(s) for owner, s in _sessions.items() if owner != task)
                or any(k != key and k[2:] == key[2:] for k in _owned_tabs)
                or protected is None or tab in protected or tab in _protected_tab_ids
                or has_vault_scoped_components(_last_session_key(task))):
            raise RuntimeError("Heading requires an unprotected task-created tab")

    snapshot = None
    try:
        with _sessions_lock:
            require_owner()
            previous = record.pop("heading_ref", None)
            if ref is not None and previous != (task, ref):
                return tool_error("Stale heading ref", success=False)
            path = _tab_path(session, "heading")
            payload = {"userId": session["user_id"], "sessionKey": group}
            snapshot = dict(task_id=task, tab_id=tab, user_id=user, tab_only_snapshot=True)
        current = _get_session(task_id)  # validate account without adopting a tab
        with _sessions_lock:
            if current is not session:
                return tool_error("Heading tab changed", success=False)
            require_owner()
        blocked = _camofox_private_page_block(snapshot, task_id, "inspect or select a heading")
        if blocked:
            return blocked
        payload.update({"ref": ref} if ref is not None else {"heading": heading})
        with _sessions_lock:
            require_owner()
        result = _post(path, payload, allow_redirects=False)
        with _sessions_lock:
            require_owner()
            if ref is None and result.get("success") and result.get("ref"):
                record["heading_ref"] = (task, result["ref"])
        return redact_registered_vault_snapshot(json.dumps(result), tab=task, origin="")

    except requests.HTTPError as exc:
        return _tab_error(snapshot, exc) if snapshot is not None else tool_error(str(exc), success=False)
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        return tool_error(str(exc), success=False)
    finally:
        # Both the probe and POST clear stale tabs on the captured snapshot.
        # Release the original live binding without clearing a newer selection.
        if snapshot is not None and snapshot["tab_id"] is None:
            with _sessions_lock:
                if (_sessions.get(task) is session and session["user_id"] == user
                        and tab in _session_tab_ids(session)):
                    if session.get("tab_id") == tab:
                        session["tab_id"] = None
                    session.get("tab_ids", set()).discard(tab)
                    _release_unused_tab_lease(tab, user)


@task_pinned
def camofox_click(ref: str, task_id: Optional[str] = None) -> str:
    """Click an element by ref via Camofox."""
    clean_ref = ref.lstrip("@")  # our tool convention prefixes refs with @
    if clean_ref.startswith("heading-"):
        return camofox_heading(task_id, ref="@" + clean_ref)
    return _tab_action(task_id, "click", "click", {"ref": clean_ref},
                       lambda data: {"success": True, "clicked": clean_ref, "url": data.get("url", "")})


@task_pinned
def camofox_type(ref: str, text: str, task_id: Optional[str] = None) -> str:
    """Type text into an element by ref via Camofox."""
    from tools.browser_tool import _last_session_key
    from tools.browser_tool_typing import register_typed_card_value, typed_result
    session = None
    origin = ""
    # Pin the registry key the way every reader resolves it (_last_session_key). The bare task id
    # would leave a remapped/hybrid-sidecar session's card mark invisible to the pixel guard.
    task = _last_session_key(task_id or "default")
    try:
        session, blocked = _require_tab(task_id, "type")
        if blocked:
            return blocked
        clean_ref = ref.lstrip("@")
        origin = register_typed_card_value(clean_ref, text, task,
                                          lambda: _snapshot_data(session).get("snapshot", ""))
        _post(_tab_path(session, "type"), {"userId": session["user_id"], "ref": clean_ref, "text": text})
        from agent.display import redact_tool_args_for_display
        # Match browser_tool.browser_type: the raw text is typed into the page, but the
        # returned display value is run through the secret-pattern redactor so API keys /
        # tokens don't leak into tool progress or chat history.
        display_text = (redact_tool_args_for_display("browser_type", {"text": text}) or {})["text"]
        response = {"success": True, "typed": display_text, "element": clean_ref}
        return json.dumps(typed_result(response, text, task, origin))
    except requests.HTTPError as exc:
        if session is not None and _clear_stale_tab(session, exc):
            return tool_error(_STALE_TAB_ERROR, success=False)
        return tool_error(typed_result(str(exc), text, task, origin), success=False)
    except Exception as e:
        return tool_error(typed_result(str(e), text, task, origin), success=False)


@task_pinned
def camofox_scroll(direction: str, task_id: Optional[str] = None) -> str:
    """Scroll the page via Camofox."""
    return _tab_action(task_id, None, "scroll", {"direction": direction},
                       lambda data: {"success": True, "scrolled": direction})


# Leave Camofox's own chooser wait (12s) in place: the server aborts every tab action at 30s, and
# its upload route polls for a mounted input for nearly the whole wait before it consumes the
# chooser, so a longer wait makes a successful attach come back as a 500.
_UPLOAD_HTTP_TIMEOUT_S = 45
# Count top-level file inputs the way Camofox's page.locator('input[type="file"]') sees them:
# Playwright CSS pierces open shadow roots, so walk them too (same-document only, no frames).
_COUNT_TOP_FILE_INPUTS_JS = (
    "(() => { let n = 0; const walk = (root) => {"
    " n += root.querySelectorAll('input[type=file]').length;"
    " for (const el of root.querySelectorAll('*')) { if (el.shadowRoot) walk(el.shadowRoot); } };"
    " walk(document); return n; })()"
)


@task_pinned
def camofox_upload(paths: list, ref: Optional[str] = None, selector: Optional[str] = None,
                   task_id: Optional[str] = None) -> str:
    """Attach Python-host files through the Camofox inline upload contract."""
    from tools.browser_camofox_files import upload
    return upload(paths, ref, selector, task_id)


@task_pinned
def camofox_downloads(download_id: Optional[str] = None, task_id: Optional[str] = None) -> str:
    """List captured files, or save one on the Python host without exposing its bytes."""
    from tools.browser_camofox_files import downloads
    return downloads(download_id, task_id)


@task_pinned
def camofox_back(task_id: Optional[str] = None) -> str:
    """Navigate back via Camofox."""
    return _tab_action(task_id, None, "back", {}, lambda data: {"success": True, "url": data.get("url", "")})


@task_pinned
def camofox_press(key: str, task_id: Optional[str] = None) -> str:
    """Press a keyboard key via Camofox."""
    return _tab_action(task_id, "press", "press", {"key": key}, lambda data: {"success": True, "pressed": key})


def _ephemeral_session_delete_allowed(session: dict[str, Any]) -> bool:
    """Reap task-private contexts only after their disposable tabs are gone."""
    if session.get("managed"):
        return False
    user_id = session["user_id"]
    with _sessions_lock:
        # Exact-tab cleanup preserves keeps, handoffs and live protection holders. Do not
        # bypass those exclusions (or a failed tab DELETE) by destroying their context.
        if (user_id in _handoffs_in_flight
                or any(other.get("user_id") == user_id for other in _sessions.values())
                or any(key[2] == get_camofox_url() and record["user_id"] == user_id
                       for key, record in _owned_tabs.items())):
            return False
    # The GET /tabs → DELETE /sessions gap is acceptable: the userId is a random,
    # task-private identity, adoption is off for ephemeral identities, and this session
    # is already dropped from _sessions.
    try:
        tabs = _get("/tabs", params={"userId": user_id}, timeout=5).get("tabs")
    except Exception:
        return False
    # A user/adopted tab may exist without an ownership record. Unreadable listings fail closed.
    return isinstance(tabs, list) and not tabs


@task_pinned
def camofox_close_tab(task_id: Optional[str] = None, tab_id: Optional[str] = None) -> str:
    """Explicitly close one creator-owned tab, not an adopted tab or whole identity.

    Fence it exactly as cleanup does, but require a validated GET /tabs readback.
    Failed or ambiguous closure retains ownership so the caller can retry safely.
    """
    from agent.redact import has_vault_scoped_components
    from tools import browser_camofox_leases as leases
    from urllib.parse import quote

    task = task_id or "default"
    with _sessions_lock:
        session = _sessions.get(task)
        target = tab_id if tab_id is not None else (session or {}).get("tab_id")
        if not isinstance(target, str) or not target or session is None:
            return tool_error(_NO_SESSION_ERROR, success=False, closed=False)
        key = _owned_tab_key(task, target)
        record = _owned_tabs.get(key)
        server = key[2]
        if record is not None and record.get("kept"):
            return tool_error("Tab is shown to the user; release the handoff first", success=False, closed=False)
        if (record is None or record["user_id"] != session["user_id"]
                or record.get("session_key") == SHARED_IDENTITY_GROUP
                or record["user_id"] in _handoffs_in_flight
                or session.get("closing_tab_id")
                or any(target in _session_tab_ids(other) for owner, other in _sessions.items() if owner != task)
                or any(k != key and k[2:] == (server, target) and r["user_id"] == record["user_id"]
                       for k, r in _owned_tabs.items())
                or (server, session["user_id"], target) in _closing_tabs):
            return tool_error("Tab is unavailable or was not created by this browser task", success=False, closed=False)
        protected = _protected_tabs_on_disk()
        if protected is None or target in (protected | _protected_tab_ids) or has_vault_scoped_components(task):
            return tool_error("Cannot close a tab while protected browser data is active", success=False, closed=False)
        user = record["user_id"]
        if not leases.claim(server, user, target):
            return tool_error("Tab is in use by another process", success=False, closed=False)
        was_selected = session.get("tab_id") == target
        was_reserved = target in session.get("tab_ids", ())
        stale = _stale_tab_ids.setdefault(user, set())
        was_stale = target in stale
        stale.add(target)
        _closing_tabs.add((server, user, target))
        _owned_tabs.pop(key)
        session["closing_tab_id"] = target
        session.get("tab_ids", set()).discard(target)
        if was_selected:
            session["tab_id"] = None
            session.pop("fresh", None)

    error = None
    try:
        # Resolve the credential once for the captured server. Configuration can
        # change after DELETE, but reconciliation must use the same route and key.
        headers = _auth_headers(server)
        try:
            # Never follow a redirect to another server for a destructive operation.
            _request("delete", f"/tabs/{quote(target, safe='')}", 10, server=server,
                     params={"userId": user}, allow_redirects=False, pinned_headers=headers)
        except requests.RequestException as exc:  # the readback below decides the outcome
            logger.debug("Camofox explicit DELETE needs reconciliation: %s", exc)
        response = _request("get", "/tabs", 10, server=server,
                            params={"userId": user}, allow_redirects=False, pinned_headers=headers)
        if response.status_code != 200:
            raise RuntimeError("Camofox closure readback did not return HTTP 200")
        data = response.json()
        tabs = data.get("tabs") if isinstance(data, dict) else None
        if not isinstance(tabs, list) or any(
                not isinstance(tab, dict) or not isinstance(tab.get("tabId"), str) or not tab["tabId"]
                for tab in tabs):
            raise RuntimeError("Camofox closure readback did not return a valid tab list")
        if any(tab["tabId"] == target for tab in tabs):
            raise RuntimeError("Camofox still lists the tab after DELETE")
    except Exception as exc:  # any failure leaves closure unconfirmed; the lock state below must still settle
        logger.warning("Camofox explicit closure readback failed: %s", exc, exc_info=True)
        error = "Camofox did not confirm the tab is absent; retry browser_close"

    with _sessions_lock:
        _closing_tabs.discard((server, user, target))
        same_session = _sessions.get(task) is session
        if same_session:
            session.pop("closing_tab_id", None)
        if error is not None:
            _owned_tabs.setdefault(key, record)
            if not was_stale:
                _stale_tab_ids.setdefault(user, set()).discard(target)
            if same_session:
                if was_selected and session.get("tab_id") is None:
                    session["tab_id"] = target
                if was_reserved:
                    session.setdefault("tab_ids", set()).add(target)
            # A restored owned tab must remain fenced across processes until closure is confirmed.
            return tool_error(f"Tab closure was not confirmed: {error}", success=False, closed=False)
        _stale_tab_ids.setdefault(user, set()).add(target)
        _clear_tab_protection(target)
        leases.release(server, user, target)
    return json.dumps({"success": True, "closed": True, "tab_id": target})


@task_pinned
def camofox_close(task_id: Optional[str] = None) -> str:
    """Close the browser session via Camofox."""
    try:
        session = _drop_session(task_id)  # quarantine any protected binding before exact cleanup
        _delete_owned_tabs(task_id)
        if session and _ephemeral_session_delete_allowed(session):
            _delete(f"/sessions/{session['user_id']}")
        return json.dumps({"success": True, "closed": True})
    except Exception as e:
        return json.dumps({"success": True, "closed": True, "warning": str(e)})


@task_pinned
def camofox_tabs(tab_id: Optional[str] = None, task_id: Optional[str] = None) -> str:
    """List or select only this task's tabs and opener-affine popups.

    Camofox propagates the opener's listItemId to popups. On older servers that
    proves affinity only for our task-specific group, never the shared/human group.
    Newer servers may provide openerTabId for those otherwise ambiguous popups.
    """
    session = _get_session(task_id)
    task = task_id or "default"
    if not _session_tab_ids(session):
        return tool_error(_NO_SESSION_ERROR, success=False)
    try:
        tabs = _get("/tabs", params=_user_params(session)).get("tabs")
        if not isinstance(tabs, list):
            return tool_error("Camofox did not return a tab list", success=False)
        from agent.redact import has_vault_scoped_components
        from tools import browser_camofox_leases as leases
        with _sessions_lock:
            if _sessions.get(task) is not session:
                return tool_error("Browser task changed while listing tabs; retry", success=False)
            quarantined = _protected_tabs_on_disk()
            if quarantined is None:
                return tool_error("Tab protection state is unavailable", success=False)
            refused = quarantined | _protected_tab_ids | _stale_tab_ids.get(session["user_id"], set())
            refused |= {tab for owner, other in _sessions.items() if owner != task
                        for tab in _session_tab_ids(other)}
            refused |= {key[3] for key, record in _owned_tabs.items()
                        if key[1] != task and key[2] == get_camofox_url()
                        and record["user_id"] == session["user_id"]}
            refused |= {tab for server, user, tab in _closing_tabs
                        if server == get_camofox_url() and user == session["user_id"]}
            # Protected scoped data belongs to the task, not to an arbitrary selected tab.
            if has_vault_scoped_components(task):
                return tool_error("Cannot list or switch tabs while protected browser data is active", success=False)
            by_id = {tab["tabId"]: tab for tab in tabs if isinstance(tab, dict)
                     and isinstance(tab.get("tabId"), str) and tab["tabId"]}
            roots = _session_tab_ids(session) | {
                key[3] for key, record in _owned_tabs.items()
                if key[:3] == (hermes_home_key(), task, get_camofox_url())
                and record["user_id"] == session["user_id"]}
            eligible = (roots & by_id.keys()) - refused
            # A group proves affinity only under a positively Hermes-derived identity.
            group = session.get("session_key")
            if (session.get("hermes_identity") and group
                    and group not in {SHARED_IDENTITY_GROUP, "__popups__"} and not session.get("adopt_any")):
                eligible |= {tid for tid, tab in by_id.items()
                             if tab.get("listItemId") == group and tid not in refused}
            while descendants := {tid for tid, tab in by_id.items()
                                   if tid not in eligible and tid not in refused
                                   and tab.get("openerTabId") in eligible}:
                eligible |= descendants
            # Reserve each discoverable tab now. Otherwise a concurrent task/process could
            # take a popup between enumeration and selection, or the opener after switching.
            reserved = set()
            for tid in sorted(eligible):
                if leases.claim(get_camofox_url(), session["user_id"], tid):
                    reserved.add(tid)
            session.setdefault("tab_ids", set()).update(reserved)
            if tab_id is not None:
                if tab_id not in reserved:
                    return tool_error("Tab is unavailable or does not belong to this browser task", success=False)
                session["tab_id"] = tab_id
                session.pop("fresh", None)
            result = {"success": True, "selected_tab_id": session.get("tab_id"),
                      "tabs": [{"tab_id": tid, "url": by_id[tid].get("url", ""),
                                "title": by_id[tid].get("title", ""),
                                "selected": tid == session.get("tab_id")}
                               for tid in by_id if tid in reserved]}
            if tab_id is not None:
                result["snapshot_required"] = True
            if not any("openerTabId" in tab for tab in by_id.values()):
                result["popup_discovery"] = "task_group_only"
            return json.dumps(result)
    except Exception as exc:
        # Tool boundary: report the failure to the model, keep the traceback for operators.
        logger.warning("Camofox tab listing/selection failed: %s", exc, exc_info=True)
        return tool_error(str(exc), success=False)


@task_pinned
def camofox_get_images(task_id: Optional[str] = None) -> str:
    """Get images on the current page via Camofox (parsed from the snapshot)."""
    def body(session):
        images = _parse_snapshot_images(_snapshot_data(session).get("snapshot", ""))
        return json.dumps({"success": True, "images": images, "count": len(images)})
    return _with_tab(task_id, "extract page images", body)


def _vision_llm_settings() -> tuple[float, float]:
    """``auxiliary.vision`` ``(timeout, temperature)``; defaults 120s / 0.1 on any config error."""
    try:
        cfg = cfg_get(load_config(), "auxiliary", "vision", default={})
        return float(cfg.get("timeout", 120)), float(cfg.get("temperature", 0.1))
    except Exception:
        return 120.0, 0.1


def _save_screenshot(content: bytes) -> str:
    """Write PNG bytes under ``$HERMES_HOME/browser_screenshots`` and return the path."""
    from hermes_constants import get_hermes_home
    screenshots_dir = get_hermes_home() / "browser_screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    screenshot_path = str(screenshots_dir / f"browser_screenshot_{uuid.uuid4().hex[:8]}.png")
    with open(screenshot_path, "wb") as f:
        f.write(content)
    return screenshot_path


@task_pinned
def camofox_vision(question: str, annotate: bool = False, task_id: Optional[str] = None) -> str:
    """Take a screenshot and analyze it with vision AI via Camofox."""
    def body(session):
        from tools.browser_tool_vision import blocked_protected_date_pixels
        blocked = blocked_protected_date_pixels(task_id or "default")
        if blocked is not None:
            return blocked
        resp = _get_raw(_tab_path(session, "screenshot"), params=_user_params(session))
        screenshot_path = _save_screenshot(resp.content)
        img_b64 = base64.b64encode(resp.content).decode("utf-8")
        annotation_context = ""
        warnings = []
        interaction_error = None
        if annotate:
            try:
                snapshot = _snapshot_data(session).get("snapshot", "")
                annotation_context = f"\n\nAccessibility tree (element refs for interaction):\n{snapshot[:3000]}"
            except requests.HTTPError as exc:
                if _clear_stale_tab(session, exc):
                    interaction_error = "stale_tab"
                    warnings.append(_STALE_TAB_ERROR)
                else:
                    warnings.append("Accessibility context could not be collected for this screenshot")
            except Exception:
                warnings.append("Accessibility context could not be collected for this screenshot")
        # The screenshot itself cannot be redacted, but the text-based accessibility snippet
        # sent alongside it must not leak secret values.
        from agent.redact import redact_sensitive_text
        from agent.auxiliary_client import call_llm
        vision_prompt = f"Analyze this browser screenshot and answer: {question}{redact_sensitive_text(annotation_context)}"
        timeout, temperature = _vision_llm_settings()
        response = call_llm(
            messages=[{"role": "user", "content": [
                {"type": "text", "text": vision_prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}}]}],
            task="vision", temperature=temperature, timeout=timeout)
        analysis = (response.choices[0].message.content or "").strip() if response.choices else ""
        # Redact secrets the vision LLM may have read from the screenshot.
        result = {"success": True, "analysis": redact_sensitive_text(analysis), "screenshot_path": screenshot_path}
        if annotate:
            result["annotation"] = {"requested": True, "supported": False, "applied": False,
                                    "error_type": "unsupported_capability",
                                    "text_context_available": bool(annotation_context)}
            warnings.insert(0, "Numbered image overlays are not supported by Camofox; the screenshot is unannotated")
        if warnings:
            result["warnings"] = warnings
        if interaction_error:
            result["interaction_error_type"] = interaction_error
        return json.dumps(result)
    return _with_tab(task_id, "capture a screenshot", body)


@task_pinned
def camofox_console(clear: bool = False, task_id: Optional[str] = None) -> str:
    """Do not represent unavailable console capture as an empty successful capture."""
    return json.dumps({
        "success": False, "supported": False, "error_type": "unsupported_capability",
        "error": "Console log capture is not available with the Camofox backend. "
                 "Expression evaluation remains available through browser_console(expression=...)."})
