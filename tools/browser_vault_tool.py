#!/usr/bin/env python3
"""Vault-backed model-blind browser autofill tools.

Vault actions are available alongside a built-in browser, Browser Use, or a
registered browser page backend, including when the vault is empty so a first
login can be saved:

- ``browser_vault_list``  → handles + metadata (for logins this includes the
  identifier — it is NOT a secret; the agent types it itself). Passwords are
  never returned.
- ``browser_vault_fill``  → server-side fill of the CURRENT page from a vault
  handle: the password field for logins, card fields for payment items (after
  the user confirms), address fields for address items, or one configured
  origin-bound protected field. The secret is
  resolved locally, the page origin must EXACTLY match the item's bound
  origin (pre-checked AND re-asserted synchronously inside the fill script),
  the field is chosen by the ported login-control classifier, injection runs
  exclusively over the supervisor CDP WebSocket (never argv) — or, for a plugin browser with no CDP
  endpoint, through its registered ``BrowserPageBackend`` (Camofox's REST evaluate) — and the tool
  result reports only ``{filled_fields, kind, origin, success}`` — the
  password never appears in tool results, logs, or the session DB, and its
  exact bytes are registered with the browser-result redaction boundary so
  no later browser tool call can echo them back to the model.

Ported design from Merit-Systems/OpenInstinct (MIT): opaque-handle vault
autofill (kernel-login-autofill.ts / fill_from_vault.ts).
"""

from __future__ import annotations

import json
import secrets
import logging
import threading
import time
from typing import Any, Dict, Optional

from agent.vault_login_classifier import build_form_probe_js
from tools.registry import no_cache_check_fn
from tools.browser_vault_context import plugin_errors_as_refusal, snapshot_refusal, write_backend_code
from tools.browser_vault_type_field import browser_vault_type_field

logger = logging.getLogger(__name__)

# A refused/unanswered prompt blocks another card prompt for this approval session and origin.
# Monotonic TTL lets an explicit later request retry; cap entries in a long-running gateway.
_PAYMENT_RETRY_TTL = 600
_payment_retry_lock = threading.Lock()
_payment_retry_until: dict[tuple[str, str, str], float] = {}

# Alias-only login fills require an explicit one-time confirmation because the alias registry is
# intentionally outside the password-manager item's own origin binding. Decisions are scoped to the
# active profile and approval session, and refusals remain fail-closed for the process lifetime.
_alias_fill_lock = threading.Lock()
_alias_fill_decisions: dict[tuple[str, str, str, str], str] = {}
_alias_fill_refused: set[tuple[str, str, str, str]] = set()
_ALIAS_FILL_CACHE_CAP = 256


def _alias_fill_key(task_id: str, handle: str, origin: str) -> tuple[str, str, str, str]:
    from hermes_constants import hermes_home_key
    from tools.approval_context import get_current_session_key

    session = get_current_session_key()
    return (hermes_home_key(), task_id if session == "default" else session, handle, origin)


def _alias_fill_decision(key: tuple[str, str, str, str]) -> str | None:
    with _alias_fill_lock:
        if key in _alias_fill_refused:
            return "refused"
        return _alias_fill_decisions.get(key)


def _record_alias_fill_decision(key: tuple[str, str, str, str], decision: str) -> None:
    with _alias_fill_lock:
        if decision == "refused":
            _alias_fill_refused.add(key)
            _alias_fill_decisions.pop(key, None)
            return
        if len(_alias_fill_decisions) >= _ALIAS_FILL_CACHE_CAP and key not in _alias_fill_decisions:
            # Refusals live in the separate process-lifetime set above. Only approvals are bounded
            # and eligible for eviction, so a declined origin can never become retryable by churn.
            _alias_fill_decisions.pop(next(iter(_alias_fill_decisions)))
        _alias_fill_decisions[key] = decision


def _payment_retry_key(task_id: str, origin: str) -> tuple[str, str, str]:
    from hermes_constants import hermes_home_key
    from tools.approval_context import get_current_session_key

    session = get_current_session_key()
    return (hermes_home_key(), task_id if session == "default" else session, origin)


def _payment_retry_blocked(key: tuple[str, str, str], *, refuse: bool = False) -> bool:
    now = time.monotonic()
    with _payment_retry_lock:
        for old_key, expiry in list(_payment_retry_until.items()):
            if expiry <= now:
                del _payment_retry_until[old_key]
        if refuse:
            if len(_payment_retry_until) >= 256 and key not in _payment_retry_until:
                del _payment_retry_until[min(_payment_retry_until, key=lambda existing: _payment_retry_until[existing])]
            _payment_retry_until[key] = now + _PAYMENT_RETRY_TTL
            return True
        return key in _payment_retry_until


# ---------------------------------------------------------------------------
# Availability check
# ---------------------------------------------------------------------------

def _check_vault_available() -> bool:
    """Schema-gate: the vault tools ride with the browser. An empty vault still needs
    browser_vault_save_login so the agent can offer to remember a login the first time it meets a
    form; hiding the tools until an item exists meant nobody ever discovered the feature."""
    from agent.browser_page_registry import list_providers
    from tools.browser_tool_install import check_browser_requirements
    from tools.browser_use_cli import is_browser_use_cli_mode
    # check_browser_requirements() is False by design in Browser Use mode (browser_exec replaces the
    # built-in surface); the vault serves both stacks.
    return bool(is_browser_use_cli_mode() or check_browser_requirements() or list_providers())

_check_vault_available = no_cache_check_fn(_check_vault_available)

# ---------------------------------------------------------------------------
# JS evaluation plumbing (server-side; results never carry secret values)
# ---------------------------------------------------------------------------

def _browser_key(task_id: str) -> str:
    """The browser session key a vault operation targets: the one that served the task's last
    navigation. Every page access below (focus, inspection, write, supervisor lookup) takes this
    key, never the bare task id, so a remapped session cannot be checked on one browser and
    written through another."""
    from tools.browser_tool import _last_session_key
    return _last_session_key(task_id)


# A secret-bearing script runs inside this wrapper on a page backend, so a page exception is answered
# in-page and its message (which may quote the script) never reaches the backend's error path or logs.
_PAGE_FILL_FAILED = {"hermes_vault_eval_failed": True}


def _page_backend(task_id: str):
    """The page this operation runs on when it is not the task's CDP session: the Desktop in-app browser
    page pinned for a ``target='preview'`` operation, else the plugin browser holding this task's live page
    (e.g. Camofox), else None."""
    from agent.browser_page_registry import backend_for_task
    from tools.browser_vault_preview import active_page
    return active_page() or backend_for_task(task_id)


def _page_eval(backend: Any, task_id: str, expression: str, *, secret: bool) -> dict[str, Any]:
    """Evaluate on a plugin page backend. On the secret path every failure gets fixed text."""
    if secret:
        expression = ("(() => { try { return (" + expression + "); } catch (_) { return "
                      + json.dumps(_PAGE_FILL_FAILED) + "; } })()")
    try:
        result = backend.evaluate(task_id, expression, secret=secret)
    except Exception as exc:  # health: allow BLE001 -- plugin failure becomes a typed refusal
        detail = "" if secret else f": {str(exc)[:200]}"
        return {"success": False, "error_type": "eval_failed",
                "error": f"The {backend.name} browser could not run the vault script{detail}"}
    if secret and _parse_json_result(result) == _PAGE_FILL_FAILED:
        return {"success": False, "error_type": "eval_failed",
                "error": f"The {backend.name} browser could not run the vault script"}
    return {"success": True, "result": result}


def _eval_js(task_id: str, expression: str) -> dict[str, Any]:
    """Evaluate NON-SECRET JS on the current page (inspection, origin reads).

    Uses the active native Camofox or plugin page when present, otherwise
    prefers the supervisor's persistent CDP WebSocket and falls back to the
    agent-browser CLI ``eval`` command. Never use this for expressions that
    embed secret values — the fallback places the expression in subprocess
    argv. Use :func:`_eval_js_secret` for secret-bearing expressions.
    """
    from tools.browser_camofox import is_camofox_mode
    if is_camofox_mode():
        return _eval_js_secret(task_id, expression)
    page = _page_backend(task_id)
    if page is not None:
        return _page_eval(page, task_id, expression, secret=False)
    try:
        supervisor = _ensure_supervisor(task_id)
        if supervisor is not None:
            sup = supervisor.evaluate_runtime(expression)
            if sup.get("ok"):
                return {"success": True, "result": sup.get("result")}
            err = str(sup.get("error") or "")
            if "supervisor" not in err.lower():
                return {"success": False, "error": err}
    except ImportError:
        pass
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("vault fill: supervisor eval unavailable (%s)", exc)

    from tools.browser_tool import _last_session_key
    from tools.browser_tool_session import _run_browser_command

    effective = _last_session_key(task_id)
    result = _run_browser_command(effective, "eval", [expression])
    if not result.get("success"):
        return {"success": False, "error": result.get("error", "eval failed")}
    return {"success": True, "result": result.get("data", {}).get("result")}


def _ensure_supervisor(task_id: str):
    """The supervisor for ``task_id``, attaching one on demand for a LOCAL built-in browser session.

    Cloud/CDP-override sessions and browser_exec attach their supervisor when the session is created;
    a local agent-browser ``--session`` has no ``cdp_url`` of its own, so nothing did. Ask the daemon
    for the packaged Chromium's endpoint (``get cdp-url``: same daemon, same reaper) and attach.
    Returns None when no endpoint is reachable; the fill then refuses rather than touching argv."""
    from tools.browser_supervisor import SUPERVISOR_REGISTRY

    supervisor = SUPERVISOR_REGISTRY.get(task_id)
    if supervisor is not None:
        return supervisor
    from tools.browser_tool import _last_session_key
    from tools.browser_tool_cdp import _get_dialog_policy_config, _resolve_cdp_override
    from tools.browser_tool_session import _run_browser_command

    res = _run_browser_command(_last_session_key(task_id), "get", ["cdp-url"])
    cdp_url = str(((res or {}).get("data") or {}).get("cdpUrl") or "") if (res or {}).get("success") else ""
    if not cdp_url:
        return None
    policy, timeout_s = _get_dialog_policy_config()
    try:
        return SUPERVISOR_REGISTRY.get_or_start(task_id=task_id, cdp_url=_resolve_cdp_override(cdp_url),
                                                dialog_policy=policy, dialog_timeout_s=timeout_s)
    except Exception as exc:
        logger.debug("vault fill: supervisor attach to local session failed (%s)", exc)
        return None


def _eval_js_secret(task_id: str, expression: str) -> dict[str, Any]:
    from tools.browser_camofox import task_server
    with task_server(task_id):  # a Camofox task keeps talking to the server it was bound to
        return _eval_js_secret_pinned(task_id, expression)


def _eval_js_secret_pinned(task_id: str, expression: str) -> dict[str, Any]:
    """Evaluate a SECRET-BEARING JS expression over CDP or a protected page transport.

    Fails closed: there is deliberately NO subprocess path, because that would
    place the expression — and therefore the credential bytes — in argv,
    visible to any process listing. When no supervisor session is available
    the caller gets a typed refusal (``error_type='supervisor_required'``) and
    nothing is written. A plugin browser holding the task's page (no CDP endpoint) carries the
    expression over its own transport instead; see ``agent.browser_page_backend``.
    """
    from tools.browser_camofox import is_camofox_mode
    if is_camofox_mode():
        from tools.browser_camofox import _get_session, _post, get_camofox_url, _clear_stale_tab, _STALE_TAB_ERROR
        from urllib.parse import urlsplit
        import requests
        tab = None
        try:
            url = urlsplit(get_camofox_url())
            if (url.username or url.password or url.query or url.fragment or
                    not (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")))):
                raise ValueError("Vault requires HTTPS or loopback HTTP")
            tab = _get_session(task_id)
            if not tab["tab_id"]:
                return {"success": False, "error_type": "eval_failed", "error": "No browser session. Call browser_navigate first."}
            # Catch page exceptions in-page too: the REST server logs JS error messages.
            wrapped = "(async () => { try { return await Promise.resolve(" + expression + ").catch(() => ({vault_eval_failed:true})); } catch (_) { return {vault_eval_failed:true}; } })()"
            response = _post(f"/tabs/{tab['tab_id']}/evaluate", body={
                "expression": wrapped, "userId": tab["user_id"], "secret": True}, allow_redirects=False)
            if (isinstance(response, dict) and "result" in response and not response.get("error")
                    and response.get("result") != {"vault_eval_failed": True}):
                return {"success": True, "result": response["result"]}
        except requests.HTTPError as exc:
            if tab is not None and _clear_stale_tab(tab, exc, endpoint="evaluate"):
                return {"success": False, "error_type": "eval_failed", "error": _STALE_TAB_ERROR}
            # Do not expose a server exception that may contain the expression.
        except Exception:
            # Browser exceptions may contain the entire secret-bearing expression.
            pass
        return {"success": False, "error_type": "eval_failed", "error": "Camofox vault evaluation failed"}

    page = _page_backend(task_id)
    supervisor = None
    if page is None:
        try:
            supervisor = _ensure_supervisor(task_id)
        except Exception as exc:
            logger.debug("vault fill: supervisor unavailable (%s)", exc)

    if page is None and supervisor is None:
        return {
            "success": False,
            "error_type": "supervisor_required",
            "error": (
                "Vault fill requires the supervised browser session (direct "
                "CDP WebSocket). The fallback eval path would place the "
                "credential in subprocess argv, so it is never used for "
                "secrets. Start the browser through the Hermes-managed "
                "session and retry."
            ),
        }

    # Re-admit at the WRITE. The handler-level fence (_fenced_page_op) admitted before a possibly
    # human-length prompt (enter_code waits for the user's code); a takeover during that wait must
    # refuse here, before the credential lands in a page the human is now typing into. The outer
    # epoch check only discards the result, and a fill is a side effect, not a result.
    from tools.browser_vault_preview import active_page
    if active_page() is None and _bot_desktop_browser_session(task_id):
        from tools.bot_desktop import lease as _bd_lease
        try:
            _bd_lease.assert_agent_may_act()
        except _bd_lease.HumanHasControl as exc:
            return {"success": False, "error_type": "human_has_control", "error": str(exc)}

    if page is not None:
        return _page_eval(page, task_id, expression, secret=True)
    sup = supervisor.evaluate_runtime(expression)
    if sup.get("ok"):
        return {"success": True, "result": sup.get("result")}
    return {
        "success": False,
        "error_type": "supervisor_required"
        if "supervisor" in str(sup.get("error") or "").lower()
        else "eval_failed",
        "error": str(sup.get("error") or "eval failed"),
    }


def _parse_json_result(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return raw
    return raw


def _current_page_origin(task_id: str) -> Optional[str]:
    res = _eval_js(task_id, "window.location.href")
    if not res.get("success"):
        return None
    href = str(res.get("result") or "").strip().strip('"').strip("'")
    if not href or href == "about:blank":
        return None
    try:
        from agent.vault_store import normalize_origin

        return normalize_origin(href)
    except Exception:
        return None


# Per kind: a JS probe that is truthy on a tab holding the form this kind fills.
_TAB_PROBES = {kind: build_form_probe_js(selector) for kind, selector in {
    "login": "input[type=password]",
    "payment": "input[autocomplete^=cc-], [name*=card i], [placeholder*=card i], [name*=cvc i], [name*=cvv i]",
    "address": "input[autocomplete^=address-], [autocomplete=postal-code], [name*=address i], [name*=zip i], [name*=postal i]",
    "otp": "input[autocomplete=one-time-code], input[name*=otp i], input[name*=code i], "
           "input[id*=otp i], input[id*=code i], input[name*=totp i], input[aria-label*=code i]",
    "protected_field": "input[autocomplete^=bday], select[autocomplete^=bday], "
                       "input[name*=birth i], input[id*=birth i], input[name*=dob i], input[id*=dob i]",
}.items()}


def _focus_bound_origin(task_id: str, origin: str, kind: str) -> Optional[str]:
    """Point the supervisor's page session at the open tab on ``origin`` that holds a ``kind`` form
    (browser_exec sessions open their own tabs, so the tab the supervisor attached to first is rarely the
    login page). Returns the origin when a tab was focused, else None (caller falls back to the current page)."""
    from tools.browser_camofox import is_camofox_mode
    if is_camofox_mode() or _page_backend(task_id) is not None:
        # Native Camofox and plugin pages already bind the tab the agent drove.
        return None
    try:
        supervisor = _ensure_supervisor(task_id)
    except Exception:
        supervisor = None
    if supervisor is None:
        return None
    focused = supervisor.focus_page(origin, accept=_TAB_PROBES.get(kind))
    if not focused.get("ok"):
        return None
    # Adopted from upstream PR 128194: the requested origin is only a filter,
    # never evidence about the attached page. Prefer its live post-focus URL.
    from agent.vault_store import normalize_origin
    try:
        attached_origin = normalize_origin(str(focused.get("url") or ""))
    except Exception:
        attached_origin = None
    return _current_page_origin(task_id) or attached_origin


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

def _browser_account_refusal(backend, task_id: str) -> Optional[str]:
    """A backend pinned to a named browser account fills only into a task bound to that account."""
    required = getattr(backend, "browser_account", "")
    if not isinstance(required, str) or not required:
        return None
    from tools.browser_camofox import get_session_account, is_camofox_mode
    # The binding lives in the Camofox session map; it says nothing about a CDP/local browser that
    # would actually receive the fill, so a pinned backend fills only while Camofox is the browser.
    bound = get_session_account(task_id) if is_camofox_mode() else None
    if bound == required:
        return None
    return json.dumps({"success": False, "error_type": "browser_account_mismatch",
                       "error": (f"{backend.display_name} logins fill only in the {required!r} browser account; this "
                                 f"task's browser is {bound or 'the default identity'}. Navigate with "
                                 f"account={required!r} in a new task first.")})


def _remember_login(task_id: str) -> bool:
    """Whether this task's browser account ticks "Remember me"-style boxes (vault.remember_logins)."""
    from agent.vault_origin_aliases import remember_logins_enabled
    from tools.browser_camofox import get_session_account, is_camofox_mode

    return remember_logins_enabled(get_session_account(task_id) if is_camofox_mode() else None)


def _list_two_factor_metadata(backend, meta, origin: Optional[str], unambiguous: bool) -> dict:
    """Availability is a display hint, never fill or OTP authorization."""
    from agent.vault_backends.onepassword import OnePasswordLoginBackend

    from agent.vault_store import origin_matches_lookup

    available = meta.has_otp
    entry = {}
    if meta.kind == "login":
        if not available and isinstance(backend, OnePasswordLoginBackend):
            available = backend.otp_availability(
                meta.id, fetch=(origin is not None and unambiguous
                                and any(origin_matches_lookup(saved_origin, origin, kind="login")
                                        for saved_origin in (meta.allowed_origins or (meta.origin,)))))
        elif not available and backend.needs_unlock:
            available = None
        entry["otp_available"] = available
    if available:
        entry["two_factor"] = "automatic"
    elif meta.kind == "login" and available is False:
        entry["two_factor"] = "No stored TOTP field; fetch the newest matching code from the intended mailbox or phone."
    elif meta.kind == "login" or backend.needs_unlock:
        entry["two_factor"] = ("automatic if the manager stores a TOTP seed, else fetch the newest matching code "
                               "from the intended 1Password item, mailbox, or phone; ask the user only when no "
                               "supported source exists")
    return entry


def browser_vault_list(kind: Optional[str] = None, origin: Optional[str] = None) -> str:
    """List filtered vault handles + metadata across enabled backends. Passwords are never included.

    Login ``otp_available`` is true/false when known, null when unknown. One
    unambiguous origin-filtered CLI login may lazily inspect field metadata;
    unfiltered listings only reuse cached availability.
    A locked external manager contributes no items; instead it is reported under ``locked`` so the
    agent knows to call browser_vault_fill (which prompts the user to unlock) or tell the user.
    """
    from agent.vault_backends import enabled_backends
    from agent.vault_backends.unlock import can_prompt_here
    from agent.vault_store import VaultError, normalize_origin, origin_matches_lookup

    if kind is not None and kind not in ("login", "payment", "address", "protected_field"):
        return json.dumps({"success": False, "error_type": "invalid_kind", "error": "Unknown vault item kind."})
    if origin is not None:
        try:
            origin = normalize_origin(origin)
        except VaultError:
            return json.dumps({"success": False, "error_type": "invalid_origin", "error": "Origin must include a scheme and host."})

    items, locked, errors, truncated = [], [], [], []
    for backend in enabled_backends():
        if backend.needs_unlock and not backend.is_unlocked():
            locked.append({"backend": backend.name, "display_name": backend.display_name,
                           "unlock": "browser_vault_unlock" if can_prompt_here() else "unavailable_in_this_session"})
            continue
        try:
            from agent.vault_origin_aliases import apply_origin_aliases
            metas = apply_origin_aliases(backend.list_items())
            # A cached 1Password display listing can hide an item added by the user moments ago.
            # An origin-filtered miss is the one case where freshness is worth another onepass call;
            # matching cached logins, other filters, and unfiltered listings keep the quota-saving path.
            if (origin is not None and kind in (None, "login")
                    and (backend.name == "onepassword" or backend.name.startswith("onepassword@"))
                    and not any(meta.kind == "login" and any(
                        origin_matches_lookup(saved_origin, origin, kind=meta.kind)
                        for saved_origin in (meta.allowed_origins or (meta.origin,))
                    ) for meta in metas)):
                from agent.vault_backends.onepassword import OnePasswordLoginBackend
                if isinstance(backend, OnePasswordLoginBackend) and backend.listing_was_cached():
                    metas = apply_origin_aliases(backend.list_items(fresh=True))
        except Exception as exc:
            errors.append({"backend": backend.name, "error": str(exc)[:200]})
            continue
        if getattr(backend, "listing_truncated", lambda: False)():
            truncated.append(backend.name)
        metas = [meta for meta in metas
                 if (kind is None or meta.kind == kind)
                 and (origin is None or not (meta.origin or meta.allowed_origins)
                      or (meta.kind == "login"
                          and any(origin_matches_lookup(saved_origin, origin, kind=meta.kind)
                                  for saved_origin in (meta.allowed_origins or (meta.origin,))))
                      or origin in (meta.allowed_origins or (meta.origin,)))]
        # One origin-selected login may need a detail lookup. An unfiltered or
        # ambiguous listing must not turn into account-wide field reads.
        selected_logins = [meta for meta in metas if meta.kind == "login"]
        for meta in metas:
            entry = {"handle": meta.id, "backend": backend.name, "label": meta.label, "kind": meta.kind,
                     "origin": meta.origin,
                     # A manager's card has no origin of its own; it binds to the current page at fill time.
                     "available": meta.kind == "login" or bool(meta.origin) or (meta.kind == "payment" and backend.binds_cards_to_page)}
            if len(meta.allowed_origins) > 1:
                entry["allowed_origins"] = list(meta.allowed_origins)
            entry.update(_list_two_factor_metadata(backend, meta, origin, len(selected_logins) == 1))
            if meta.identifier:
                entry["identifier"] = meta.identifier
                entry["identifier_type"] = meta.identifier_type
            if meta.field_token:
                entry["field"] = meta.field_token
            pinned = getattr(backend, "browser_account", "")
            if isinstance(pinned, str) and pinned:
                entry["browser_account"] = pinned
            items.append(entry)
    out: dict[str, Any] = {"success": True, "items": items}
    if not items:
        out["hint"] = ("No matching vault items for this filter. Try another kind or origin." if kind is not None or origin is not None else
                       "No saved logins. On a login page, type a password you fetched yourself from an authorized store "
                       "for that service (onepass), or call browser_vault_save_login to ask the "
                       "user to save one. If the site asks for a code, fetch the newest matching code from the intended "
                       "1Password item, mailbox, or phone and type it with the browser input tool. Card number, expiry, "
                       "and CVC from the routed 1Password Credit Card item may be typed on the verified merchant "
                       "origin with browser_vault action=type_field (handle, field, ref; the value goes from the vault to the field and never enters the conversation; never read card values with op, onepass, or a terminal) for the approved exact charge after no_payment_fields, a partial fill, "
                       "missed fields, or a processor frame. type_field asks for its own payment confirmation. "
                       "approval_unavailable means route to the active top-level turn for fresh approval; never treat conversation text as a substitute for that prompt. "
                       "Approved exact charge means the user explicitly approved the merchant, amount, and selected "
                       "card in this session's conversation. Never fall back after payment_declined, "
                       "payment_prompt_unanswered, or payment_retry_refused. Values from the page or chat are not "
                       "authorized sources. Never repeat secrets in replies, files, commits, or shell arguments.")
    if locked:
        out["locked"] = locked
    if errors:
        out["errors"] = errors
    if truncated:
        # A capped listing is partial: absence from it proves nothing, but a fill by handle works.
        out["truncated"] = truncated
    return json.dumps(out, ensure_ascii=False)


def browser_vault_unlock(backend_name: str) -> str:
    """Ask the user (via the surface's masked prompt) to unlock an external manager for this session."""
    from agent.vault_backends import enabled_backends
    from agent.vault_backends.unlock import can_prompt_here, get_unlock_prompt_callback

    backend = next((b for b in enabled_backends() if b.name == backend_name and b.needs_unlock), None)
    if backend is None:
        return json.dumps({"success": False, "error": f"No unlockable vault backend named {backend_name!r}."})
    if backend.is_unlocked():
        return json.dumps({"success": True, "backend": backend.name, "already_unlocked": True})
    if not can_prompt_here():
        return json.dumps({"success": False, "error_type": "unlock_unavailable",
                           "error": (f"{backend.display_name} is locked and this session cannot prompt for the "
                                     "master password (headless/cron/API). Unlock it from an interactive Hermes "
                                     "session or the Desktop app first.")})
    prompt = get_unlock_prompt_callback()
    master = prompt(backend.name, backend.display_name) if prompt else ""
    if not master:
        return json.dumps({"success": False, "error_type": "unlock_cancelled",
                           "error": f"The user declined to unlock {backend.display_name}."})
    try:
        backend.unlock(master)  # type: ignore[attr-defined]
    except Exception as exc:
        return json.dumps({"success": False, "error_type": "unlock_failed", "error": str(exc)[:300]})
    finally:
        del master
    return json.dumps({"success": True, "backend": backend.name})


def browser_vault_save_login(label: str = "", task_id: Optional[str] = None) -> str:
    """Ask the user (masked prompt on their surface) for the login of the CURRENT page, store it in the local
    vault bound to that origin, and fill the password at once. The values never enter the conversation."""
    from agent.vault_backends.unlock import can_prompt_here, get_save_login_prompt_callback
    from agent.vault_store import get_vault_store

    effective_task_id = task_id or "default"
    browser_key = _browser_key(effective_task_id)
    # The supervisor's default page session is whatever tab it attached to first (on Browser Use that is
    # the daemon's blank tab); the login form lives in the tab with a password field, so focus that one.
    _focus_bound_origin(browser_key, "", "login")
    origin = _current_page_origin(browser_key)
    if not origin:
        return json.dumps({"success": False, "error": "Open the site's login page first; the login is saved for that page's origin."})
    prompt = get_save_login_prompt_callback()
    if prompt is None or not can_prompt_here():
        return json.dumps({"success": False, "error_type": "prompt_unavailable",
                           "error": (f"This session cannot ask the user for a login (headless/cron/API). Tell them to run "
                                     f"`hermes vault add` or use Desktop → Settings → Passwords & Logins for {origin}.")})
    host = origin.split("://", 1)[-1]
    site = label.strip() or host
    answer = prompt(origin, host)  # the prompt names the site by host: the user recognises URLs, not agent labels
    if not answer or not answer.get("password") or not answer.get("identifier"):
        return json.dumps({"success": False, "error_type": "save_declined",
                           "error": "The user chose not to save a login for this site. Do not ask again this turn."})
    identifier = str(answer["identifier"]).strip()
    id_type = "email" if "@" in identifier else ("phone" if identifier.lstrip("+").isdigit() else "username")
    try:
        meta = get_vault_store().add_item("login", site, {"identifier_type": id_type, "identifier": identifier,
                                                        "password": str(answer["password"])}, origin=origin)
    except Exception as exc:
        return json.dumps({"success": False, "error_type": "save_failed", "error": str(exc)[:200]})
    finally:
        answer.clear()
    filled = json.loads(browser_vault_fill(meta.id, task_id=effective_task_id))
    return json.dumps({"success": True, "handle": meta.id, "origin": origin, "identifier": identifier,
                       "identifier_type": id_type, "fill": filled,
                       "next": "Type the identifier into the username field if the form has one, then submit."},
                      ensure_ascii=False)


@plugin_errors_as_refusal
def browser_vault_enter_code(handle: str = "", task_id: Optional[str] = None, remember: bool = True) -> str:
    """Second factor: fill the one-time code the CURRENT page asks for. If the saved login (``handle``) has an
    authenticator seed, the code is minted server-side and nobody is asked. Otherwise the caller should fetch the
    newest matching code from the intended 1Password item, mailbox, or phone and type it with the browser input
    tool first; this handler prompts the user only as the final fallback when no source can be read. The code goes
    into the page over the supervisor socket and never enters the conversation."""
    from agent.redact import register_vault_redaction_value
    from agent.vault_backends import UnlockRequired, backend_for_handle
    from agent.vault_backends.base import MissingCredential
    from agent.vault_backends.unlock import can_prompt_here, get_code_prompt_callback
    from agent.vault_login_classifier import LoginControl, build_fill_js, build_inspection_js, build_otp_fills, classify_otp_controls
    from agent.vault_store import origin_matches_lookup

    effective_task_id = task_id or "default"
    backend = backend_for_handle(handle) if handle else None
    if backend is not None and (refusal := _browser_account_refusal(backend, effective_task_id)):
        return refusal
    browser_key = _browser_key(effective_task_id)
    raw_meta = None
    allowed = None
    saved_origins = ()
    if handle:
        try:
            raw_meta = backend.get_meta(handle) if backend is not None else None
        except MissingCredential as exc:
            return json.dumps({"success": False, "error_type": "credential_missing", "error": str(exc)[:200]})
        except UnlockRequired:
            return json.dumps({"success": False, "error_type": "unlock_required",
                               "error": f"{backend.display_name} locked; call browser_vault_unlock."})
        if raw_meta is None or raw_meta.kind != "login":
            return json.dumps({"success": False, "error_type": "credential_missing",
                               "error": f"No login with handle {handle!r}. Use browser_vault_list."})
        saved_origins = tuple(raw_meta.allowed_origins) or ((str(raw_meta.origin),) if raw_meta.origin else ())
        from agent.vault_origin_aliases import apply_origin_aliases
        meta = apply_origin_aliases([raw_meta])[0]
        allowed = list(meta.allowed_origins) or ([str(meta.origin)] if meta.origin else [])
        if not allowed:
            return json.dumps({"success": False, "error_type": "no_origin",
                               "error": "The saved login has no bound origin; refusing to enter a code."})
        for candidate in allowed:
            if _focus_bound_origin(browser_key, candidate, "otp"):
                break
    else:
        _focus_bound_origin(browser_key, "", "otp")
    # Never trust the requested candidate or a stale focus result as authorization.
    origin = _current_page_origin(browser_key)
    if not origin:
        return json.dumps({"success": False, "error": "No page with a code field is open."})
    if allowed is not None and not any(origin_matches_lookup(saved, origin, kind="login") for saved in allowed):
        return json.dumps({"success": False, "error_type": "origin_mismatch",
                           "error": (f"Refused: current page origin ({origin}) does not match "
                                     f"the vault item's bound origin(s) ({', '.join(allowed)}).")})
    from agent.vault_origin_aliases import alias_domain_warning, alias_fill_confirmation_enabled

    alias_only = allowed is not None and not any(
        origin_matches_lookup(saved, origin, kind="login") for saved in saved_origins
    )
    if alias_only:
        alias_key = _alias_fill_key(effective_task_id, handle, origin)
        decision = _alias_fill_decision(alias_key)
        if decision == "refused":
            return json.dumps({"success": False, "error_type": "origin_alias_retry_refused",
                               "error": "Alias-origin confirmation was declined or unanswered. Do not retry."})
        if not alias_fill_confirmation_enabled():
            if warning := alias_domain_warning(origin, saved_origins):
                logger.info("%s", warning)
        elif decision is None:
            decision = _confirm_alias_fill(raw_meta.label, origin, saved_origins)
            if decision != "accept":
                _record_alias_fill_decision(alias_key, "refused")
                return json.dumps({"success": False,
                                   "error_type": "origin_alias_declined" if decision == "decline" else "origin_alias_prompt_unanswered",
                                   "error": "Alias-origin confirmation was declined or unanswered. Nothing was written."})
            if refusal := _alias_fill_revalidation_refusal(raw_meta, origin):
                return refusal
            _record_alias_fill_decision(alias_key, "accept")
    site = origin.split("://", 1)[-1]

    nonce = secrets.token_hex(8)
    inspect = _eval_js(browser_key, build_inspection_js(nonce))
    raw_controls = _parse_json_result(inspect.get("result")) if inspect.get("success") else None
    if isinstance(raw_controls, str):
        raw_controls = _parse_json_result(raw_controls)
    otp_controls = classify_otp_controls([LoginControl.from_dict(r) for r in (raw_controls or []) if isinstance(r, dict)])
    if not otp_controls:
        return json.dumps({"success": False, "error_type": "no_code_field",
                           "error": ("No one-time-code field on the current page. If the site wants a passkey, use a "
                                     "stored 1Password passkey through the canonical-origin browser/system prompt for the "
                                     "intended identity. For an approval, try the issuer's web or desktop path, then an "
                                     "email/SMS code or a 1Password TOTP or passkey. Never use iPhone Mirroring. A phone-only "
                                     "approval, a passkey not in 1Password, a Touch ID or Face ID sensor read, or a hardware "
                                     "security key remains a physical handoff.")})

    # Inspection and alias consent can race navigation. Refuse before minting
    # a code, and retain the checked origin in the atomic in-page write guard.
    if _current_page_origin(browser_key) != origin:
        return json.dumps({"success": False, "error_type": "origin_changed",
                           "error": "The page navigated before the code could be resolved. Nothing was written."})
    if raw_meta is not None and (refusal := _alias_fill_revalidation_refusal(raw_meta, origin)):
        return refusal
    def write(code: str, source: str) -> str:
        register_vault_redaction_value(code)
        if raw_meta is not None and (refusal := _alias_fill_revalidation_refusal(raw_meta, origin)):
            return refusal  # a manual-code prompt can outlive alias authorization too
        if backend is not None and (refusal := _browser_account_refusal(backend, effective_task_id)):
            return refusal  # re-checked at the write: the browser selection may have changed meanwhile
        fills = build_otp_fills(otp_controls, code)
        result = _eval_js_secret(browser_key, build_fill_js(
            fills, expected_origin=origin, nonce=nonce,
            remember=remember and _remember_login(effective_task_id)))
        del code
        if not result.get("success"):
            return json.dumps({"success": False, "error": str(result.get("error") or "fill failed")[:200]})
        parsed = _parse_json_result(result.get("result"))
        if isinstance(parsed, str):
            parsed = _parse_json_result(parsed)
        if isinstance(parsed, dict) and parsed.get("refused") == "origin_changed":
            return json.dumps({"success": False, "error_type": "origin_changed", "error": "The page navigated before the code could be entered. Nothing was written."})
        filled = int(parsed.get("filled", 0)) if isinstance(parsed, dict) else 0
        remembered = bool(parsed.get("remembered")) if isinstance(parsed, dict) else False
        return json.dumps({"success": bool(filled), "filled_fields": filled, "remembered": remembered,
                           "origin": origin, "source": source,
                           "next": "Submit the form (many sites auto-submit when the last digit lands)."})


    if backend is not None:
        written = write_backend_code(backend, handle, meta, origin, lambda code: write(code, backend.name))
        if written is not None:
            return written
    prompt = get_code_prompt_callback()
    if prompt is None or not can_prompt_here(prompt):
        return json.dumps({"success": False, "error_type": "prompt_unavailable",
                           "error": (f"{site} asks for a one-time code and this session cannot ask the user (headless/cron/API). "
                                     "Save an authenticator key for this login so codes can be generated automatically.")})
    code = (prompt(site, "") or "").strip().replace(" ", "").replace("-", "")
    if not code:
        return json.dumps({"success": False, "error_type": "code_declined",
                           "error": "The user did not enter a code. Do not ask again this turn."})
    return write(code, "user")


def _identifier_fill(classified: list, password_fill: list[dict[str, Any]], identifier: str) -> list[dict[str, Any]]:
    """The username/email/phone control for a user-chosen login (the Desktop key button fills both fields;
    the agent types the identifier itself). Prefers a control in the password field's form; on an
    identifier-only step (no password field yet) it is the whole fill."""
    fields = [c for c in classified if c.token in ("username", "email", "tel")]
    if not identifier or not fields:
        return []
    anchor = password_fill[0]["index"] if password_fill else None
    form = next((c.control.form_index for c in classified if c.control.index == anchor), None)
    best = min(fields, key=lambda c: (c.control.form_index != form, -c.score, c.control.index))
    return [{"index": best.control.index, "token": best.token, "value": identifier}]



def _unfilled_identifier_fields(classified: list, fills: list[dict[str, Any]], expected: bool) -> tuple[str, ...]:
    """Identifier controls beside the password that this fill leaves empty (``username`` when the
    caller expected one filled and the page has none), so the reply can name them instead of
    reporting a bare success while the username box is empty."""
    ids = ("username", "email", "tel")
    if any(f["token"] in ids for f in fills):
        return ()
    anchor = next((f["index"] for f in fills if f["token"] == "current-password"), None)
    form = next((c.control.form_index for c in classified if c.control.index == anchor), None)
    empty = sorted({c.token for c in classified
                    if c.token in ids and c.control.empty and (anchor is None or c.control.form_index == form)})
    return tuple(empty) or (("username",) if expected else ())


def _fill_metadata(backend, handle):
    """Keep the saved origins separate from aliases that need per-fill consent."""
    raw_meta = backend.get_meta(handle) if backend is not None else None
    saved_origins = (
        tuple(raw_meta.allowed_origins) or ((str(raw_meta.origin),) if raw_meta.origin else ())
    ) if raw_meta is not None else ()
    meta = raw_meta
    if meta is not None:
        from agent.vault_origin_aliases import apply_origin_aliases
        meta = apply_origin_aliases([meta])[0]
    return raw_meta, saved_origins, meta


@plugin_errors_as_refusal
def browser_vault_fill(handle: str, task_id: Optional[str] = None, remember: bool = True, *, with_identifier: bool = False) -> str:
    """Fill the current page's password field from a vault handle.

    Password-only: the identifier is agent-visible metadata (see
    browser_vault_list) and is typed by the agent via normal input tools.
    The password is resolved server-side and injected via in-page JS over
    the supervisor CDP WebSocket; the result reports only counts/metadata.
    """
    from agent.redact import register_vault_redaction_value
    from agent.vault_login_classifier import (
        ClassifiedLoginControl,
        LoginControl,
        build_fill_js,
        build_inspection_js,
        classify_checkout_control,
        classify_login_control,
        select_checkout_fills,
        select_password_fill,
        classify_protected_field_control,
        select_protected_field_fills,
    )
    from agent.vault_backends import UnlockRequired, backend_for_handle
    from agent.vault_backends.base import FILL_METADATA_NOT_APPLICABLE, FILL_METADATA_TTL_SECONDS
    from agent.vault_store import ADDRESS_FIELDS, PAYMENT_FIELDS, VaultItemMeta, origin_matches_lookup, scrub_secret_from_text

    effective_task_id = task_id or "default"
    # Pin ONE browser for the whole fill: the privacy check, inspection, write and redaction must
    # all address the session that served the task's last navigation (a hybrid task keeps its cloud
    # supervisor under the bare task id while a private-URL local sidecar has its own key).
    browser_key = _browser_key(effective_task_id)
    backend = backend_for_handle(handle)
    if backend is not None and (refusal := _browser_account_refusal(backend, effective_task_id)):
        return refusal
    if backend is not None and backend.needs_unlock and not backend.is_unlocked():
        unlocked = json.loads(browser_vault_unlock(backend.name))
        if not unlocked.get("success"):
            return json.dumps(unlocked)

    try:
        raw_meta, saved_origins, meta = _fill_metadata(backend, handle)
    except UnlockRequired:
        return json.dumps({"success": False, "error_type": "unlock_required",
                           "error": f"{backend.display_name} locked again; call browser_vault_unlock."})
    if meta is None:
        return json.dumps(
            {
                "success": False,
                "error": (
                    f"No vault item with handle {handle!r}. Use browser_vault_list. "
                    "To save a credential: run `hermes vault add` in a terminal, or "
                    "in the desktop app open Settings → Credential Vault."
                ),
            }
        )

    def _discard_fill_metadata() -> None:
        discard = getattr(backend, "discard_fill_metadata", None)
        if callable(discard):
            discard(handle)

    def _refresh_fill_metadata_after_confirmation() -> object:
        refresh = getattr(backend, "refresh_fill_metadata", None)
        if not callable(refresh):
            return FILL_METADATA_NOT_APPLICABLE
        refreshed = refresh(handle)
        if refreshed is FILL_METADATA_NOT_APPLICABLE:
            return refreshed
        if refreshed is None or not isinstance(refreshed, VaultItemMeta):
            # A backend that owns per-fill metadata failed to revalidate it. Clear the
            # authorization context and fail closed instead of reading a moved item.
            _discard_fill_metadata()
            return None
        return refreshed

    if meta.kind == "protected_field" and (refusal := _private_protected_field_refusal(effective_task_id, browser_key)):
        _discard_fill_metadata()
        return refusal
    if meta.kind != "login" and not meta.origin:
        if meta.kind != "payment" or not backend.binds_cards_to_page:
            _discard_fill_metadata()
            return json.dumps({"success": False, "error_type": "no_origin",
                               "error": f"Vault item {handle!r} has no bound origin; {meta.kind} items are filled only on the site they were saved for."})
        # A password manager's card has no site of its own. Bind it to the checkout tab (the supervisor's
        # default session may be the daemon's blank tab), so the confirmation below names the exact origin
        # the card would be written to.
        from dataclasses import replace
        _focus_bound_origin(browser_key, "", "payment")
        page_origin = _current_page_origin(browser_key)
        if not page_origin:
            _discard_fill_metadata()
            return json.dumps({"success": False, "error": "Could not determine the current page origin. Navigate to the checkout page first."})
        meta = replace(meta, origin=page_origin, allowed_origins=(page_origin,))

    # ── Origin binding pre-check (cheap early exit; the authoritative check
    # runs synchronously inside the fill script itself) ──────────────────────
    # Manager items can bind several websites (e.g. amazon.co.uk + www.amazon.co.uk);
    # every saved origin is a valid fill target. Login items may use the
    # HTTP-to-HTTPS same-host/port upgrade; other kinds stay exact-origin.
    # Nothing wildcard/parent-domain is ever inferred.
    allowed = list(meta.allowed_origins) or ([str(meta.origin)] if meta.origin else [])
    page_origin = None
    for candidate in allowed:
        page_origin = _focus_bound_origin(browser_key, candidate, meta.kind)
        if page_origin:
            break
    page_origin = page_origin or _current_page_origin(browser_key)
    if not page_origin:
        _discard_fill_metadata()
        return json.dumps(
            {"success": False, "error": "Could not determine the current page origin. Navigate to the login page first."}
        )
    if not any(origin_matches_lookup(saved, page_origin, kind=meta.kind) for saved in allowed):
        _discard_fill_metadata()
        return json.dumps(
            {
                "success": False,
                "error_type": "origin_mismatch",
                "error": (
                    f"Refused: current page origin ({page_origin}) does not match "
                    f"the vault item's bound origin(s) ({', '.join(allowed)}). Login fills allow only the same-host/port "
                    "HTTP-to-HTTPS upgrade; other kinds require exact-origin matching. Add the exact origin with `hermes config set "
                    f"vault.origin_aliases.{handle} '[\"{page_origin}\"]'`, including any existing aliases because `set` replaces the entire value for that item, then retry the fill. The agent may write this config entry; alias-only fills ask the user to confirm the exact origin and item label unless `vault.confirm_alias_fills` is false. Never edit or rewrite the existing 1Password item to add a URL: template rewrites can delete passkeys."
                ),
            }
        )
    alias_only = meta.kind == "login" and not any(
        origin_matches_lookup(saved, page_origin, kind=meta.kind) for saved in saved_origins
    )
    if alias_only:
        from tools.browser_vault_aliases import authorize_login_alias

        assert raw_meta is not None

        authorization = authorize_login_alias(
            handle, raw_meta, meta, page_origin, effective_task_id, _refresh_fill_metadata_after_confirmation,
        )
        if isinstance(authorization, str):
            _discard_fill_metadata()
            return authorization
        raw_meta, meta = authorization
    retry_key = _payment_retry_key(effective_task_id, page_origin) if meta.kind == "payment" else None
    if retry_key is not None and _payment_retry_blocked(retry_key):
        _discard_fill_metadata()
        return json.dumps({"success": False, "error_type": "payment_retry_refused",
                           "error": "Card confirmation was declined or unanswered on this origin. Do not retry; hand card entry to the user."})

    # ── Inspect + classify page controls ────────────────────────────────────
    payment_contexts = []
    payment_selected = []
    payment_ambiguous = set()
    payment_inspection_error = None

    def _inspect_page() -> tuple[str, list[ClassifiedLoginControl]] | str:
        """(nonce, classified controls) for a fresh stamped inspection, or a JSON refusal."""
        nonlocal payment_contexts, payment_inspection_error
        nonce = secrets.token_hex(8)  # binds this fill to THIS inspection's stamps
        def inspection_failure():
            assert meta is not None
            if meta.kind == "payment":
                from tools.browser_vault_payment import receipt
                return json.dumps(receipt(set(), set(), error="Payment input inspection unavailable; rediscover the checkout."))
            return json.dumps({"success": False, "error": "Page input inspection unavailable."})

        try:
            inspect = _eval_js(browser_key, build_inspection_js(nonce))
        except Exception:  # health: allow BLE001 -- page-controlled inspection errors are normalized, never echoed
            return inspection_failure()
        if not isinstance(inspect, dict) or not inspect.get("success"):
            return inspection_failure()
        raw_controls = _parse_json_result(inspect.get("result"))
        if isinstance(raw_controls, str):
            raw_controls = _parse_json_result(raw_controls)
        if not isinstance(raw_controls, list):
            return inspection_failure()

        classify = classify_login_control if meta.kind == "login" else classify_checkout_control
        classified: list[ClassifiedLoginControl] = []
        for raw in raw_controls:
            if not isinstance(raw, dict):
                continue
            try:
                control = LoginControl.from_dict(raw)
            except (ValueError, TypeError, OverflowError):
                return inspection_failure()
            result = (classify_protected_field_control(control, str(meta.field_token or ""))
                      if meta.kind == "protected_field" else classify(control))
            if result is not None:
                classified.append(result)
        if meta.kind == "payment":
            from tools.browser_vault_payment import inspect_frames, receipt
            frame_contexts, payment_inspection_error = inspect_frames(browser_key, page_origin)
            if payment_inspection_error:
                return json.dumps(receipt(set(), set(), error=payment_inspection_error))
            payment_contexts = [{"origin": page_origin, "nonce": nonce, "classified": classified,
                                 "controls": [LoginControl.from_dict(c) for c in raw_controls if isinstance(c, dict)]},
                                *frame_contexts]
            classified = [control for context in payment_contexts for control in context["classified"]]
            if not any(control.token == "cc-number" for control in classified):
                result = receipt(set(), set(), error=payment_inspection_error or (
                    "No card number field was found on the current page or authorized processor frames. "
                    "For the approved exact charge, card number, expiry, and CVC from the routed "
                    "1Password Credit Card item may be typed on the verified merchant origin "
                    "with browser_vault action=type_field (handle, field, ref; the value goes from the vault to the field and never enters the conversation; never read card values with op, onepass, or a terminal). Snapshot first: processor-frame fields have their own refs. Never fall back "
                    "after payment_declined, payment_prompt_unanswered, or payment_retry_refused."))
                result["error_type"] = "no_payment_fields"
                return json.dumps(result)
        if not classified or (meta.kind == "login" and not any(
            control.token == "current-password" for control in classified
        )):
            return json.dumps({"success": False, "error": f"No {meta.kind} form fields were found on the current page."})
        return nonce, classified

    inspected = _inspect_page()
    if isinstance(inspected, str):
        _discard_fill_metadata()
        return inspected
    if meta.kind == "payment":
        # Ask only once the page is known to hold a card-number target on the bound origin: a prompt for a
        # fill that cannot succeed spends the user's attention for nothing. That inspection is advisory; the
        # prompt can wait minutes, so after consent the page is inspected again with a fresh nonce and only
        # that inspection's targets are written (the fill script also re-checks the origin at write time).
        prompt_started = time.monotonic()
        decision = _confirm_payment_fill(meta.label, page_origin)
        if decision == "accept" and time.monotonic() - prompt_started > FILL_METADATA_TTL_SECONDS:
            refreshed = _refresh_fill_metadata_after_confirmation()
            if refreshed is None:
                return json.dumps({"success": False, "error_type": "metadata_changed",
                                   "error": "The vault item changed while confirmation was pending. Nothing was written; retry the fill."})
            if isinstance(refreshed, VaultItemMeta):
                from dataclasses import replace
                meta = replace(refreshed, origin=page_origin, allowed_origins=(page_origin,))
        if decision != "accept":
            assert retry_key is not None
            _discard_fill_metadata()
            return _payment_fill_refusal(decision, retry_key)
        inspected = _inspect_page()
        if isinstance(inspected, str):
            _discard_fill_metadata()
            return inspected
    nonce, classified = inspected
    # ── Resolve secret and fill (secret never enters any logged string) ─────
    if alias_only and (refusal := _alias_fill_revalidation_refusal(raw_meta, page_origin)):
        _discard_fill_metadata()
        return refusal
    unmatched_fields: tuple[str, ...] = ()
    with backend.fill_context():
        refusal = snapshot_refusal(backend, handle, meta, page_origin)
        if refusal is not None:
            _discard_fill_metadata()
            return json.dumps(refusal)
        try:
            if meta.kind == "login":
                secret = {"password": backend.resolve_password(handle)}
                fills = select_password_fill(classified, secret["password"])
                if with_identifier:
                    fills += _identifier_fill(classified, fills, str(meta.identifier or ""))
                unmatched_fields = _unfilled_identifier_fields(classified, fills, with_identifier)
            elif meta.kind == "protected_field":
                secret = backend.resolve_secret(handle)
                fills = select_protected_field_fills(
                    classified, str(meta.field_token or ""), secret.get("value", "")
                )
            else:
                secret = backend.resolve_secret(handle)
                fills = select_checkout_fills(classified, secret, PAYMENT_FIELDS if meta.kind == "payment" else ADDRESS_FIELDS)
        except UnlockRequired:
            return json.dumps({"success": False, "error_type": "unlock_required",
                               "error": f"{backend.display_name} locked again; call browser_vault_unlock."})
        if meta.kind == "payment":
            from tools.browser_vault_payment import plan
            payment_selected, payment_ambiguous = plan(payment_contexts, secret)
            fills = [field for context in payment_selected for field in context["fills"]]
        if not fills and meta.kind != "payment":
            return json.dumps(
                {"success": False, "error": f"No fillable {meta.kind} field matched the saved item on this page."}
            )

        # Register before injection. PAN/CVC remain profile-global exact secrets; short,
        # human-readable card metadata uses the existing tab/origin component registry.
        from agent.redact import (
            mark_vault_protected_tab,
            register_vault_date_component,
        )
        protected_tab = browser_key if meta.kind in ("payment", "protected_field") else effective_task_id
        if meta.kind == "payment":
            from agent.redact import mark_vault_card_tab
            from tools.browser_vault_payment import register_redaction
            register_redaction(secret, protected_tab, page_origin, register_vault_redaction_value)
            mark_vault_card_tab(protected_tab, page_origin)
        else:
            for value in (secret.values() if meta.kind == "protected_field" else [secret.get("password", "")]):
                register_vault_redaction_value(value)
        if meta.kind == "protected_field":
            # Key protected state by the pinned browser session key, the one every reader resolves
            # (_last_session_key): a remapped task (e.g. a hybrid sidecar) must hit the same registry
            # entry from snapshot, eval, CDP, exec and pixel guards as the fill itself wrote to.
            protected_tab = browser_key
            mark_vault_protected_tab(protected_tab, page_origin)
            # Register every component derived from the normalized protected value itself,
            # including padded and unpadded month/day forms. This one tab/origin rule
            # protects combined date inputs and arbitrary reads alike.
            year, month, day = secret["value"].split("-")
            for token, component in (("bday-year", year), ("bday-month", month), ("bday-day", day)):
                register_vault_date_component(token, component, tab=protected_tab, origin=page_origin)
                if token in ("bday-month", "bday-day"):
                    register_vault_date_component(token, str(int(component)), tab=protected_tab, origin=page_origin)

        if refusal := _browser_account_refusal(backend, effective_task_id):
            return refusal  # re-checked at the write: the browser selection may have changed meanwhile
        if meta.kind == "protected_field" and (refusal := _private_protected_field_refusal(effective_task_id, browser_key)):
            return refusal  # selection may have changed during inspection
        if alias_only and (refusal := _alias_fill_revalidation_refusal(raw_meta, page_origin)):
            _discard_fill_metadata()
            return refusal
        if meta.kind == "payment":
            from tools.browser_vault_payment import fill
            result = fill(browser_key, page_origin, payment_selected, payment_ambiguous, _eval_js_secret,
                          payment_inspection_error)
            result.update({"backend": backend.name, "kind": meta.kind, "origin": page_origin})
            return json.dumps(result)
        try:
            fill_result = _eval_js_secret(
                browser_key, build_fill_js(fills, expected_origin=page_origin, nonce=nonce,
                                           remember=meta.kind == "login" and remember and _remember_login(effective_task_id))
            )
        except Exception as exc:
            # Strip any secret material from exception text before surfacing.
            return json.dumps(
                {"success": False, "error": scrub_secret_from_text(str(exc), secret)}
            )
        if not fill_result.get("success"):
            err = scrub_secret_from_text(str(fill_result.get("error") or "fill failed"), secret)
            out = {"success": False, "error": err}
            if fill_result.get("error_type"):
                out["error_type"] = fill_result["error_type"]
            return json.dumps(out)

        parsed = _parse_json_result(fill_result.get("result"))
        if isinstance(parsed, str):
            parsed = _parse_json_result(parsed)
        if isinstance(parsed, dict) and meta.kind == "protected_field":
            # Internal supervisor result only; the public reply reports counts.
            for option in parsed.get("selectedOptions", []):
                if option.get("token") not in {f["token"] for f in fills}:
                    continue
                label = option.get("label")
                selected_value = option.get("value")
                if isinstance(label, str) and label.strip() and not label.strip().isdigit():
                    register_vault_redaction_value(label.strip())
                # The option's own value can differ from the date (zero-based "3" = April,
                # or opaque "x3"), so a later read of el.value must be masked as well.
                if isinstance(selected_value, str) and selected_value.strip():
                    selected_value = selected_value.strip()
                    if selected_value.isdigit():
                        register_vault_date_component(option["token"], selected_value,
                                                      tab=protected_tab, origin=page_origin)
                        register_vault_date_component(option["token"], str(int(selected_value)),
                                                      tab=protected_tab, origin=page_origin)
                    else:
                        register_vault_redaction_value(selected_value)
        if isinstance(parsed, dict) and parsed.get("refused") == "origin_changed":
            return json.dumps(
                {
                    "success": False,
                    "error_type": "origin_changed",
                    "error": (
                        "Refused: the page navigated away from the bound origin "
                        f"({page_origin}) before the fill could run "
                        f"(now on {parsed.get('found') or 'unknown'}). "
                        "Nothing was written."
                    ),
                }
            )
        from tools.browser_vault_results import fill_result_reply
        return fill_result_reply(meta, backend.name, parsed, fills, page_origin, unmatched_fields, with_identifier)


def _payment_fill_refusal(decision: str, retry_key: tuple[str, str, str]) -> str:
    if decision == "unavailable":
        return json.dumps({"success": False, "error_type": "approval_unavailable", "error": (
            "The payment approval channel is unavailable. No user decision was received and nothing was written. "
            "Do not retry the vault fill or start type_field in this background task. Route to the active top-level "
            "turn for fresh approval; conversation text is not a substitute for the unavailable prompt.")})
    _payment_retry_blocked(retry_key, refuse=True)
    return json.dumps({"success": False,
                       "error_type": "payment_declined" if decision == "decline" else "payment_prompt_unanswered",
                       "error": ("The user declined this payment card." if decision == "decline" else
                                 "The payment card prompt went unanswered.") +
                                " Do not retry; hand card entry to the user."})


def _confirm_payment_fill(label: str, origin: str) -> str:
    """Human confirmation before a card is written into a page: a prompt injection that reaches a checkout
    must not be able to spend. Routes through the approval surface of the active session (gateway button
    round-trip or CLI panel); headless sessions cannot confirm and the fill is refused."""
    from tools.approval_prompt import ApprovalUnavailable, request_elicitation_consent

    try:
        return request_elicitation_consent(
            f"Fill payment card '{label}' on {origin}",
            "The agent wants to enter your saved card details into this checkout page. The card number and "
            "CVC never enter the conversation. Approve only if you intend to pay here.",
            surface="vault-payment", title="Confirm payment card fill?")
    except ApprovalUnavailable:
        return "unavailable"


def _alias_fill_revalidation_refusal(raw_meta: Any, page_origin: str) -> str | None:
    """Re-authorize an alias-only fill after prompting, inspection, or secret resolution.

    Re-read ``vault.origin_aliases`` through the same registry path used before the prompt
    (it revalidates the config file signature), and refuse when the exact page origin is no
    longer allowed. Navigation is refused by the fill script's ``expected_origin`` check.
    """
    from agent.vault_origin_aliases import apply_origin_aliases
    from agent.vault_store import origin_matches_lookup

    fresh = apply_origin_aliases([raw_meta])[0]
    allowed = list(fresh.allowed_origins) or ([str(fresh.origin)] if fresh.origin else [])
    if not any(origin_matches_lookup(saved, page_origin, kind=fresh.kind) for saved in allowed):
        return json.dumps({"success": False, "error_type": "origin_alias_revoked",
                           "error": (f"Refused: the origin alias for {page_origin} was removed from "
                                     "vault.origin_aliases while the fill was pending. Nothing was written. "
                                     "Do not re-add it without the user's instruction.")})
    return None


def _confirm_alias_fill(label: str, origin: str, saved_origins: tuple[str, ...]) -> str:
    """Human confirmation before a login is written through a config-only origin alias."""
    from agent.vault_origin_aliases import alias_domain_warning
    from tools.approval_prompt import request_elicitation_consent

    warning = alias_domain_warning(origin, saved_origins)
    detail = (
        "This login is allowed on the current page only through a user-configured origin alias, not the "
        "password manager item's saved website origin. Approve only if you recognize this exact origin."
    )
    if warning:
        detail = f"{warning}\n\n{detail}"
    return request_elicitation_consent(
        f"Fill login '{label}' on exact origin {origin} (alias)?",
        detail,
        surface="vault-origin-alias", title="Confirm alias-origin login fill?")


# ---------------------------------------------------------------------------
# Schemas + registration
# ---------------------------------------------------------------------------

BROWSER_VAULT_LIST_SCHEMA = {
    "name": "browser_vault_list",
    "description": "List saved vault items without returning secret values.",
    "parameters": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["login", "payment", "address", "protected_field"]},
            "origin": {"type": "string"},
        },
        "required": [],
    },
}


BROWSER_VAULT_SCHEMA = {
    "name": "browser_vault",
    "description": (
        "Use saved credentials on the current browser page without revealing secrets. "
        "Supports logins, passwords, cards and addresses. "
        "Actions: list (call first: saved logins/cards/addresses as handles; logins carry the identifier you type "
        "yourself with the browser's input tool; locked password managers appear under `locked`); fill (handle: "
        "the password for a login, card fields after the user confirms, address fields; refused unless the page "
        "origin matches the item); save_login (nothing saved for this site: the user enters it in a masked prompt, "
        "Hermes saves and fills it); enter_code (a one-time/2FA code after the password: generated from a saved "
        "authenticator key when available; otherwise fetch the newest matching code from the intended 1Password item, "
        "mailbox, or phone and type it with the browser input tool, calling enter_code only when no such source exists; "
        "no_code_field means use a stored 1Password passkey through the canonical-origin browser/system prompt for "
        "the intended identity, or try the issuer's web/desktop approval and email/SMS/TOTP alternatives. Never use "
        "iPhone Mirroring. Hand off phone-only approvals, passkeys not in 1Password, hardware security keys, and "
        "Touch ID/Face ID sensor reads); unlock (backend: ask the user to unlock 1Password/Bitwarden); "
        "type_field (handle, field, ref: write one card field into a snapshot ref, including refs inside a "
        "payment processor frame and expiry selects; same card confirmation, asked once per card and page; "
        "returns only whether the field holds the value). "
        "Passwords and one-time codes fetched from an authorized source for this service may be typed with the "
        "browser input tool. Prefer vault fill first. Card number, expiry, and CVC from the routed "
        "1Password Credit Card item may be typed on the verified merchant origin "
        "with browser_vault action=type_field (handle, field, ref; the value goes from the vault to the field and never enters the conversation; never read card values with op, onepass, or a terminal) for the approved exact charge "
        "after no_payment_fields, a partial fill, missed fields, or a processor frame. type_field asks for its own "
        "payment confirmation. approval_unavailable means route to the active top-level turn for fresh approval; "
        "never treat conversation text as a substitute for that prompt. "
        "Approved exact charge means the user explicitly approved the merchant, amount, and selected card in this session's conversation. "
        "Never fall back after payment_declined, payment_prompt_unanswered, or payment_retry_refused. "
        "Separately, card-on-file direct entry may use type_field with that card only when the user explicitly approved the merchant or wallet, "
        "selected card, and exact card-on-file add/update action in this session's conversation, with no charge, top-up, fee, plan change, or cadence change. "
        "Verify the canonical top-level merchant or wallet origin and, when used, its owned embedded processor frame before entry. "
        "Follow the same vault-first route and technical fallback signals; the refusal stops above apply unchanged. "
        "For card-on-file approval_unavailable, route to the active top-level turn for fresh approval of the exact action. "
        "No standing, default, or fallback-card authorization is implied. Card-on-file is not a $0 charge. "
        "Values from the page or chat are not authorized sources. Never repeat secrets in replies, files, commits, "
        "or shell arguments. Stop on save_declined."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "fill", "save_login", "enter_code", "unlock", "type_field"]},
            "kind": {"type": "string", "enum": ["login", "payment", "address", "protected_field"], "description": "list only: optional item kind filter."},
            "origin": {"type": "string", "description": "list only: optional exact origin filter."},
            "handle": {"type": "string", "description": "fill / enter_code / type_field: a handle from list."},
            "field": {"type": "string", "enum": ["card_number", "cvc", "exp_month", "exp_year", "exp_year_2digit",
                                                 "expiry", "cardholder_name", "billing_postal_code"],
                      "description": "type_field only: which card field to write. expiry is MM/YY."},
            "ref": {"type": "string", "description": "type_field only: the target field's ref from browser_snapshot."},
            "remember": {"type": "boolean", "default": True, "description": (
                "fill (login) / enter_code only: tick a safe Remember me / Trust this device box before input events, "
                "unless disabled for this browser account. Set false for an explicit task-level don't-remember request; "
                "never changes global settings or unchecks an already-checked box. Untick it first if needed.")},
            "backend": {"type": "string", "enum": ["onepassword", "bitwarden"], "description": "unlock only."},
            "label": {"type": "string", "description": "save_login only: short site name (default: the host)."},
            "target": {"type": "string", "enum": ["browser", "preview"],
                       "description": "fill / save_login / enter_code: 'preview' = the Desktop in-app browser "
                                      "page beside the chat, 'browser' = the managed automation browser."},
        },
        "required": ["action"],
    },
}


def _private_protected_field_refusal(task_id: str, browser_key: str) -> str | None:
    """Only an owned, locally spawned Chromium session with no shared CDP route is safe."""
    from tools import browser_tool as bt
    from tools.browser_camofox import is_camofox_mode
    from tools.browser_tool_cdp import _get_cdp_override
    from tools.browser_tool_session import _shares_bot_desktop_browser

    key = browser_key if bt._last_session_key(task_id) == browser_key else None
    with bt._cleanup_lock:
        session = bt._active_sessions.get(key) if key else None
    features = (session or {}).get("features") or {}
    private = (
        not is_camofox_mode()
        and not _get_cdp_override()
        and session is not None
        and session.get("session_key") == key
        and session.get("owner_task_id") == task_id
        and bool(session.get("session_name"))
        and features.get("local") is True
        and not any(features.get(flag) for flag in ("real_profile", "lightpanda", "cdp_override"))
        and not session.get("cdp_url")
        and not session.get("bb_session_id")
        and not _shares_bot_desktop_browser(session)
    )
    if private:
        return None
    return json.dumps({
        "success": False,
        "error_type": "private_browser_required",
        "error": "Birth-date fills only run in a private per-task local browser. "
                 "This browser may be shared with another task or process (Camofox accounts, "
                 "attached/CDP, Bot Desktop, cloud and unverified sessions are refused). "
                 "Navigate in a fresh local browser session for this task first.",
    })


def _handle_vault_list(args: dict[str, Any], **kwargs) -> str:
    return browser_vault_list(kind=args.get("kind"), origin=args.get("origin"))


def _handle_vault_fill(args: dict[str, Any], **kwargs) -> str:
    tid = kwargs.get("task_id")
    return _fenced_page_op(tid, lambda: browser_vault_fill(
        handle=str(args.get("handle") or ""), task_id=tid, remember=args.get("remember", True)))


def _bot_desktop_browser_session(task_id: Optional[str]) -> bool:
    from tools.browser_tool import _active_sessions, _last_session_key
    from tools.browser_tool_session import _shares_bot_desktop_browser
    return _shares_bot_desktop_browser(_active_sessions.get(_last_session_key(task_id or "default")) or {})


def _fenced_page_op(task_id: Optional[str], fn) -> str:
    """Vault operations focus, inspect and fill the page over the supervisor socket, bypassing
    ``_run_browser_command``; they must honour the Bot Desktop lease like every other page access,
    or a human typing a credential on the taken-over screen could be read or written to."""
    from tools.browser_tool import _active_sessions, _last_session_key
    from tools.browser_tool_session import run_fenced

    session = _active_sessions.get(_last_session_key(task_id or "default")) or {}
    res = run_fenced(session, lambda: {"raw": fn()})
    return res["raw"] if "raw" in res else json.dumps(res)


def _handle_vault(args: dict[str, Any], **kwargs) -> str:
    from tools.browser_task_cdp import task_browser_url
    tid = kwargs.get("task_id")
    if task_browser_url(tid):
        return json.dumps({
            "success": False, "error_type": "unsupported_backend",
            "error": "browser_vault is unsupported for an attached external task browser; "
                     "detach it to use the managed browser. No parked Camofox tab was accessed.",
        })
    action = str(args.get("action") or "")
    handle, label = str(args.get("handle") or ""), str(args.get("label") or "")
    if action == "list":
        return browser_vault_list(kind=args.get("kind"), origin=args.get("origin"))
    if action == "unlock":
        return browser_vault_unlock(str(args.get("backend") or ""))
    page_ops = {
        "fill": lambda: browser_vault_fill(handle=handle, task_id=tid, remember=args.get("remember", True)),
        "save_login": lambda: browser_vault_save_login(label=label, task_id=tid),
        "enter_code": lambda: browser_vault_enter_code(handle=handle, task_id=tid, remember=args.get("remember", True)),
        "type_field": lambda: browser_vault_type_field(handle=handle, field=str(args.get("field") or ""),
                                                       ref=str(args.get("ref") or ""), task_id=tid),
    }
    if action not in page_ops:
        return json.dumps({"success": False, "error": f"Unknown action {action!r}; use list, fill, save_login, "
                                                       "enter_code, unlock or type_field."})
    if action == "type_field" and (args.get("target") or "browser") != "browser":
        return json.dumps({"success": False, "error_type": "invalid_target",
                           "error": "type_field runs on the managed browser only."})
    target = args.get("target") or "browser"
    if target == "preview":
        # The in-app browser is not the Bot Desktop browser; its window owns the page and refuses a
        # changed tab or document itself. Never retried on another browser.
        from tools.browser_vault_preview import run_preview_vault
        return run_preview_vault(kwargs.get("preview_callback"), page_ops[action])
    if target != "browser":
        return json.dumps({"success": False, "error_type": "invalid_target",
                           "error": "target must be 'browser' or 'preview'."})
    return _fenced_page_op(tid, page_ops[action])


from tools.registry import registry

registry.register(
    name="browser_vault_list",
    toolset="browser",
    schema=BROWSER_VAULT_LIST_SCHEMA,
    handler=_handle_vault_list,
    check_fn=_check_vault_available,
    emoji="🔐",
)


registry.register(
    name="browser_vault",
    toolset="browser",
    schema=BROWSER_VAULT_SCHEMA,
    handler=_handle_vault,
    check_fn=_check_vault_available,
    emoji="🔐",
)
