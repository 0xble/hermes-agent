# Config Write Audit And Protected Keys

Load when changing `hermes_cli/config_backend.py`'s user-layer write funnel, `hermes config set`/`unset`, how a process recognises it was launched inside an agent session, or `security.protected_config_keys`.

## Provenance And Adoption

Fork patch identity: `config-write-audit`.

`display.platforms.telegram.tool_progress` was turned off silently twice, once between 2026-09-29 and 2026-10-01 and again on 2026-12-03 at 9:46 AM PT, by an agent turn running `hermes config set` for an unrelated Kanban card. Nothing recorded who wrote it. Upstream had no audit or protected-key mechanism on 2026-12-03. Open upstream [#104109](https://github.com/NousResearch/hermes-agent/pull/104109) logs only `config set`/`unset`, not migrations, `save_config`, `/focus` or TUI writes, and has no refusal path.

Every user-layer write already funnels through `config_backend.write_config_document`, `write_config_keys` and `write_changes`, so one hook there (`hermes_cli/config_audit.py`) covers every writer without touching any caller. The two writes Hermes does not make key by key, the template seed and `hermes config edit`, are checked against the protected keys and logged by `config_audit._commit_external` after they land, and undone when refused. A write through a differently named link to `config.yaml` is audited as that file, and `_write_config_state` and `save_config` hold the write lock from their own base read through the write.

## Contract

- Each changed leaf, read back from the store after the write, is one JSON line in `<home>/logs/config-audit.log`, mode 0600: time, outcome (`written`, `refused`, or `failed` for whatever a grouped write committed before its error), dotted key, old and new value, session, platform, Kanban task, whether the process was launched in an agent session, whether user intent was declared, pid, ppid and the recognised command words. A write that changed nothing still logs a `no_change` line per requested key with its current value, and nothing is truncated. Everything at or under a credential-shaped key (`token`, `*_key`, `secret`, `password`, …) is masked at any depth, including child keys with ordinary names, lists of mappings and numeric values, and other strings go through the secret redactor. Argv beyond recognised command names is never logged. A bool and an int are different values (`true` vs `1`), as they are to YAML readers.
- An agent session is a process launched with session markers, snapshotted at `hermes_cli` import as `_LAUNCH_SESSION_ENV`. A long-lived host (gateway, TUI, interactive CLI) binds sessions after start, so the user's own slash commands, such as `/focus`, are audited but never refused.
- A change from an agent session at, under or above a key in `security.protected_config_keys` (`*` matches one segment, so `display.platforms.*.tool_progress` covers every platform), or to the list itself, is refused with `ConfigWriteError(code="config_key_protected")`, logged, and nothing is written, unless the write carries `--user-intent` or runs inside `config_audit.user_intent()`. `--user-intent` covers only its own command. Each requested key is checked as well as the predicted diff, so a keyed `None` (which deletes) is covered.
- The read, check, write and read-back run under `config.yaml.lock` (beside the resolved `config.yaml`, so an unwritable `logs/` only loses audit lines), so the policy checked is the one on disk when the write lands. `hermes config set`/`unset` hold that lock from the check through the command's last store write, and check every destination: the key as typed, its canonical and legacy paths, the `.env` name it is stored under (credential and env names are upper-cased, so a protection matches any typed case) and a mirrored terminal variable.
- `hermes config edit` from an agent session needs `--user-intent`, since an editor's change cannot be checked key by key; the edit's diff is logged after the editor exits. That refusal happens before the editor opens, so its line names no key or value. The lock is not held while the editor is open.
- An unreadable `config.yaml` before a write refuses the write, matching the other fail-closed guards. Building or appending audit lines can fail only as a logged warning, never as the writer's error.

## Verification

```bash
scripts/run_tests.sh tests/hermes_cli/test_config_audit.py tests/hermes_cli/test_config_save_integrity.py tests/hermes_cli/test_set_config_value.py tests/hermes_cli/test_config_backend.py
```

## Retirement And Rollback

Retire when an upstream release audits every config write and refuses agent writes to owner-protected keys, and `tests/hermes_cli/test_config_audit.py` passes against it without this patch. Revert the commit carrying this identity to roll back. The audit log is append-only output, and there is no state migration.

Contract tests: `tests/hermes_cli/test_config_audit.py`.
