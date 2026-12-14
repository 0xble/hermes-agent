# Typed messages preempt autonomous turns

Load this unit when changing busy-session admission, `busy_input_mode`, goal
continuations, boot auto-resume, completion follow-ups, heartbeats, or relay
classification.

## Required behavior

- A diagnostic wake with muted presentation cannot answer a person. Keep its
  mute setting and queue the person's input as a separate turn, including
  priority redirects and explicit `/steer`. The authority can yield the wake
  once the new input commits. An ordinary visible turn still accepts steering.
- With `busy_input_mode: queue`, a typed message still waits behind a turn the
  user opened. That is why the mode exists: follow-ups must not cut into the
  user's own work.
- A turn nobody typed is different. Goal continuations, boot auto-resume,
  completion and background-process follow-ups, heartbeats, `/loop` wakeups and
  agent relays (`[relay from=... receipt=...]` edge header) run in the same
  session and can last an hour. A typed message arriving during one of them
  redirects it: an in-flight model request is re-issued with the message, a
  foreground terminal command yields to the background registry, and nothing is
  killed. When redirect declines (between a model response and its tool batch)
  the message is steered instead, so it reaches the model at the next tool
  boundary. A complete voice transcript can redirect the same machine turn after
  a generation check. Partial transcription keeps the media and caption together
  for admission. Photos and documents still queue.
- On Telegram, a model-only reminder to answer from verified results and
  preserve unfinished work joins the next complete tool batch only under real
  pressure: a person's follow-up committed to the queue behind this turn, or a
  human steer or redirect incorporated into it. Each new human steer renews it;
  machine steers never do. A turn with nobody waiting keeps working. The queued
  content is never injected, tools never replay and answers are not cut off. No
  new platform sends or progress settings. This is guidance, not a bound on
  model or tool runtime.
- The running turn answers incorporated typed input. Its reply expectation moves
  only when a steer is inserted into model history. Input buffered after the last
  boundary becomes a human successor without changing the predecessor's silence
  contract. A prior incorporated human input still requires a predecessor reply.
  The goal's post-turn continuation resumes the autonomous work.
- When a session authority owns a queue-mode route, the typed message keeps its own
  durable FIFO row. The gateway asks the exact running autonomous turn to yield
  cooperatively, without injecting the input into that turn or retrying an interrupted
  turn. Agent publication, compression and active subagent guards still apply.
- Classify the event actually running, not the event that opened the adapter's
  turn chain. For example, a queued goal follow-up is autonomous even when the
  chain began with a human. Recheck that event and generation after an async wait
  before interrupting, so the request never cuts a successor.
- A post-reply goal continuation uses the same authority queue as human inputs
  on the route. It cannot take an adapter pending slot ahead of a durable human
  row that is already waiting.
- Once the user has steered or redirected a turn (`_turn_user_intervened`), it
  is theirs and keeps queue semantics.
- Relays and other agent-origin messages never preempt.

## Source surfaces

`gateway/run_busy.py`: `_human_preempts_autonomous_turn`, the `preempt` branch
in `_handle_active_session_busy_message` and `_resolve_busy_steer_or_redirect`.
`gateway/run_inbound.py` and `gateway/run_turn_pending_preemption.py`: the authority-owned busy path.
`gateway/run_goals.py`: post-turn continuation admission.
`agent/plugin_live_notes.py`: combine reply guidance with existing host notices
and corrections before persistence. Keep the prompt prefix and tool results intact.

## Verification

`scripts/run_tests.sh tests/gateway/test_busy_human_preempts_autonomous.py tests/gateway/test_late_steer_reply_obligation.py tests/gateway/test_authority_busy_preempt_parity.py tests/gateway/test_authority_automation.py tests/gateway/test_telegram_goal_human_priority.py`

The late-steer regression covers declined redirects, buffered successor delivery
exactly once, incorporated steering through busy/priority/slash/tool-redirect
routes, and a prior human obligation surviving a later leftover. The muted
diagnostic cases in `tests/gateway/test_messaging_slash_command_fifo.py` also
exercise delivery through the adapter after the durable queue drains.

## Provenance

- Fork patch identity: `human-preempts-autonomous`.

- Evidence (2026-10-11): typed messages waited 57-85 minutes behind boot-resume,
  relay and cron turns in the same topic, including a request to pause the work
  that was running.
- Evidence (2026-11-15): under the session authority, "check now" was admitted
  behind a 68-call goal turn and waited 12 minutes with no reply. Steering it in
  instead was reverted: a restart would have lost it.
- Upstream `16f2d5e1526f` supports busy voice transcription but not the
  fork's autonomous-turn redirect and durable admission checkpoint.
  Exercise the model request with `scripts/run_tests.sh tests/agent/test_plugin_live_notes_delivery.py`.
- Upstream has no equivalent; upstream defaults to `interrupt`, which applies to
  every turn. Retire this when upstream distinguishes autonomous turns in busy
  admission.
- Rollback: revert the commit; behavior returns to plain queue semantics.

Contract tests: `tests/gateway/test_messaging_slash_command_fifo.py`, `tests/gateway/test_busy_human_preempts_autonomous.py`, `tests/gateway/test_late_steer_reply_obligation.py`, `tests/gateway/test_authority_busy_preempt_parity.py`, `tests/gateway/test_telegram_goal_human_priority.py`.
