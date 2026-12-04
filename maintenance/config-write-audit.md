# Config Write Audit And Protected Keys

Load when changing `hermes_cli/config_backend.py`'s user-layer write funnel, `hermes config set`/`unset`, how a process recognises it was launched inside an agent session, or `security.protected_config_keys`.

## Provenance And Adoption

Fork patch identity: `config-write-audit`.

`display.platforms.telegram.tool_progress` was turned off silently twice, once between 2026-09-29 and 2026-10-01 and again on 2026-12-03 at 9:46 AM PT, by an agent turn running `hermes config set` for an unrelated Kanban card. Nothing recorded who wrote it. Upstream had no audit or protected-key mechanism on 2026-12-03. Open upstream [#104109](https://github.com/NousResearch/hermes-agent/pull/104109) logs only `config set`/`unset`, not migrations, `save_config`, `/focus` or TUI writes, and has no refusal path.

Every user-layer write already funnels through `config_backend.write_config_document`, `write_config_keys` and `write_changes`, so one hook there (`hermes_cli/config_audit.py`) covers every writer without touching any caller.

## Contract

- Each changed leaf is one JSON line in `<home>/logs/config-audit.log`, mode 0600: time, outcome (`written` or `refused`), dotted key, old and new value with credential-shaped keys masked, session, platform, Kanban task, whether the process was launched in an agent session, whether user intent was declared, pid, ppid and the command words. Values on the command line are never logged raw.
- An agent session is a process launched with session markers, snapshotted at `hermes_cli` import as `_LAUNCH_SESSION_ENV`. A long-lived host (gateway, TUI, interactive CLI) binds sessions after start, so the user's own slash commands, such as `/focus`, are audited but never refused.
- A change from an agent session to a key in `security.protected_config_keys`, or to the list itself, is refused with `ConfigWriteError(code="config_key_protected")`, logged, and nothing is written, unless the write carries `--user-intent` or runs inside `config_audit.user_intent()`. The list is read from disk before the write, so one write cannot unprotect and change a key together.
- An unreadable `config.yaml` before a write refuses the write, matching the other fail-closed guards. A failed audit append logs a warning and never blocks the user's write.

## Verification

```bash
scripts/run_tests.sh tests/hermes_cli/test_config_audit.py tests/hermes_cli/test_config_save_integrity.py tests/hermes_cli/test_set_config_value.py tests/hermes_cli/test_config_backend.py
```

## Retirement And Rollback

Retire when an upstream release audits every config write and refuses agent writes to owner-protected keys, and `tests/hermes_cli/test_config_audit.py` passes against it without this patch. Revert the commit carrying this identity to roll back. The audit log is append-only output, and there is no state migration.

Contract tests: `tests/hermes_cli/test_config_audit.py`.
