# Verified model config edits

Fork patch identity: `verified-model-config-edits`.

Contract tests: `tests/hermes_cli/test_update_config_migration_on_current.py`, `tests/hermes_cli/test_set_config_value.py`.

The updater's model/MoA recovery from [upstream #100514](https://github.com/NousResearch/hermes-agent/pull/100514) inferred that any difference from the pre-update snapshot was accidental. That can overwrite an intentional edit made during the update. Keep the snapshot available, report differences by key without printing their values, and leave current settings alone when the writer is unknown. The cron recovery paths are independent.

A direct `hermes config set` for the default model or provider must read back the effective configuration, including managed overlays, before reporting success. A last-known-good result from a failed config read is not verification. This check does not imply that existing sessions have changed models.

The regression in `tests/hermes_cli/test_update_config_migration_on_current.py` takes a real snapshot, changes the model route, and runs update completion against a disposable profile. `tests/hermes_cli/test_set_config_value.py` checks that a write which did not take effect cannot report success. Retire this fork change when released upstream preserves acknowledged concurrent edits and verifies the effective value before confirming a set. Deliver through the maintained fork; no upstream publication is part of this patch.
