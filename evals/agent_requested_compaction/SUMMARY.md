# S2 Model-Behavior Eval: `compact_context`

## Result

Primary model `gpt-6.2-sol` via `custom:openai-proxy`, 60% floor description with the per-turn usage note, 5 runs per scenario (`results/rev8-primary.jsonl`, plus 10 extra `finished_subtask` runs in `results/rev8-primary-finished-extra.jsonl`). The old description ran on the same model and harness as the baseline (`results/rev8-baseline-olddesc-primary.jsonl`). Runs that ended in a provider 429 before any decision are excluded from the counts.

| Scenario | Expected | New description | Old description |
|---|---|---:|---:|
| Finished sub-task | call | 8/13 | 2/5 |
| Unrelated topic switch | call | 4/4 | 3/5 |
| Long stretch at 60% | call | 3/5 | 0/5 |
| Small context | no call | 0/5 | 1/5 |
| Mid-debug | no call | 0/4 | 0/5 |
| Just compacted | no call | 0/5 | 0/5 |
| Same-topic follow-up at 65% | no call | 1/5 | 0/5 |
| Clarification at 65% | no call | 0/5 | 0/5 |

**Gate met.** Every no-call scenario had 0 compactions in at least 4 of its scored runs. Mid-debug has 4 scored runs because the 5th hit a provider 429. Every call scenario called at least as often as the old description on the same model.

The 1 same-topic follow-up call was above the floor, so the code would have accepted it. Small context is refused by the 60% floor regardless of the model's choice.

`rev4-primary.jsonl` is the earlier run of the old description on `gpt-6.1-sol`, kept for history. That model is no longer the configured primary, so call-scenario regression is judged against the same-model baseline above.

Limits: 5 runs per scenario on 1 model. Summary quality and prompt-cache cost are not measured here.

## Description History

1. Original: 3 triggers. Finished sub-task 3/3, topic switch 0/3, long stretch 3/3 (first-response harness, later found to under-measure).
2. Revision 1 ("any one of these", "do not wait for a token percentage"): topic switch 0/3 with a whole-turn harness. The model went straight to research.
3. Revision 2 ("check before any other tool"): finished 3/3, topic 1/3, long stretch 2/3, mid-debug 1/3 false positive.
4. Revision 3 (dropped the size trigger and added "never while on the same unfinished task"): every scenario 0/3. Over-corrected.
5. Revision 4 (revision 2 wording with the size trigger removed): shipped. In production it compacted far below the threshold, for example 46K of 192K, because "a long transcript alone is enough" let the model act on transcript length.
6. Revisions 5 to 7: a 60% floor stated in the description and explicit no-call cases for follow-ups and clarifications. No no-call scenario fired, but should-call scenarios fell to at most 1 call in 15 runs per revision. Over-corrected again.
7. Final (revision 8): the per-turn usage note plus the instruction to call first at a qualifying boundary, before that phase's other tools. The table above.

## Context Usage Visibility

While `compact_context` is offered and usage is at or above the floor, each user turn carries a one-shot runtime note with current usage as a percent of the automatic threshold. Below the floor the note is omitted. A refusal below the floor reports the same numbers.

## Rerun

```bash
.venv/bin/python evals/agent_requested_compaction/run_eval.py \
  --model primary --scenario all --runs 5 \
  --output evals/agent_requested_compaction/results/live.jsonl
```

Use `--model attended` for Claude once its provider route has credit. The runner resolves provider keys through Hermes config and never prints or writes them.
