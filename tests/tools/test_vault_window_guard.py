"""Synthetic window inventory only. No real driver or vault."""
import json
from typing import Any, cast
from contextlib import nullcontext

import pytest

from tests.computer_use_fakes import NoopBackend
from tools.computer_use import tool


@pytest.mark.parametrize("action", tool._ACTIONS)
@pytest.mark.parametrize("app", ["1Password", "com.1password.1password", "1Password 8.app"])
def test_explicit_vault_before_start(monkeypatch, action, app):
    monkeypatch.setattr(tool, "_backend_for_call", lambda *_: pytest.fail("started driver"))
    result = json.loads(tool.handle_computer_use({"action": action, "app": app}))
    assert result["code"] == "vault_window" and "onepass" in result["error"]


@pytest.mark.parametrize("action", tool._ACTIONS)
def test_frontmost(monkeypatch, action):
    check(monkeypatch, {"action": action}, front=True)


@pytest.mark.parametrize("args", [
    {"action": "capture", "pid": 21, "window_id": 32, "app": "Editor"},
    {"action": "capture", "app": "screen"},
    {"action": "capture", "pid": 20, "window_id": 30},
    {"action": "type", "text": "synthetic"}, {"action": "set_value", "value": "synthetic"},
])
def test_indirect_target(monkeypatch, args):
    check(monkeypatch, args, front=False)


def check(monkeypatch, args, *, front):
    from tools.bot_desktop import runtime
    backend = NoopBackend()
    backend._last_app = "Editor" if front else "1Password"
    rows = [{"app_name": "1Password", "pid": 21, "window_id": 32}]
    if not front:
        rows.insert(0, {"app_name": "Editor", "pid": 1, "window_id": 2})
    backend.list_windows = lambda: rows
    monkeypatch.setattr(runtime, "ensure_started_for_tool", lambda: None)
    monkeypatch.setattr(tool, "_request_approval", lambda *_: None)
    monkeypatch.setattr(tool, "_backend_for_call", lambda *_: nullcontext(backend))
    assert json.loads(tool.handle_computer_use(args))["code"] == "vault_window"
    assert not backend.calls

class TestCaptureAfterExactTarget:
    @pytest.mark.parametrize("owner", ["Qt6Application", "1Password"])
    def test_followup_capture_reuses_exact_window_identity(self, owner):
        from tools.computer_use.backend import ActionResult, CaptureResult
        from tools.computer_use.tool import _maybe_follow_capture

        class GenericWindowBackend:
            def list_windows(self):
                return [{"app_name": owner, **self._last_target}]

            _last_app = "Qt6Application"
            _last_target = {"pid": 7675, "window_id": 42}

            def __init__(self):
                self.capture_calls = []

            def capture(self, mode="som", app=None, pid=None, window_id=None):
                self.capture_calls.append({
                    "mode": mode, "app": app, "pid": pid, "window_id": window_id,
                })
                return CaptureResult(
                    mode=mode, width=0, height=0, png_b64=None,
                    elements=[], app="Qt6Application", window_title="FreeCAD",
                )

        backend = GenericWindowBackend()
        _maybe_follow_capture(cast(Any, backend), ActionResult(ok=True, action="click"), True)

        if owner == "1Password":
            assert not backend.capture_calls
            return
        assert backend.capture_calls == [{
            "mode": "som", "app": None, "pid": 7675, "window_id": 42,
        }]
