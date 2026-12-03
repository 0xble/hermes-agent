"""agent.log completion lines name the call (redacted, allowlisted) and skill_view logs stage timings."""
import json
import logging

from agent.display import tool_args_log_summary


def test_terminal_command_truncated_to_80_and_single_line():
    out = tool_args_log_summary("terminal", {"command": "echo " + "a" * 200 + "\nsecond"})
    value = out.split("=", 1)[1]
    assert out.startswith("command=") and len(value) <= 80 + 2 and "\\n" not in value and "second" not in value


def test_secrets_are_redacted_before_truncation():
    token = "sk-" + "A1b2C3d4" * 6
    out = tool_args_log_summary("terminal", {"command": f"curl -H 'Authorization: Bearer {token}' https://x"})
    assert token not in out


def test_content_bearing_args_are_never_logged():
    out = tool_args_log_summary("write_file", {"path": "/tmp/a.txt", "content": "SECRET BODY"})
    assert "SECRET BODY" not in out and "/tmp/a.txt" in out
    assert tool_args_log_summary("unknown_tool", {"text": "hello"}) == ""
    assert tool_args_log_summary("terminal", None) == ""


def test_skill_and_search_args():
    assert "name='foo'" in tool_args_log_summary("skill_view", {"name": "foo", "file_path": "references/a.md"})
    assert "file_path='references/a.md'" in tool_args_log_summary("skill_view", {"name": "foo", "file_path": "references/a.md"})
    assert "pattern='x.*y'" in tool_args_log_summary("search_files", {"pattern": "x.*y", "path": "."})
    assert "queries=" in tool_args_log_summary("tool_search", {"queries": ["gmail send"]})


def test_skill_view_logs_stage_timings(tmp_path, monkeypatch, caplog):
    home = tmp_path / "home"
    skill = home / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\nbody\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    from tools import skills_tool

    with caplog.at_level(logging.INFO, logger=skills_tool.__name__):
        out = skills_tool._skill_view_with_bump({"name": "demo"}, task_id="t1")
    assert json.loads(out).get("success") is True
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("skill_view demo"))
    for stage in ("resolve=", "read=", "readiness=", "render=", "usage_bump=", "total_ms="):
        assert stage in line


def test_executor_suffix_never_raises_and_formats():
    from agent.tool_executor import _log_args_suffix

    assert _log_args_suffix("terminal", {"command": "ls"}) == " [command='ls']"
    assert _log_args_suffix("terminal", object()) == ""
    assert _log_args_suffix("nope", {"x": 1}) == ""
