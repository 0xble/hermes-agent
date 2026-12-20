"""Interactive quick snapshots skip oversized state files unless asked to include them."""

import json
from argparse import Namespace

from hermes_cli import backup


def _home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model: {}\n", encoding="utf-8")
    (home / "auth.json").write_bytes(b"x" * 4096)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(backup, "QUICK_SNAPSHOT_MAX_FILE_SIZE", 1024)
    return home


def _manifest(home):
    (snap,) = [d for d in (home / "state-snapshots").iterdir() if d.is_dir() and not d.name.startswith(".")]
    return json.loads((snap / "manifest.json").read_text())


def test_cli_quick_backup_skips_files_over_the_cap(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)

    backup.run_quick_backup(Namespace(label="manual", include_large=False))

    manifest = _manifest(home)
    assert manifest["oversized_skipped"] == ["auth.json"]
    assert "auth.json" not in manifest["files"]
    assert "config.yaml" in manifest["files"]
    assert "skipping auth.json" in capsys.readouterr().out


def test_cli_quick_backup_include_large_copies_everything(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, monkeypatch)

    backup.run_quick_backup(Namespace(label="manual", include_large=True))

    manifest = _manifest(home)
    assert manifest["oversized_skipped"] == []
    assert manifest["files"]["auth.json"] == 4096
    assert "skipping" not in capsys.readouterr().out


def test_backup_parser_accepts_include_large():
    from argparse import ArgumentParser

    from hermes_cli.subcommands.backup import build_backup_parser

    parser = ArgumentParser()
    build_backup_parser(parser.add_subparsers(), cmd_backup=lambda args: None)
    args = parser.parse_args(["backup", "--quick", "--include-large"])
    assert args.quick and args.include_large
    assert parser.parse_args(["backup", "--quick"]).include_large is False
