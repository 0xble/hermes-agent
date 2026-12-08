"""Card fills and typed card numbers refuse pixel capture: a screenshot cannot be masked."""
import json
from unittest.mock import patch

import pytest

from agent.redact import (
    clear_vault_date_components,
    has_vault_scoped_components,
    mark_vault_card_tab,
)
from tools import browser_tool as bt
from tools.browser_tool_typing import register_typed_card_value
from tools.browser_tool_vision import blocked_protected_date_pixels

ORIGIN = "https://merchant.example"
# Synthetic processor test number; never a real card.
TEST_PAN = "4111 1111 1111 1111"


@pytest.fixture(autouse=True)
def _clean():
    yield
    clear_vault_date_components("checkout")


def _blocked(task="checkout"):
    with patch.object(bt, "_last_session_key", side_effect=lambda t: t):
        return blocked_protected_date_pixels(task)


def test_card_fill_mark_refuses_screenshots_until_session_close():
    assert _blocked() is None
    mark_vault_card_tab("checkout", ORIGIN)
    refused = json.loads(_blocked())
    assert refused["success"] is False and "screenshot unavailable" in refused["error"].lower()
    assert "card" in refused["error"] and "browser_snapshot" in refused["error"]
    assert _blocked("another-task") is None
    clear_vault_date_components("checkout")
    assert _blocked() is None


def test_typed_card_number_marks_the_tab_before_injection():
    with patch("tools.browser_vault_tool._current_page_origin", return_value=ORIGIN):
        origin = register_typed_card_value("e7", TEST_PAN, "checkout", lambda: "")
    assert origin == ORIGIN
    assert has_vault_scoped_components("checkout")
    assert json.loads(_blocked())["success"] is False


def test_typed_card_number_without_origin_still_refuses_pixels():
    with patch("tools.browser_vault_tool._current_page_origin", side_effect=RuntimeError("probe")):
        register_typed_card_value("e7", TEST_PAN, "checkout", lambda: "")
    assert json.loads(_blocked())["success"] is False


def test_ordinary_typing_does_not_refuse_pixels():
    with patch("tools.browser_vault_tool._current_page_origin", return_value=ORIGIN):
        register_typed_card_value("e7", "hello world", "checkout", lambda: "")
    assert _blocked() is None


def test_camofox_vision_refuses_before_capture_after_card_fill():
    from tools import browser_camofox

    mark_vault_card_tab("checkout", ORIGIN)
    session = {"user_id": "u", "tab_id": "t", "session_key": "checkout"}
    with patch.object(bt, "_last_session_key", side_effect=lambda t: t), \
         patch.object(browser_camofox, "_require_tab", return_value=(session, None)), \
         patch.object(browser_camofox, "_get_raw") as capture:
        out = browser_camofox.camofox_vision.__wrapped__("what is here?", task_id="checkout") \
            if hasattr(browser_camofox.camofox_vision, "__wrapped__") else \
            browser_camofox.camofox_vision("what is here?", task_id="checkout")
    assert json.loads(out)["success"] is False
    capture.assert_not_called()


def test_camofox_typed_pan_marks_the_remapped_session_key():
    """The Camofox transport must register under the key the pixel guard resolves.

    A remapped/hybrid-sidecar session marked under the bare task id would leave the
    screenshot/vision refusal unable to see the card that was just typed.
    """
    from agent.redact import clear_vault_redaction_values
    from tools import browser_camofox

    session = {"user_id": "u", "tab_id": "t"}
    remap = {"bare": "remapped"}
    try:
        with patch.object(bt, "_last_session_key", side_effect=lambda t: remap.get(t, t)), \
             patch.object(browser_camofox, "_require_tab", return_value=(session, None)), \
             patch.object(browser_camofox, "_snapshot_data", return_value={"snapshot": ""}), \
             patch.object(browser_camofox, "_post", return_value={"ok": True}), \
             patch("tools.browser_vault_tool._current_page_origin", return_value=ORIGIN):
            out = browser_camofox.camofox_type("e7", TEST_PAN, task_id="bare")
            assert json.loads(out)["success"] is True
            # Both the caller's id and the resolved session key must be refused now.
            assert blocked_protected_date_pixels("bare") is not None
            assert blocked_protected_date_pixels("remapped") is not None
            assert blocked_protected_date_pixels("another-task") is None
    finally:
        clear_vault_date_components("remapped")
        clear_vault_redaction_values()
