"""Config writes are audited, and an agent session cannot silently change a protected key.

``display.platforms.telegram.tool_progress`` was turned off twice by agent turns running
``hermes config set`` with nothing recording who did it. These tests drive the real CLI in a
child process (the terminal-tool path) and the in-process write funnel against a temp home.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import hermes_yaml as yaml

PROTECTED = "display.platforms.telegram.tool_progress"


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / ".env").touch()
    (home / "config.yaml").write_text(
        "security:\n  protected_config_keys:\n  - " + PROTECTED + "\n"
        "display:\n  platforms:\n    telegram:\n      tool_progress: new  # Brian wants this on\n")
    return home


def _cli(home: Path, *args: str, agent: bool) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HERMES_SESSION", "HERMES_KANBAN", "HERMES_GATEWAY_SESSION",
                                "HERMES_CRON_SESSION", "HERMES_DELEGATED_CHILD"))}
    env["HERMES_HOME"] = str(home)
    if agent:  # what the terminal tool hands a command run inside an agent turn
        env["HERMES_SESSION_ID"] = "20261203_094600_agent"
        env["HERMES_KANBAN_TASK"] = "t_example"
    return subprocess.run([sys.executable, "-m", "hermes_cli.main", "config", *args],
                          env=env, capture_output=True, text=True, timeout=120, check=False)


def _audit(home: Path) -> list[dict]:
    log = home / "logs" / "config-audit.log"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _value(home: Path):
    return yaml.safe_load((home / "config.yaml").read_text())["display"]["platforms"]["telegram"]["tool_progress"]


def test_agent_session_write_to_protected_key_is_refused_and_logged(tmp_path):
    home = _home(tmp_path)
    result = _cli(home, "set", PROTECTED, "false", agent=True)
    assert result.returncode != 0
    assert "protected" in result.stderr
    assert _value(home) == "new"
    [line] = _audit(home)
    assert line["outcome"] == "refused" and line["key"] == PROTECTED
    assert line["old"] == "new" and line["new"] is False
    assert line["session_id"] == "20261203_094600_agent" and line["kanban_task"] == "t_example"

    # The protection list itself cannot be edited away by the same agent.
    result = _cli(home, "unset", "security.protected_config_keys", agent=True)
    assert result.returncode != 0 and _audit(home)[-1]["outcome"] == "refused"


def test_user_intent_and_unprotected_writes_land_with_an_audit_line(tmp_path):
    home = _home(tmp_path)
    assert _cli(home, "set", PROTECTED, "all", "--user-intent", agent=True).returncode == 0
    assert _value(home) == "all"
    assert _cli(home, "set", "display.platforms.telegram.streaming", "true", agent=True).returncode == 0
    assert _cli(home, "set", PROTECTED, "new", agent=False).returncode == 0  # Brian's own shell
    lines = _audit(home)
    assert [(entry["key"], entry["old"], entry["new"], entry["user_intent"], entry["agent_session"])
            for entry in lines] == [
        (PROTECTED, "new", "all", True, True),
        ("display.platforms.telegram.streaming", "<unset>", True, False, True),
        (PROTECTED, "all", "new", False, False)]
    assert all(entry["outcome"] == "written" and entry["pid"] and entry["ts"] for entry in lines)
    assert "# Brian wants this on" in (home / "config.yaml").read_text()


def test_in_process_writers_are_audited_and_secrets_masked(tmp_path, monkeypatch):
    import hermes_cli
    from hermes_cli.config_backend import ConfigWriteError, write_config_document, write_config_keys

    home = _home(tmp_path)
    config_path = home / "config.yaml"
    monkeypatch.setenv("HERMES_HOME", str(home))
    secret = "sk-or-v1-" + "a" * 40
    write_config_keys(config_path, {"model.api_key": secret})
    line = _audit(home)[-1]
    assert line["key"] == "model.api_key" and secret not in json.dumps(line)

    # A host process (gateway, TUI) writing for the user, e.g. /focus, is audited but allowed.
    doc = yaml.safe_load(config_path.read_text())
    doc["display"]["platforms"]["telegram"]["tool_progress"] = "off"
    write_config_document(config_path, doc)
    assert _audit(home)[-1]["key"] == PROTECTED and _audit(home)[-1]["outcome"] == "written"

    monkeypatch.setattr(hermes_cli, "_LAUNCH_SESSION_ENV", {"HERMES_SESSION_ID": "s1"})
    with pytest.raises(ConfigWriteError):
        write_config_keys(config_path, {"display.platforms.telegram": {"tool_progress": "all"}})
    assert _value(home) == "off"
