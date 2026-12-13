"""Tests for `hermes secrets bitwarden token` / `hermes secrets onepassword token`.

The rotation command must: verify the candidate token BEFORE persisting,
never touch .env on a rejected token, store + clear caches on success,
and fail cleanly without a TTY.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

from hermes_cli import onepassword_secrets_cli as op_cli
from hermes_cli import secrets_cli as bw_cli


# ---------------------------------------------------------------------------
# Bitwarden
# ---------------------------------------------------------------------------


def _bw_args(**overrides):
    return argparse.Namespace(
        access_token=overrides.get("access_token", ""),
        no_verify=overrides.get("no_verify", False),
    )


@pytest.fixture
def bw_env(monkeypatch, tmp_path):
    saved = {}
    monkeypatch.setattr(bw_cli, "load_config", lambda: {
        "secrets": {"bitwarden": {
            "enabled": True,
            "access_token_env": "BWS_ACCESS_TOKEN",
            "project_id": "proj-1",
            "server_url": "",
        }},
    })
    monkeypatch.setattr(
        bw_cli, "save_env_value",
        lambda name, value: saved.__setitem__(name, value),
    )
    monkeypatch.setattr(bw_cli, "get_env_path", lambda: tmp_path / ".env")
    monkeypatch.setattr(
        bw_cli.bw, "find_bws",
        lambda install_if_missing=True: Path("/fake/bws"),
    )
    return saved




def test_bw_token_no_verify_skips_probe(bw_env, monkeypatch):
    probe = mock.Mock()
    monkeypatch.setattr(bw_cli, "_list_projects", probe)
    monkeypatch.setattr(bw_cli.bw, "clear_caches", lambda *a, **kw: None)
    rc = bw_cli.cmd_token(_bw_args(access_token="0.x", no_verify=True))
    assert rc == 0
    probe.assert_not_called()
    assert bw_env == {"BWS_ACCESS_TOKEN": "0.x"}


# ---------------------------------------------------------------------------
# 1Password
# ---------------------------------------------------------------------------


def _op_args(**overrides):
    return argparse.Namespace(
        token=overrides.get("token", ""),
        no_verify=overrides.get("no_verify", False),
    )


@pytest.fixture
def op_env(monkeypatch, tmp_path):
    saved = {}
    monkeypatch.setattr(op_cli, "load_config", lambda: {
        "secrets": {"onepassword": {
            "enabled": True,
            "service_account_token_env": "OP_SERVICE_ACCOUNT_TOKEN",
        }},
    })
    monkeypatch.setattr(
        op_cli, "save_env_value",
        lambda name, value: saved.__setitem__(name, value),
    )
    monkeypatch.setattr(op_cli, "get_env_path", lambda: tmp_path / ".env")
    monkeypatch.setattr(
        op_cli.op_src, "find_onepass", lambda binary_path="": Path("/fake/onepass")
    )
    return saved




def test_op_token_non_tty_requires_flag(op_env, monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    rc = op_cli.cmd_token(_op_args())
    assert rc == 1
    assert op_env == {}


def _fake_onepass(tmp_path, stdout, *, code=0):
    """An offline onepass whose ``account show`` prints ``stdout``; registry is local."""
    exe = tmp_path / "onepass"
    registry = json.dumps([{"key": "personal", "domain": "my.1password.com", "selectors": ["my"]}])
    exe.write_text(f"#!{sys.executable}\nimport sys\n"
                   f"if sys.argv[1:3] == ['registry', 'list']:\n    print({registry!r}); sys.exit(0)\n"
                   f"print({stdout!r})\nsys.exit({code})\n")
    exe.chmod(0o700)
    return exe


@pytest.mark.parametrize("stdout", [
    "not json SENTINEL-LEAK", "[\"SENTINEL-LEAK\"]", "{}", '"SENTINEL-LEAK"',
    '{"email": "SENTINEL-LEAK@example.com"}',  # no account UUID: names no live account
    '{"account_uuid": "bad uuid!", "email": "SENTINEL-LEAK@example.com"}',
    '{"account_uuid": "ABCDEF123456", "email": "", "url": ""}',
    '{"account_uuid": "ABCDEF123456", "email": "SENTINEL-LEAK"}',
    '{"account_uuid": "ABCDEF123456", "url": "https://my.1password.com/SENTINEL-LEAK"}',
    '{"account_uuid": "ABCDEF123456", "url": "SENTINEL-LEAK", "email": "me@example.com"}',
])
def test_op_token_rotation_refuses_a_probe_that_names_no_account(op_env, monkeypatch, tmp_path, capsys, stdout):
    """An exit-zero probe whose output is malformed, not an object, empty or nameless proves
    nothing: the working token stays and the probe's output is never printed."""
    exe = _fake_onepass(tmp_path, stdout)
    monkeypatch.setattr(op_cli.op_src, "find_onepass", lambda binary_path="": exe)
    monkeypatch.setenv("ONEPASSWORD_ACCOUNT", "my")
    assert op_cli._op_whoami(exe, "", token_value="candidate") is None
    rc = op_cli.cmd_token(_op_args(token="candidate-token"))
    assert rc == 1 and op_env == {}
    assert "SENTINEL-LEAK" not in capsys.readouterr().out


def test_op_token_rotation_accepts_a_live_identity(op_env, monkeypatch, tmp_path):
    exe = _fake_onepass(tmp_path, json.dumps({"account_uuid": "ABCDEF123456", "email": "me@example.com"}))
    monkeypatch.setattr(op_cli.op_src, "find_onepass", lambda binary_path="": exe)
    monkeypatch.setenv("ONEPASSWORD_ACCOUNT", "my")
    assert op_cli._op_whoami(exe, "") == "me@example.com"
    assert op_cli.cmd_token(_op_args(token="candidate-token")) == 0
    assert op_env == {"OP_SERVICE_ACCOUNT_TOKEN": "candidate-token"}
