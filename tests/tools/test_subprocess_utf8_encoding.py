"""Regression test for #53428 (fix PR #55339): ``subprocess.run(text=True)``
decoding of secret-manager CLI output must never crash on undecodable bytes.

On Chinese Windows (cp936/GBK) ``text=True`` without ``encoding=`` decodes with
the locale codepage and crashes on non-GBK bytes (#47939, #53428, #57238);
``encoding='utf-8'`` alone still raises on non-UTF-8 bytes emitted by
Windows-native CLIs. ``scripts/check-windows-footguns.py`` enforces the
``encoding=`` half repo-wide; this drives the real ``_op_whoami`` against a
child that emits invalid UTF-8 so the ``errors='replace'`` half is exercised
on every host.
"""

from __future__ import annotations

import sys
from pathlib import Path


def test_op_whoami_survives_non_utf8_cli_output(tmp_path, monkeypatch):
    from hermes_cli import onepassword_secrets_cli as op_cli

    # A onepass whose account email is not valid UTF-8 must still be read, not crash the probe.
    exe = tmp_path / "onepass"
    exe.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "sys.stdout.buffer.write(b'{\\\"account_uuid\\\": \\\"ABCDEF123456\\\", "
        "\\\"email\\\": \\\"\\xff caf\\xc3\\xa9@example.com\\\"}\\n')\n",
        encoding="utf-8",
    )
    exe.chmod(0o700)
    monkeypatch.setattr(op_cli.op_src, "canonical_account", lambda onepass, account, default="": "personal")

    identity = op_cli._op_whoami(exe, account="")

    assert identity is not None
    assert "café@example.com" in identity
