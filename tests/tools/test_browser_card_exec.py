"""Protected card pages retain non-pixel Browser Use actions, never arbitrary Python."""
import json
from unittest.mock import patch

import pytest

from agent.redact import (
    clear_vault_date_components,
    mark_vault_card_tab,
    mark_vault_protected_tab,
    register_vault_date_component,
)
from tools import browser_tool as bt
from tools import browser_use_cli as bu

TASK = "card-exec"
ORIGIN = "https://merchant.example"


@pytest.fixture(autouse=True)
def _clean():
    yield
    clear_vault_date_components(TASK)


def _card_exec(code):
    mark_vault_card_tab(TASK, ORIGIN)
    with patch.object(bt, "_last_session_key", side_effect=lambda task: task), \
            patch.object(bu, "_find_cli", return_value=[]) as cli:
        raw = bu.browser_exec(code, task_id=TASK)
    assert isinstance(raw, str)
    result = json.loads(raw)
    return result, cli


@pytest.mark.parametrize("code", [
    "js(\"document.querySelector('#pay').click()\")",
    "print(page_info())",
    "click_at_xy(120, 480)\nwait_for_load()",
    "fill_input('#address', '1 Test Way', clear_first=True)",
])
def test_card_page_allows_literal_non_pixel_helper_calls(code):
    result, cli = _card_exec(code)
    # The fake missing CLI proves the protected-page guard admitted the call without
    # running browser code or producing any pixels.
    assert "browser-harness is missing" in result["error"]
    cli.assert_called_once_with()


@pytest.mark.parametrize("code", [
    "capture_screenshot()",
    "print(capture_screenshot())",
    "cdp('Page.captureScreenshot')",
    "import base64\nprint(base64)",
    "path = capture_screenshot()\nprint(path)",
    "print(capture_screenshot.__globals__)",
    "(lambda: capture_screenshot())()",
    "print(f'{capture_screenshot()}')",
])
def test_card_page_refuses_capture_and_arbitrary_python(code):
    result, cli = _card_exec(code)
    assert result["success"] is False
    assert "filled card data" in result["error"]
    assert "browser_handoff" in result["error"]
    cli.assert_not_called()


def test_protected_date_exec_remains_fully_refused():
    mark_vault_protected_tab(TASK, ORIGIN)
    register_vault_date_component("bday-month", "03", tab=TASK, origin=ORIGIN)
    with patch.object(bt, "_last_session_key", side_effect=lambda task: task), \
            patch.object(bu, "_find_cli") as cli:
        raw = bu.browser_exec("page_info()", task_id=TASK)
    assert isinstance(raw, str)
    result = json.loads(raw)
    assert result["success"] is False
    assert "Screenshot unavailable" in result["error"]
    cli.assert_not_called()
