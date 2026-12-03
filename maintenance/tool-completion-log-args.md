# Tool completion log arguments

Load when changing the `agent.tool_executor` completion log lines or `skill_view` timing logs.

Fork patch identity: `tool-completion-log-args`.

## Required behavior

Every `tool <name> completed`, `failed` and `returned error` line in `agent.log` names the call with a short redacted summary of its identifying arguments, for example `[command='git status']`. `agent.display.tool_args_log_summary` reads only an allowlisted set of keys per tool (terminal command, skill name and file path, search pattern and path, query, URL, file path). It never reads message bodies, file contents, typed text, code or prompts. Values are force-redacted with `redact_sensitive_text`, collapsed to one line and cut to 80 characters. A tool outside the allowlist logs no arguments, and a summary failure never aborts the turn.

`skill_view` logs one `skill_view <name> stages_ms: resolve=.. read=.. readiness=.. render=.. usage_bump=.. total_ms=..` line per call, so slow skill loads can be attributed to a stage.

## Verification and retirement

Run `scripts/run_tests.sh tests/agent/test_tool_args_log_summary.py tests/tools/test_skills_tool.py tests/tools/test_skill_view_dedup.py`.

Upstream has no equivalent argument logging on the completion line (checked 2026-12-02). Retire this patch when upstream logs redacted call identity and skill_view stage timings.

Contract tests: `tests/agent/test_tool_args_log_summary.py`.
