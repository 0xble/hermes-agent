"""Additional provider checks for the CLI configuration and container paths."""
import contextlib
import importlib.util
import io
import sys
import types
from argparse import Namespace

import pytest

import hermes_constants
from hermes_cli import config as config_mod, doctor as doctor_mod, doctor_config



@pytest.fixture(autouse=True)
def _no_browser_downloads(monkeypatch):
    """Unrelated doctor --fix tests must not start an installer worker.

    Browser acquisition/readback is exercised with real temporary PM facts in
    test_browser_pm; tests here may replace this boundary deliberately.
    """
    def refuse(*args, **kwargs):
        raise RuntimeError("PM downloads disabled in doctor unit tests")

    monkeypatch.setattr("pm.client._request", refuse)


class TestProviderEnvDetection:
    @pytest.mark.parametrize(
        "content, configured",
        [
            ("OPENAI_BASE_URL=http://localhost:1234/v1\nOPENAI_API_KEY=***", True),
            ("TERMINAL_ENV=local\n", False),
        ],
        ids=["openai-api-key", "no-provider-settings"],
    )
    def test_configured_key_in_env_file(self, tmp_path, monkeypatch, content, configured):
        env = tmp_path / ".env"
        env.write_text(content, encoding="utf-8")
        monkeypatch.setattr(config_mod, "get_env_path", lambda: env)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cfg = {"model": {"provider": "custom", "key_env": "OPENAI_API_KEY"}}
        assert bool(doctor_config._config_credential_source(cfg)) is configured


@pytest.mark.parametrize("running_in_container", (False, True))
def test_doctor_reports_vercel_backend_diagnostics(monkeypatch, tmp_path, running_in_container):
    monkeypatch.setattr(hermes_constants, "is_container", lambda: running_in_container)
    monkeypatch.setenv("TERMINAL_ENV", "vercel_sandbox")
    monkeypatch.setenv("TERMINAL_VERCEL_RUNTIME", "python3.13")
    monkeypatch.setenv("TERMINAL_CONTAINER_DISK", "2048")
    monkeypatch.setenv("VERCEL_TOKEN", "super-secret-value")
    monkeypatch.delenv("VERCEL_OIDC_TOKEN", raising=False)
    monkeypatch.delenv("VERCEL_PROJECT_ID", raising=False)
    monkeypatch.setenv("VERCEL_TEAM_ID", "team")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "vercel" else None)

    fake_model_tools = types.SimpleNamespace(
        check_tool_availability=lambda *a, **kw: ([], []),
    )
    monkeypatch.setitem(sys.modules, "tools.schemas", fake_model_tools)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        doctor_mod.run_doctor(Namespace(fix=False))

    out = buf.getvalue()
    assert "VERCEL_PROJECT_ID" in out  # names the missing auth var
    assert "super-secret-value" not in out
