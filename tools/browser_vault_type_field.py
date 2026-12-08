"""browser_vault action=type_field: type one card field from a vault handle into a snapshot ref.

The route for card fields the page-wide fill cannot reach (a processor frame it does not
recognize, a split or ambiguous widget, a select). The value goes from the vault backend to
the Camofox ``mode=protected`` type route and never enters model context, logs, or the
returned receipt. Camofox enforces the frame boundary: the top-level page must be the bound
merchant origin, and the ref's document must be that origin or an allowed processor frame.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Optional

from hermes_constants import hermes_home_key
from tools.browser_vault_context import plugin_errors_as_refusal

logger = logging.getLogger(__name__)

# field → (accepted checkout tokens of the target ref, value builder)
_FIELDS: dict[str, tuple[frozenset[str], Any]] = {
    "card_number": (frozenset({"cc-number"}), lambda s: "".join(ch for ch in s["card_number"] if ch.isdigit())),
    "cvc": (frozenset({"cc-csc"}), lambda s: s["cvc"]),
    "exp_month": (frozenset({"cc-exp-month", "cc-exp"}), lambda s: f"{int(s['exp_month']):02d}"),
    "exp_year": (frozenset({"cc-exp-year", "cc-exp"}), lambda s: s["exp_year"]),
    "exp_year_2digit": (frozenset({"cc-exp-year", "cc-exp"}), lambda s: s["exp_year"][-2:]),
    "expiry": (frozenset({"cc-exp"}), lambda s: f"{int(s['exp_month']):02d}/{s['exp_year'][-2:]}"),
    "cardholder_name": (frozenset({"cc-name"}), lambda s: s["cardholder_name"]),
    "billing_postal_code": (frozenset({"postal-code"}), lambda s: s["billing_postal_code"]),
}
FIELDS = tuple(_FIELDS)

# One confirmation covers a contiguous sequence of fields for the same card on the same page.
# Any activity refreshes the window, so an abandoned session must confirm again even when an
# absolute first-fill deadline has already passed.
_CONSENT_TTL_SECONDS = 600
_consents: dict[tuple[str, str, str, str], float] = {}
_consents_lock = threading.Lock()

_FAILED = "Protected card entry failed; take a fresh snapshot and retry with the current ref."
# The companion's reply codes for its protected route; any other string is collapsed to the
# generic failure so a page-controlled payload cannot put arbitrary text in error_type.
_COMPANION_CODES = frozenset({"stale_refs", "protected_type_refused", "protected_type_failed"})


def _refuse(error_type: str, error: str) -> str:
    return json.dumps({"success": False, "error_type": error_type, "error": error})


def _consented(key: tuple[str, str, str, str]) -> bool:
    now = time.monotonic()
    with _consents_lock:
        for old, last_seen in list(_consents.items()):
            if now - last_seen > _CONSENT_TTL_SECONDS:
                del _consents[old]
        if key not in _consents:
            return False
        _consents[key] = now
        return True


def _remember_consent(key: tuple[str, str, str, str]) -> None:
    with _consents_lock:
        _consents[key] = time.monotonic()


def _target_token(ref: str, tree: str) -> str:
    from tools.browser_tool_typing import _typed_card_token
    return _typed_card_token(ref, tree)


def _protected_post(browser_key: str, ref: str, text: str, origin: str,
                    tokens: frozenset[str]) -> dict[str, Any] | str:
    """POST the value to Camofox's protected type route; the reply or a sanitized refusal.

    The ref must be a checkout field of the requested kind in the current snapshot, so a card
    number can never land in a merchant's free-text field because of a stale or wrong ref."""
    import requests

    from tools import browser_camofox as camofox

    with camofox.task_server(browser_key):
        session, blocked = camofox._require_tab(browser_key, "type")
        if blocked:
            return blocked
        try:
            tree = camofox._snapshot_data(session).get("snapshot", "")
        except Exception:  # health: allow BLE001 -- page-controlled snapshot failure is a fixed refusal
            return _refuse("snapshot_unavailable", "Could not read the page to verify the target ref.")
        if not isinstance(tree, str):
            return _refuse("snapshot_unavailable", "Could not read the page to verify the target ref.")
        if _target_token(ref, tree) not in tokens:
            return _refuse("ref_not_card_field",
                           "That ref is not a card field of this kind in the current snapshot. "
                           "Snapshot again and pass the matching field's ref.")
        # Re-probe in-repo immediately before the write: the approval and the ref check above were
        # taken against `origin`, so a navigation between them and this POST must not carry the card.
        from tools import browser_vault_tool as vault
        if vault._current_page_origin(browser_key) != origin:
            return _refuse("origin_changed",
                           "The page origin changed before the card was written. Navigate back to the "
                           "approved checkout, take a fresh snapshot, and confirm again.")
        body = {"userId": session["user_id"], "ref": ref, "text": text, "mode": "protected", "merchantOrigin": origin}
        try:
            response = camofox._request("post", camofox._tab_path(session, "type"), json=body)
            reply = response.json()
        except requests.HTTPError as exc:  # never chain: the request carries the value
            status = getattr(exc.response, "status_code", None)
            try:
                payload = exc.response.json() if exc.response is not None else {}
            except ValueError:
                payload = {}
            if status == 400 and "mode must be" in str(payload.get("error", "")):
                return _refuse("unsupported_capability",
                               "The Camofox companion has no protected type route; update it before retrying.")
            code = payload.get("code")
            known = code if isinstance(code, str) and code in _COMPANION_CODES else "protected_type_failed"
            return _refuse(known, _FAILED)
        except Exception:  # health: allow BLE001 -- transport errors may retain the secret request body
            return _refuse("protected_type_failed", _FAILED)
        if not isinstance(reply, dict):
            return _refuse("protected_type_failed", _FAILED)
        return reply


class _Refused(Exception):
    """A finished refusal payload; raised so each phase stays a straight line."""

    def __init__(self, payload: str) -> None:
        super().__init__("refused")
        self.payload = payload


def _card_backend(handle: str, effective_task_id: str):
    """The unlocked backend and payment metadata for ``handle``, or a refusal."""
    from agent.vault_backends import UnlockRequired, backend_for_handle
    from tools import browser_vault_tool as vault

    backend = backend_for_handle(handle)
    if backend is None:
        raise _Refused(_refuse("unknown_handle", f"No vault item with handle {handle!r}. Use browser_vault action=list."))
    if refusal := vault._browser_account_refusal(backend, effective_task_id):
        raise _Refused(refusal)
    if backend.needs_unlock and not backend.is_unlocked():
        unlocked = json.loads(vault.browser_vault_unlock(backend.name))
        if not unlocked.get("success"):
            raise _Refused(json.dumps(unlocked))
    try:
        _raw, _saved, meta = vault._fill_metadata(backend, handle)
    except UnlockRequired:
        raise _Refused(_refuse("unlock_required", f"{backend.display_name} locked again; call browser_vault action=unlock."))
    if meta is None or meta.kind != "payment":
        raise _Refused(_refuse("not_a_card", "type_field takes a payment card handle from browser_vault action=list."))
    return backend, meta


def _authorize(backend, handle: str, meta, browser_key: str, effective_task_id: str):
    """Bind the card to the current page and take the payment confirmation (once per card and page)."""
    from agent.vault_store import origin_matches_lookup
    from tools import browser_vault_tool as vault

    page_origin = vault._current_page_origin(browser_key)
    if not page_origin:
        raise _Refused(_refuse("no_origin", "Could not determine the current page origin. Navigate to the checkout first."))
    allowed = list(meta.allowed_origins) or ([str(meta.origin)] if meta.origin else [])
    if allowed and not any(origin_matches_lookup(saved, page_origin, kind="payment") for saved in allowed):
        raise _Refused(_refuse("origin_mismatch", f"Refused: {page_origin} is not this card's saved origin."))
    if not allowed and not backend.binds_cards_to_page:
        raise _Refused(_refuse("no_origin", f"Vault item {handle!r} has no bound origin."))
    retry_key = vault._payment_retry_key(effective_task_id, page_origin)
    if vault._payment_retry_blocked(retry_key):
        raise _Refused(_refuse("payment_retry_refused",
                               "Card confirmation was declined or unanswered on this origin. "
                               "Do not retry; hand card entry to the user."))
    consent_key = (hermes_home_key(), browser_key, handle, page_origin)
    if not _consented(consent_key):
        decision = vault._confirm_payment_fill(meta.label, page_origin)
        if decision != "accept":
            raise _Refused(vault._payment_fill_refusal(decision, retry_key))
        _remember_consent(consent_key)
    if not allowed:
        from dataclasses import replace
        meta = replace(meta, origin=page_origin, allowed_origins=(page_origin,))
    return page_origin, meta


def _register(secret, field: str, value: str, browser_key: str, page_origin: str) -> None:
    """Register before the write so no later browser output can echo the value, and mark the
    session so pixel captures are refused while the card is on the page."""
    from agent.redact import mark_vault_card_tab, register_vault_card_component, register_vault_redaction_value
    from tools.browser_vault_payment import register_redaction

    register_redaction(secret, browser_key, page_origin, register_vault_redaction_value)
    if field in ("card_number", "cvc"):
        register_vault_redaction_value(value)
    else:
        component = "exp_year" if field == "exp_year_2digit" else field
        register_vault_card_component(component, value, tab=browser_key, origin=page_origin)
    mark_vault_card_tab(browser_key, page_origin)


def _write(backend, handle: str, meta, field: str, ref: str, page_origin: str,
           browser_key: str, effective_task_id: str) -> dict[str, Any]:
    """Resolve the one field inside the backend's fill context and post it to the ref."""
    from agent.vault_backends import UnlockRequired
    from tools import browser_vault_tool as vault
    from tools.browser_vault_context import snapshot_refusal

    tokens, build = _FIELDS[field]
    with backend.fill_context():
        if (refusal := snapshot_refusal(backend, handle, meta, page_origin)) is not None:
            raise _Refused(json.dumps(refusal))
        try:
            secret = backend.resolve_secret(handle)
            value = build(secret)
        except UnlockRequired:
            raise _Refused(_refuse("unlock_required", f"{backend.display_name} locked again; call browser_vault action=unlock."))
        except (KeyError, ValueError, TypeError):
            value = ""
        if not value:
            raise _Refused(_refuse("field_unavailable", f"The saved card has no usable {field}."))
        _register(secret, field, value, browser_key, page_origin)
        if refusal := vault._browser_account_refusal(backend, effective_task_id):
            raise _Refused(refusal)
        result = _protected_post(browser_key, ref, value, page_origin, tokens)
    if isinstance(result, str):
        raise _Refused(result)
    return result


def _discard_metadata(backend, handle: str) -> None:
    """Drop the backend's per-fill metadata on any failed write, so it cannot outlive the attempt."""
    if backend is not None and callable(getattr(backend, "discard_fill_metadata", None)):
        backend.discard_fill_metadata(handle)


@plugin_errors_as_refusal
def browser_vault_type_field(handle: str, field: str, ref: str, task_id: Optional[str] = None) -> str:
    """Type one card field from ``handle`` into ``ref`` on the bound merchant page or its processor frame."""
    from tools import browser_camofox as camofox
    from tools import browser_vault_tool as vault

    if field not in _FIELDS:
        return _refuse("invalid_field", f"field must be one of: {', '.join(FIELDS)}.")
    ref = str(ref or "").strip().lstrip("@")
    if not ref:
        return _refuse("invalid_ref", "ref is required: take a snapshot and pass the target field's ref.")
    if not camofox.is_camofox_mode():
        return _refuse("unsupported_backend", "type_field needs the Camofox browser backend.")

    effective_task_id = task_id or "default"
    browser_key = vault._browser_key(effective_task_id)
    backend = None
    try:
        backend, meta = _card_backend(handle, effective_task_id)
        page_origin, meta = _authorize(backend, handle, meta, browser_key, effective_task_id)
        result = _write(backend, handle, meta, field, ref, page_origin, browser_key, effective_task_id)
    except _Refused as refused:
        _discard_metadata(backend, handle)
        return refused.payload
    except Exception as exc:  # health: allow BLE001 -- a backend error's text may carry the resolved card
        # Never surface exception text on this path: unlike the sibling fill, this tool's whole
        # purpose is keeping the value out of model context, so the refusal is fixed-text.
        logger.warning("type_field failed before the write: %s", type(exc).__name__)
        _discard_metadata(backend, handle)
        return _refuse("protected_type_failed", _FAILED)
    filled = result.get("filled") is True
    out = {"success": filled, "field": field, "ref": ref, "control": result.get("kind"), "origin": page_origin,
           "backend": backend.name}
    if not filled:
        out.update({"error_type": "not_filled", "error": "The field did not accept the value; snapshot and check it."})
    return json.dumps(out)
