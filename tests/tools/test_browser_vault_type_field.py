"""browser_vault action=type_field writes one card field from a handle into a ref without exposing it."""
import json
from unittest.mock import MagicMock, patch

import pytest
import requests

from agent.vault_backends.base import LoginBackend
from agent.vault_store import VaultItemMeta

# Synthetic processor test card only.
_CARD = {"card_number": "4111 1111 1111 1111", "cardholder_name": "Test Holder", "exp_month": "7",
         "exp_year": "2029", "cvc": "9876", "billing_postal_code": "98117"}
PAGE = "https://merchant.test/billing"
ORIGIN = "https://merchant.test"
TREE = """- textbox "Name" [e1]
- iframe "vantiv-payframe":
  - textbox "Card Number" [f1e2]
  - combobox "Expiration Month" [f1e3]
  - combobox "Expiration Year" [f1e4]
  - textbox "Security Code" [f1e5]
"""


class _Manager(LoginBackend):
    name = "manager"
    display_name = "Manager"
    prefix = "mg:"
    needs_unlock = False
    binds_cards_to_page = True
    meta = VaultItemMeta(id="mg:card", kind="payment", label="Ops Visa", origin=None, created_at="",
                         identifier_type="card_last4", identifier="1111")

    def is_unlocked(self):
        return True

    def unlock(self, master_password):
        pass

    def list_items(self):
        return [self.meta]

    def get_meta(self, handle):
        return self.meta if handle == self.meta.id else None

    def resolve_password(self, handle):
        raise RuntimeError("a card is never a login")

    def resolve_secret(self, handle):
        return dict(_CARD)


@pytest.fixture(autouse=True)
def _reset():
    from agent import redact
    from tools import browser_vault_type_field as tf
    tf._consents.clear()
    yield
    tf._consents.clear()
    redact.clear_vault_redaction_values()
    redact.clear_vault_date_components("default")


def _run(field, ref, *, decision="accept", reply=None, error=None, tree=TREE, page=PAGE, calls=None):
    from tools import browser_camofox as camofox
    from tools import browser_vault_tool
    from tools.browser_vault_type_field import browser_vault_type_field

    calls = [] if calls is None else calls
    prompts = []
    session = {"user_id": "u1", "tab_id": "tab1"}

    def fake_request(method, path, timeout=None, **kwargs):
        calls.append((method, path, kwargs["json"]))
        if error is not None:
            raise error
        response = MagicMock()
        response.json.return_value = reply if reply is not None else {"ok": True, "filled": True, "kind": "text"}
        return response

    with patch("agent.vault_backends.backend_for_handle", return_value=_Manager()), \
         patch.object(camofox, "is_camofox_mode", return_value=True), \
         patch.object(camofox, "_require_tab", return_value=(session, None)), \
         patch.object(camofox, "_snapshot_data", return_value={"snapshot": tree}), \
         patch.object(camofox, "_request", side_effect=fake_request), \
         patch.object(browser_vault_tool, "_eval_js", return_value={"success": True, "result": page}), \
         patch("tools.approval_prompt.request_elicitation_consent",
               side_effect=lambda message, *a, **k: prompts.append(message) or decision):
        raw = browser_vault_type_field("mg:card", field, ref)
    return raw, prompts, calls


def _no_card_values(text):
    for value in ("4111111111111111", "4111 1111 1111 1111", "9876"):
        assert value not in text


def test_types_processor_frame_fields_and_confirms_once():
    calls = []
    raw, prompts, _ = _run("card_number", "@f1e2", calls=calls)
    out = json.loads(raw)
    assert out == {"success": True, "field": "card_number", "ref": "f1e2", "control": "text",
                   "origin": ORIGIN, "backend": "manager"}
    _no_card_values(raw)
    method, path, body = calls[0]
    assert (method, path) == ("post", "/tabs/tab1/type")
    assert body["mode"] == "protected" and body["merchantOrigin"] == ORIGIN and body["ref"] == "f1e2"
    assert body["text"] == "4111111111111111"  # canonical digits reach the browser, never the reply
    assert prompts == ["Fill payment card 'Ops Visa' on https://merchant.test"]

    _, prompts2, _ = _run("exp_month", "f1e3", reply={"ok": True, "filled": True, "kind": "select"}, calls=calls)
    _, prompts3, _ = _run("cvc", "f1e5", calls=calls)
    assert prompts2 == [] and prompts3 == []  # same card and page: one confirmation
    assert calls[1][2]["text"] == "07" and calls[2][2]["text"] == "9876"


def test_card_values_are_redacted_and_pixels_refused_after_entry():
    from agent.redact import redact_registered_vault_values
    from tools.browser_tool_vision import blocked_protected_date_pixels

    _run("card_number", "f1e2")
    assert "4111111111111111" not in redact_registered_vault_values("value=4111111111111111")
    with patch("tools.browser_tool._last_session_key", side_effect=lambda t: t):
        assert json.loads(blocked_protected_date_pixels("default"))["success"] is False


def test_refuses_a_ref_that_is_not_that_card_field():
    calls = []
    raw, _, _ = _run("card_number", "e1", calls=calls)
    out = json.loads(raw)
    assert out["error_type"] == "ref_not_card_field"
    assert calls == []
    raw, _, _ = _run("cvc", "f1e2", calls=calls)
    assert json.loads(raw)["error_type"] == "ref_not_card_field" and calls == []


@pytest.mark.parametrize("decision,code", [("decline", "payment_declined"), ("unavailable", "approval_unavailable")])
def test_declined_or_unavailable_confirmation_writes_nothing(decision, code):
    calls = []
    raw, _, _ = _run("card_number", "f1e2", decision=decision, calls=calls)
    assert json.loads(raw)["error_type"] == code
    assert calls == []


def test_browser_errors_are_sanitized():
    response = MagicMock(status_code=422)
    response.json.return_value = {"error": "fill failed for 4111111111111111", "code": "protected_type_failed"}
    raw, _, _ = _run("card_number", "f1e2", error=requests.HTTPError("boom 4111111111111111", response=response))
    out = json.loads(raw)
    assert out["success"] is False and out["error_type"] == "protected_type_failed"
    _no_card_values(raw)


def test_old_companion_without_protected_mode_is_reported():
    response = MagicMock(status_code=400)
    response.json.return_value = {"error": "mode must be 'fill' or 'keyboard'"}
    raw, _, _ = _run("cvc", "f1e5", error=requests.HTTPError("400", response=response))
    assert json.loads(raw)["error_type"] == "unsupported_capability"


def test_unfilled_field_is_not_success():
    raw, _, _ = _run("exp_year", "f1e4", reply={"ok": True, "filled": False, "kind": "select"})
    out = json.loads(raw)
    assert out["success"] is False and out["error_type"] == "not_filled"


def test_invalid_field_and_missing_ref():
    from tools.browser_vault_type_field import browser_vault_type_field
    assert json.loads(browser_vault_type_field("mg:card", "pin", "f1e2"))["error_type"] == "invalid_field"
    assert json.loads(browser_vault_type_field("mg:card", "cvc", ""))["error_type"] == "invalid_ref"


def test_dispatcher_routes_type_field():
    from tools import browser_vault_tool
    with patch("tools.browser_task_cdp.task_browser_url", return_value=None), \
         patch.object(browser_vault_tool, "browser_vault_type_field", return_value='{"success": true}') as tf, \
         patch.object(browser_vault_tool, "_fenced_page_op", side_effect=lambda tid, fn: fn()):
        out = browser_vault_tool._handle_vault({"action": "type_field", "handle": "mg:card", "field": "cvc", "ref": "f1e5"})
    assert json.loads(out)["success"] is True
    tf.assert_called_once_with(handle="mg:card", field="cvc", ref="f1e5", task_id=None)
