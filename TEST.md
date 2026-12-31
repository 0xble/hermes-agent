# Hermes acceptance tests

## Desktop messaging

Use the pinned Node and pnpm versions. Install dependencies at the repository
root with `pnpm install --frozen-lockfile`. The renderer uses a simulated API
and a test clock. It needs no credentials or running gateway.

```sh
pnpm --dir apps/desktop run test:ui \
  src/app/messaging/index.test.tsx \
  src/app/agent-settings/viewed-agent-owner.test.tsx
```

Close Messaging on either side of a successful restart and after a live update.
Advancing 4 seconds must produce no platform reads for the closed page. Keep
the page open and switch profiles during that delay. The new profile should
receive 1 read. A remote agent must receive no requests before it is opened.

## Telegram preview recovery

Run the isolated checks with the checkout's test interpreter and Telegram
dependencies. The platform test uses a disposable gateway and a local Bot API
stand-in. It needs no live account or credentials.

```sh
HERMES_PYTHON="$PWD/.venv/bin/python" scripts/run_tests.sh \
  tests/gateway/test_stream_flood_frozen_preview.py \
  tests/gateway/test_telegram_final_delivery.py \
  tests/e2e/core/platforms/test_telegram_stream_flood_finalize.py
```

After a refused edit and continuation, both a short and a long cooldown
must leave 1 complete message without a cursor. A replaced turn must stay
discarded. An empty continuation keeps its existing retry behavior.

## Goal turns and compacted history

Run in a clean checkout with a test environment. The local gateway journey
requires Linux. The other cases also run on macOS. Use the repository test
runner to isolate the profile and exclude live provider credentials.

```sh
HERMES_PYTHON="$PWD/.venv/bin/python" HERMES_TEST_WORKERS=2 \
  scripts/run_tests.sh tests/gateway/test_goal_single_pending_continuation.py \
  tests/gateway/test_goal_continuation_idle_admission.py \
  tests/gateway/test_telegram_goal_human_priority.py \
  tests/gateway/test_compacted_history_housekeeping.py
```

Check that a burst of prompts leaves 1 goal continuation, that a human can
still go first and that an idle turn waits before waking once. The journey
advances only the test gateway's goal clock. The housekeeping tests use
disposable stores to check backup identity, pins, interrupted work and search
results.

## Saved model choices

In the candidate checkout, set `HERMES_PYTHON` to the test interpreter. These
checks use temporary profiles, synthetic jobs and a local routing database.
They need no credentials, network, gateway or real profile.

```sh
scripts/run_tests.sh tests/hermes_cli/test_model_alias_migration.py \
  tests/hermes_cli/test_model_alias_db_migration.py \
  tests/hermes_cli/test_config_migration_transaction.py
```

Exercise `python -m hermes_cli.config_migrations_model_aliases --home DIR`
on a temporary profile with a legacy `model.attended` route, a different
explicit `attended` alias, a cron job pinned to `@attended` and a custom
fallback list. First append `--dry-run` and check that no input changed.
Applying the migration should remove automatic switching, keep the explicit
alias and ordered chain, and store the bare job alias. A second run should
report no changes. The job and a saved topic should resolve the explicit
alias through the native scheduler and gateway without making a model call.

## Reaction turn acceptance test

Run from the candidate's linked worktree with its existing `.venv`. This test needs neither model credentials nor a live gateway. It uses a Telegram adapter with a local, in-memory transport and never sends to Telegram or Slack.

```sh
scratch=$(mktemp -d "${TMPDIR:-/var/tmp}/hermes-reaction-test.XXXXXX") || exit
trap 'rmdir "$scratch" 2>/dev/null || :' EXIT
HERMES_HOME="$scratch" env -u __HERMES_ACTIVATED HERMES_PYTHON="$PWD/.venv/bin/python" \
  scripts/run_tests.sh -v tests/gateway/test_reaction_effect_policy.py tests/gateway/test_headless_completion_io.py
```

`test_queued_reaction_does_not_confirm_exact_draft` starts a new gateway epoch before draining the stored reaction. Its attempts to dispatch send, purchase, booking and hard-delete tools must be refused, and the exact draft must stay in the pending list. The following human approval runs the real send handler and moves the unchanged draft to the fixture outbox exactly once. The test also checks duplicates, a stale target and withdrawal on reset. The remaining cases check the allowlist, local goal and loop registration, and creation of a reminder through the real cron tool.
