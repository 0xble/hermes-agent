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
        "security:\n  protected_config_keys:\n  - display.tool_progress\n"
        "  - display.platforms.*.tool_progress\n"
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
    assert "protected" in result.stderr and "--user-intent" in result.stderr
    assert _value(home) == "new"
    [line] = _audit(home)
    assert line["outcome"] == "refused" and line["key"] == PROTECTED
    assert line["old"] == "new" and line["new"] is False
    assert line["session_id"] == "20261203_094600_agent" and line["kanban_task"] == "t_example"

    # The wildcard covers every platform, the global key is listed, and the protection list
    # itself cannot be edited away by the same agent.
    for args in (("set", "display.platforms.slack.tool_progress", "off"),
                 ("set", "display.tool_progress", "off"),
                 ("unset", "display.platforms"),
                 ("unset", "security.protected_config_keys")):
        result = _cli(home, *args, agent=True)
        assert result.returncode != 0 and _audit(home)[-1]["outcome"] == "refused", args
    assert _value(home) == "new"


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


def test_cli_refuses_before_touching_env_and_scopes_intent_to_its_command(tmp_path):
    """A protected credential key is refused before ``config set`` routes the literal to .env."""
    home = _home(tmp_path)
    cfg = home / "config.yaml"
    cfg.write_text(cfg.read_text().replace("  - display.tool_progress\n",
                                           "  - display.tool_progress\n  - model\n"))
    secret = "sk-or-v1-" + "b" * 40
    result = _cli(home, "set", "model.api_key", secret, agent=True)
    assert result.returncode != 0 and "--user-intent" in result.stderr
    assert secret not in (home / ".env").read_text()
    log = (home / "logs" / "config-audit.log").read_text()
    assert secret not in log and json.loads(log.splitlines()[-1])["outcome"] == "refused"


def test_audit_records_are_complete_typed_and_secret_free(tmp_path, monkeypatch):
    import hermes_cli
    from hermes_cli import config_audit
    from hermes_cli.config_backend import ConfigWriteError, write_changes, write_config_document, write_config_keys
    from hermes_cli.config_backend import Changes

    home = _home(tmp_path)
    config_path = home / "config.yaml"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(sys, "argv", ["hermes-script", "--api-key", "sk-live-" + "c" * 40])

    # Nested and numeric credentials are masked inside lists of mappings; argv values never logged.
    write_config_keys(config_path, {"custom_providers": [{"name": "p", "password": 123456789012345678901,
                                                          "api_key": "sk-or-v1-" + "d" * 40}]})
    line = json.dumps(_audit(home))
    assert "123456789012345678901" not in line and "d" * 40 not in line and "c" * 40 not in line

    # Every changed leaf is logged (no truncation), and a no-op write still leaves a line.
    write_config_keys(config_path, {f"bulk.k{i}": i for i in range(80)})
    assert {f"bulk.k{i}" for i in range(80)} <= {entry["key"] for entry in _audit(home)}
    before = len(_audit(home))
    write_config_keys(config_path, {"bulk.k1": 1})
    assert len(_audit(home)) == before + 1
    assert {k: _audit(home)[-1][k] for k in ("key", "old", "new", "no_change")} == {
        "key": "bulk.k1", "old": 1, "new": 1, "no_change": True}

    # A bool/int flip is a change: audited, and refused on a protected key for an agent session.
    write_config_keys(config_path, {"display.platforms.telegram.tool_progress": 1})
    write_config_document(config_path, {**yaml.safe_load(config_path.read_text())})
    doc = yaml.safe_load(config_path.read_text())
    doc["display"]["platforms"]["telegram"]["tool_progress"] = True
    monkeypatch.setattr(hermes_cli, "_LAUNCH_SESSION_ENV", {"HERMES_SESSION_ID": "s1"})
    with pytest.raises(ConfigWriteError):
        write_config_document(config_path, doc)
    assert _value(home) == 1 and not isinstance(_value(home), bool)

    # A keyed None deletes the key on disk; it is guarded even when the stored value is null.
    monkeypatch.setattr(hermes_cli, "_LAUNCH_SESSION_ENV", {})
    write_config_keys(config_path, {"display.tool_progress": None})
    cfg = config_path.read_text().replace("display:\n", "display:\n  tool_progress: null\n", 1)
    config_path.write_text(cfg)
    monkeypatch.setattr(hermes_cli, "_LAUNCH_SESSION_ENV", {"HERMES_SESSION_ID": "s1"})
    with pytest.raises(ConfigWriteError):
        write_changes(config_path, Changes(set={"display.tool_progress": None}))
    assert "tool_progress: null" in config_path.read_text()

    # A redactor failure after the write never fails the committed write.
    monkeypatch.setattr(hermes_cli, "_LAUNCH_SESSION_ENV", {})
    monkeypatch.setattr(config_audit, "_render", lambda *_: (_ for _ in ()).throw(ValueError("boom")))
    write_config_keys(config_path, {"bulk.after": "ok"})
    assert yaml.safe_load(config_path.read_text())["bulk"]["after"] == "ok"


def test_protection_added_while_a_write_waits_is_honoured(tmp_path, monkeypatch):
    """The policy is read under the profile's write lock: a protection another process adds
    while an agent write waits on that lock is the one the write is checked against."""
    import hermes_cli
    from hermes_cli.config_backend import ConfigWriteError, write_config_keys

    home = _home(tmp_path)
    config_path = home / "config.yaml"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(hermes_cli, "_LAUNCH_SESSION_ENV", {"HERMES_SESSION_ID": "s1"})
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys; from pathlib import Path; from hermes_cli.config_backend import path_write_lock\n"
         "p = Path(sys.argv[1])\n"
         "with path_write_lock(p, 'config'):\n"
         "    print('held', flush=True); sys.stdin.readline()\n"
         "    p.write_text(p.read_text().replace('  - display.tool_progress\\n', "
         "'  - display.tool_progress\\n  - agent.max_turns\\n'))\n",
         str(config_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
    result: list = []

    def agent_write():
        try:
            write_config_keys(config_path, {"agent.max_turns": 5})
            result.append("written")
        except ConfigWriteError as exc:
            result.append(exc.code)

    import threading
    writer = threading.Thread(target=agent_write)
    writer.start()
    writer.join(0.5)
    assert writer.is_alive()  # waiting on the lock, has not read the policy yet
    holder.communicate("go\n", timeout=30)
    writer.join(30)
    assert result == ["config_key_protected"]
    assert "max_turns" not in yaml.safe_load(config_path.read_text()).get("agent", {})


def test_second_review_gaps_nested_secrets_env_case_edit_seed_and_lock(tmp_path, monkeypatch):
    """Credentials under an ordinary child key stay masked; a protected .env name is matched in any
    typed case before .env changes; the editor and the seed are audited; an unwritable logs/ never
    blocks a write."""
    import hermes_cli
    from hermes_cli import config_audit
    from hermes_cli.config_backend import write_config_keys

    home = _home(tmp_path)
    config_path = home / "config.yaml"
    opaque = "q7Zx" * 10  # no vendor prefix: only the key path marks it as a credential
    monkeypatch.setenv("HERMES_HOME", str(home))
    write_config_keys(config_path, {"auth": {"token": {"primary": opaque}}})
    assert opaque not in (home / "logs" / "config-audit.log").read_text()

    write_config_keys(config_path, {"security.protected_config_keys": [
        "display.tool_progress", "display.platforms.*.tool_progress", "TELEGRAM_BOT_TOKEN"]})
    result = _cli(home, "set", "telegram_bot_token", opaque, agent=True)
    assert result.returncode != 0 and "--user-intent" in result.stderr
    assert opaque not in (home / ".env").read_text()

    editor = tmp_path / "editor"  # what the user's editor does: change the file, then exit
    editor.write_text("#!/bin/sh\nprintf 'agent:\\n  max_turns: 7\\n' >> \"$1\"\n")
    editor.chmod(0o755)
    monkeypatch.setenv("EDITOR", str(editor))
    result = _cli(home, "edit", agent=True)
    assert result.returncode != 0 and "--user-intent" in result.stderr
    assert "max_turns" not in config_path.read_text()
    assert _audit(home)[-1]["outcome"] == "refused"

    from hermes_cli.config import edit_config, seed_config_file
    monkeypatch.setattr(hermes_cli, "_LAUNCH_SESSION_ENV", {})
    monkeypatch.setattr(config_audit.sys, "argv", ["hermes", "config", "edit"])
    edit_config()
    assert _audit(home)[-1]["key"] == "agent.max_turns" and _audit(home)[-1]["new"] == 7

    other = tmp_path / "fresh"
    other.mkdir()
    template = tmp_path / "template.yaml"
    template.write_text("model:\n  default: x\n")
    seed_config_file(other / "config.yaml", template)
    assert json.loads((other / "logs" / "config-audit.log").read_text().splitlines()[-1])["key"] == "model.default"

    import shutil
    shutil.rmtree(home / "logs")
    (home / "logs").write_text("not a directory")
    write_config_keys(config_path, {"agent.max_turns": 9})
    assert yaml.safe_load(config_path.read_text())["agent"]["max_turns"] == 9


def test_partially_committed_grouped_write_is_audited(tmp_path, monkeypatch):
    from hermes_cli import config_audit

    home = _home(tmp_path)
    config_path = home / "config.yaml"
    monkeypatch.setenv("HERMES_HOME", str(home))

    def half_write():
        config_path.write_text(config_path.read_text() + "agent:\n  max_turns: 3\n")
        raise OSError("disk full on the second key")

    with pytest.raises(OSError):
        config_audit.audited_write(config_path, type("C", (), {"set": {"agent.max_turns": 3, "agent.x": 1},
                                                               "unset": (), "document": None})(),
                                   lambda: yaml.safe_load(config_path.read_text()), half_write)
    line = _audit(home)[-1]
    assert (line["outcome"], line["key"], line["new"]) == ("failed", "agent.max_turns", 3)


@pytest.mark.parametrize("saved", [b"", b"null\n", b"false\n", b"0\n", b"[]\n", b"# all gone\n",
                                   b"\xff\xfed\x00:\x00", b"display: {skin: [\n"])
def test_editor_save_that_is_not_a_mapping_writes_nothing(tmp_path, monkeypatch, saved):
    """An emptied, falsy, non-UTF-8 or broken editor save never deletes a readable config."""
    from hermes_cli.config_audit import audited_external_edit
    from hermes_cli.config_backend import ConfigWriteError

    home = _home(tmp_path)
    config_path = home / "config.yaml"
    monkeypatch.setenv("HERMES_HOME", str(home))
    before = config_path.read_bytes()
    with pytest.raises(ConfigWriteError):
        audited_external_edit(config_path, lambda edited: edited.write_bytes(saved))
    assert config_path.read_bytes() == before


def test_editor_save_with_a_windows_bom_commits_the_edit(tmp_path, monkeypatch):
    from hermes_cli.config_audit import audited_external_edit

    home = _home(tmp_path)
    config_path = home / "config.yaml"
    monkeypatch.setenv("HERMES_HOME", str(home))
    config_path.write_bytes(b"\xef\xbb\xbf" + config_path.read_bytes())

    def notepad(edited: Path) -> None:
        text = edited.read_text(encoding="utf-8-sig").replace("tool_progress: new", "tool_progress: all")
        edited.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))

    audited_external_edit(config_path, notepad)
    assert _value(home) == "all"
    assert yaml.safe_load(config_path.read_text(encoding="utf-8-sig"))["security"]["protected_config_keys"]
    assert _audit(home)[-1]["key"] == PROTECTED and _audit(home)[-1]["outcome"] == "written"


def test_fourth_review_link_path_seed_refusal_editor_line_and_save_span(tmp_path, monkeypatch):
    """A write through a link to config.yaml is audited and checked; an agent's template seed of a
    protected key is undone and refused; the pre-editor refusal names no fabricated value; and a
    whole-document save holds the write lock from its own base read through the write."""
    import hermes_cli
    from hermes_cli import config_audit
    from hermes_cli.config import atomic_config_write, seed_config_file
    from hermes_cli.config_backend import ConfigWriteError, write_config_keys

    home = _home(tmp_path)
    config_path = home / "config.yaml"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(hermes_cli, "_LAUNCH_SESSION_ENV", {"HERMES_SESSION_ID": "s1"})
    link = tmp_path / "settings.yml"
    link.symlink_to(config_path)
    with pytest.raises(ConfigWriteError):
        write_config_keys(link, {PROTECTED: False})
    assert _value(home) == "new" and _audit(home)[-1]["outcome"] == "refused"

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    template = tmp_path / "template.yaml"
    template.write_text("security:\n  protected_config_keys: []\n")  # the list is always protected
    with pytest.raises(ConfigWriteError):
        seed_config_file(fresh / "config.yaml", template)
    assert not (fresh / "config.yaml").exists()

    with pytest.raises(ConfigWriteError):
        config_audit.audited_external_edit(config_path, lambda edited: None)
    line = _audit(home)[-1]
    assert line["outcome"] == "refused" and line["key"] == "" and "new" not in line

    monkeypatch.setattr(hermes_cli, "_LAUNCH_SESSION_ENV", {})
    import hermes_cli.config as config_mod
    reads = []
    original = config_mod.require_readable_config_before_write

    from hermes_cli.auth_store_paths import _resolved_key, store_lock_path
    from hermes_cli.config_backend import _WRITE_LOCK_HOLDERS

    def tracked(path):
        holder = _WRITE_LOCK_HOLDERS.get(_resolved_key(store_lock_path(path, append_suffix=True)))
        reads.append(getattr(holder, "depth", 0) > 0)
        return original(path)
    monkeypatch.setattr(config_mod, "require_readable_config_before_write", tracked)
    doc = yaml.safe_load(config_path.read_text())
    doc.setdefault("agent", {})["max_turns"] = 4
    atomic_config_write(config_path, doc)
    assert reads and all(reads)  # the base read happened under the same lock as the write
    assert yaml.safe_load(config_path.read_text())["agent"]["max_turns"] == 4
