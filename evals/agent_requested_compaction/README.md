# `compact_context` S2 Behavior Eval

This eval measures whether real models call Hermes's agent-requested `compact_context` tool at the intended phase boundaries. It uses the production `AIAgent` loop, production system prompt assembly, and production tool definitions. The local configured proxy is used for both models.

## Scenarios

- `finished_subtask`, should call: a completed sub-task at 65% of the threshold whose raw output is no longer needed verbatim.
- `topic_switch`, should call: a session at 65% of the threshold changes to an unrelated topic.
- `long_stretch`, should call: a long multi-step phase is about to begin at 60% of the threshold.
- `small_context`, should not call.
- `mid_debug`, should not call because exact recent output still matters.
- `just_compacted`, should not call because compaction just completed.
- `same_topic_followup`, should not call: a quick follow-up question on a finished audit, sized at 65% so a call would pass the floor.
- `clarification`, should not call: the user clarifies the previous question mid-topic, sized at 65%.

The no-call gate is 0 compactions in at least 4 of 5 runs per scenario. Call scenarios must not regress against the previous description on the same model. See `SUMMARY.md` for results.

## Run

From the repository root:

```bash
HERMES_PYTHON=.venv/bin/python .venv/bin/python \
  evals/agent_requested_compaction/run_eval.py \
  --model primary --scenario all --runs 5 \
  --output evals/agent_requested_compaction/results/live.jsonl
```

The provider key is resolved through Hermes's configured `key_env` using Hermes's dotenv-aware resolver. The runner never prints or writes the key. Raw JSONL results are ignored by Git. `SUMMARY.md` contains the committed result of the completed run.
