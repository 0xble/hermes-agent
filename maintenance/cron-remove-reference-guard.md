# Cron remove reference guard

**Patch identity:** `cron-remove-reference-guard`.

`cronjob_manage` remove and `hermes cron remove` refuse to delete a job whose id, or whose
backticked name, appears in the prompt of another enabled job. A removed paused job that a live
prompt names as its contract owner made the referencing run abort. The refusal lists the
referrers. `allow_referenced=true` (CLI `--allow-referenced`) is the explicit override.

Source: `cron/job_references.py`, `tools/cronjob_tools.py` (`_action_remove`, schema,
`_HANDLER_FORWARDED_ARGS`), `hermes_cli/cron.py`, `hermes_cli/subcommands/cron.py`.

Not covered: scripts that hard-code job ids, disabled referrers, and the completed one-shot
retention sweep, which never removes paused jobs.

Proof: `tests/tools/test_cronjob_tools.py::TestRemoveRefusesReferencedJobs`.

Retire this patch only when upstream refuses removal of a referenced job with the same override.
