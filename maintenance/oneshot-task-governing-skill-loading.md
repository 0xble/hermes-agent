# One-Shot Task-Governing Skill Loading

## Fork Patch Identity

This maintenance unit owns the fork patch identity `oneshot-task-governing-skill-loading`.

## Contract

A one-shot session keeps the finite-run footprint reduction: it omits skill-maintenance coaching. The tool policy still permits requested skill authorship. Its `## Skills` block is otherwise the interactive block: the model must load guidance for the work it will perform, the requested method and local constraints, even when it knows the generic process. Mention alone is not an assignment. Reuse guidance only while it remains available and current. There is no separate one-shot load instruction.

This keeps procedural skills discoverable in scripted evaluation, kanban workers, cron and `hermes -z`.

## Evidence And Disposition

An earlier revision gave one-shot sessions their own softer instruction ("load when it carries domain knowledge, task-specific procedures...; do not load unrelated skills merely because they describe broadly useful process"). Measured on the Claude route (`claude-opus-5-5`, 5 trials per Case, 0 invalid), with only that instruction swapped for the standard block: `skill-trigger-observability-positive-3` loaded 0/5 with the one-shot wording and 5/5 with the standard block. `skill-trigger-humanize-positive-1` and `-3` were 5/5 under both. The change is guidance-only. It does not force-load a named skill, change evaluator checks, or change tool permissions.

At the first preflight upstream's one-shot guidance carried the restrictive knowledge-only wording, and no equivalent upstream change was found in the bounded prior-art search.

The earlier contrast does not measure this shared wording. Keep the decision in `agent/prompt_builder.py` rather than a changing catalog, extra router or fixed count. Changing descriptions alone leaves the runtime instruction intact.

- **Upstream:** At `8dda6c9fdfd56de8fb3972330745d32e2538c699`, upstream still carries https://github.com/NousResearch/hermes-agent/pull/8209. Preserve its positive load requirement. Neither https://github.com/NousResearch/hermes-agent/pull/91127 (mandatory router first) nor https://github.com/NousResearch/hermes-agent/pull/70047 (fixed limit) meets this contract. Track https://github.com/NousResearch/hermes-agent/issues/102811. Retire when a released selector meets the same contract.

## Verification

- `scripts/run_tests.sh tests/agent/test_oneshot_footprint.py tests/agent/test_prompt_builder.py`
- `git diff --check`

Rendered-prompt tests establish the guidance and tool-availability contract, not actual model skill discovery. Behavioral claims require a healthy provider route and preserved trial traces.

## Retirement And Rollback

Retire this patch when upstream's one-shot matching-skill contract loads task-governing procedural skills without changing tool permissions or adding maintenance coaching. Roll back the index and paired prompt snapshots together. Restore the previous runtime and verify fresh sessions without rewriting existing prefixes. The owning commits carry `Fork-Patch: oneshot-task-governing-skill-loading`.

Contract tests: `tests/agent/test_oneshot_footprint.py`, `tests/agent/test_prompt_builder.py`, `tests/ci/test_prompt_surface.py`.