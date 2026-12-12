"""browser_snapshot scope: a payment dialog's snapshot is the dialog, not the whole page."""
import json
from unittest.mock import patch

import pytest

from tools import browser_camofox, browser_tool
from tools.browser_tool_snapshot import SnapshotScopeError, scope_snapshot

TREE = """- heading "Billing" [e1]
- button "Open" [e2]
- dialog "Payment details":
  - textbox "Card number" [e3]
  - group "Expiry":
    - combobox "Month" [e4]
  - button "Pay" [e5]
- dialog "Cookies":
  - button "Accept" [e6]
- link "Footer" [e7]
"""


def test_role_scope_returns_only_that_dialog():
    out = scope_snapshot(TREE, 'dialog "payment"')
    assert out.splitlines()[0] == '- dialog "Payment details":'
    assert "[e3]" in out and "[e4]" in out and "[e5]" in out
    assert "Billing" not in out and "Accept" not in out and "Footer" not in out


def test_bare_role_scope_returns_every_match():
    out = scope_snapshot(TREE, "dialog")
    assert "[e5]" in out and "[e6]" in out and "[e1]" not in out


def test_ref_scope_returns_that_subtree():
    out = scope_snapshot(TREE, "@e3")
    assert out == '  - textbox "Card number" [e3]'
    assert scope_snapshot(TREE, "e5") == '  - button "Pay" [e5]'


@pytest.mark.parametrize("scope", ['dialog "Nope"', "@e99", "div.modal > input"])
def test_unmatched_or_unsupported_scope_never_falls_back_to_the_page(scope):
    with pytest.raises(SnapshotScopeError):
        scope_snapshot(TREE, scope)


def test_no_scope_leaves_the_tree_alone():
    assert scope_snapshot(TREE, None) == TREE and scope_snapshot(TREE, " ") == TREE


def test_camofox_snapshot_scope_end_to_end(monkeypatch):
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    session = {"user_id": "u1", "tab_id": "tab1", "task_id": "scope-task"}
    with patch.object(browser_camofox, "_require_tab", return_value=(session, None)), \
         patch.object(browser_camofox, "_snapshot_data", return_value={"snapshot": TREE, "refsCount": 7}):
        whole = json.loads(browser_camofox.camofox_snapshot(task_id="scope-task"))
        scoped = json.loads(browser_camofox.camofox_snapshot(task_id="scope-task", scope='dialog "Payment"'))
        bad = json.loads(browser_camofox.camofox_snapshot(task_id="scope-task", scope='dialog "Missing"'))
        via_tool = json.loads(browser_tool._fallback_call(
            "browser_snapshot", {"full": False, "scope": None}, ("user_task",))(
                {"scope": 'dialog "Payment"'}, {"task_id": "scope-task"}))
    assert whole["element_count"] == 7 and "Footer" in whole["snapshot"]
    assert scoped["element_count"] == 3 and "Footer" not in scoped["snapshot"]
    assert bad["success"] is False and "matched nothing" in bad["error"]
    assert via_tool["element_count"] == 3 and "Footer" not in via_tool["snapshot"]


def test_scope_is_applied_after_card_redaction():
    from agent import redact
    from tools.browser_tool import _snapshot_fields
    redact.register_vault_redaction_value("4111111111111111")
    try:
        tree = TREE.replace("Card number", "Card number 4111111111111111")
        out = _snapshot_fields({"data": {"snapshot": tree, "refs": {}}}, "default", 'dialog "Payment"')
        assert "4111111111111111" not in out["snapshot"] and "[e3]" in out["snapshot"]
    finally:
        redact.clear_vault_redaction_values()


def test_schema_advertises_scope():
    schema = next(s for s in browser_tool.BROWSER_TOOL_SCHEMAS if s["name"] == "browser_snapshot")
    assert schema["parameters"]["properties"]["scope"]["type"] == "string"
