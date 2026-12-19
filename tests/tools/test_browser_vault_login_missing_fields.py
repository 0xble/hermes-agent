"""A login fill that leaves the username box empty must say so instead of reporting success."""
import json
from unittest.mock import patch

import pytest

from agent.vault_store import VaultStore

PASSWORD = {"autocomplete": "current-password", "formIndex": 0, "index": 0, "label": "", "name": "pw",
            "type": "password", "empty": True}
USERNAME = {"autocomplete": "username", "formIndex": 0, "index": 1, "label": "Email", "name": "user",
            "type": "text", "empty": True}


@pytest.fixture()
def store(tmp_path):
    return VaultStore(base_dir=tmp_path / "vault")


def _fill(store, controls, statuses, *, with_identifier):
    from tools import browser_vault_tool

    meta = store.add_item(kind="login", label="Example login", origin="https://example.com",
                          secret={"identifier_type": "email", "identifier": "user@example.com",
                                  "password": "s3cret-pw"})
    sent = []

    def fake_secret(task_id, expression):
        fills = json.loads(expression.split("const fills = ", 1)[1].split(";", 1)[0])
        if "reverted" in expression:
            missing = [f["index"] for f in fills if statuses.get(f["token"]) == "missing"]
            return {"success": True, "result": json.dumps({
                "landed": len(fills) - len(missing), "reverted": 0, "missing": missing})}
        sent.append([f["token"] for f in fills])
        results = [{"token": f["token"], "status": statuses.get(f["token"], "filled")} for f in fills]
        return {"success": True, "result": json.dumps({
            "filled": sum(r["status"] == "filled" for r in results), "fieldResults": results})}

    with patch("agent.vault_store.get_vault_store", return_value=store), \
         patch.object(browser_vault_tool, "_current_page_origin", return_value="https://example.com"), \
         patch.object(browser_vault_tool, "_eval_js",
                      side_effect=lambda t, e: {"success": True, "result": json.dumps(controls)}), \
         patch.object(browser_vault_tool, "_eval_js_secret", side_effect=fake_secret):
        raw = browser_vault_tool.browser_vault_fill(meta.id, with_identifier=with_identifier)
    assert "s3cret-pw" not in raw
    return json.loads(raw), sent


def test_username_the_page_rejected_fails_the_fill_with_its_name(store):
    out, sent = _fill(store, [PASSWORD, USERNAME], {"username": "missing"}, with_identifier=True)
    assert sent == [["current-password", "username"]]
    assert out["success"] is False and out["error_type"] == "partial_fill"
    assert out["missing_fields"] == ["username"] and out["filled_fields"] == 1
    assert "username" in out["error"]


def test_identifier_with_no_matching_control_fails_the_fill_with_its_name(store):
    out, sent = _fill(store, [PASSWORD], {}, with_identifier=True)
    assert sent == [["current-password"]]
    assert out["success"] is False and out["missing_fields"] == ["username"]


def test_both_fields_confirmed_still_succeeds(store):
    out, _ = _fill(store, [PASSWORD, USERNAME], {}, with_identifier=True)
    assert out["success"] is True and out["filled_fields"] == 2
    assert "missing_fields" not in out and "empty_fields" not in out


def test_password_only_fill_names_the_empty_username_box(store):
    out, sent = _fill(store, [PASSWORD, USERNAME], {}, with_identifier=False)
    assert sent == [["current-password"]]
    assert out["success"] is True and out["empty_fields"] == ["username"]
    assert out["next"].startswith("The username box is still empty")


def test_password_only_fill_with_no_identifier_box_is_unchanged(store):
    out, _ = _fill(store, [PASSWORD], {}, with_identifier=False)
    assert out["success"] is True and "empty_fields" not in out and out["next"].startswith("Submit")
