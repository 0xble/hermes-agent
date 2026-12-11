# One-Shot Task-Governing Skill Loading

## Fork Patch Identity

This maintenance unit owns the fork patch identity `oneshot-task-governing-skill-loading`.

## Contract

A one-shot session keeps the finite-run footprint reduction: `skill_manage` is hidden and skill-maintenance coaching is omitted. Its `## Skills` block is otherwise the interactive block: the model MUST load a skill that matches or is even partially relevant, erring toward loading, even when it already knows the generic process. There is no separate one-shot load instruction.

This keeps procedural skills discoverable in scripted evaluation, kanban workers, cron and `hermes -z`.

## Evidence And Disposition

An earlier revision gave one-shot sessions their own softer instruction ("load when it carries domain knowledge, task-specific procedures...; do not load unrelated skills merely because they describe broadly useful process"). Measured on the Claude route (`claude-opus-5-5`, 5 trials per Case, 0 invalid), with only that instruction swapped for the standard block: `skill-trigger-observability-positive-3` loaded 0/5 with the one-shot wording and 5/5 with the standard block. `skill-trigger-humanize-positive-1` and `-3` were 5/5 under both. The change is guidance-only. It does not force-load a named skill, change evaluator checks, or re-enable skill authoring.

At the first preflight upstream's one-shot guidance carried the restrictive knowledge-only wording, and no equivalent upstream change was found in the bounded prior-art search.

## Verification

- `scripts/run_tests.sh tests/agent/test_oneshot_footprint.py tests/agent/test_prompt_builder.py`
- `git diff --check`

Rendered-prompt tests establish the guidance and tool-availability contract, not actual model skill discovery. Behavioral claims require a healthy provider route and preserved trial traces.

## Retirement And Rollback

Retire this patch when upstream's one-shot matching-skill contract loads task-governing procedural skills without restoring one-shot skill authoring or maintenance coaching. Roll back by reverting the commits carrying `Fork-Patch: oneshot-task-governing-skill-loading`.

Contract tests: `tests/agent/test_oneshot_footprint.py`, `tests/agent/test_prompt_builder.py`.
