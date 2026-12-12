# Typed messages preempt autonomous turns

Load this unit when changing busy-session admission, `busy_input_mode`, goal
continuations, boot auto-resume, completion follow-ups, heartbeats, or relay
classification.

## Required behavior

- With `busy_input_mode: queue`, a typed message still waits behind a turn the
  user opened. That is why the mode exists: follow-ups must not cut into the
  user's own work.
- A turn nobody typed is different. Goal continuations, boot auto-resume,
  completion and background-process follow-ups, heartbeats, `/loop` wakeups and
  agent relays (`[relay from=... receipt=...]` edge header) run in the same
  session and can last an hour. A typed message arriving during one of them
  redirects it: an in-flight model request is re-issued with the message, a
  foreground terminal command yields to the background registry, and nothing is
  killed. If redirect declines or the message contains media, the message keeps
  its own queued turn and the gateway asks the machine turn to yield.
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
- `busy_input_mode: steer` (including a meeting-lane topic) cuts autonomous turns
  the same way. Steering a typed message into a machine turn makes it wait for
  that turn's next tool boundary, which can be minutes.
- Queued unattended rows (goal continuations, loop wakeups, relays, cron
  deliveries, delegation and process completions) yield their FIFO place to the
  first person's row behind them. Machine rows keep their order among
  themselves.
- Relays and other agent-origin messages never preempt.
- While a person is attended in a topic, a queued relay, cron delivery or Kanban
  wake at the FIFO head waits unclaimed until the topic goes idle or 10 minutes
  pass, so a message typed a moment later is not stuck behind a turn claimed
  first. The hold deadline is durable per admission, so stacked rows and a
  gateway restart cannot renew it. The topic's own delegation and process
  completions, goal and loop wakes, and any relay or cron whose title starts
  with the urgent marker run at once.

- For 30 minutes after a genuine human message, every main-agent request in
  that topic carries the `interactive` proxy class, whatever started the turn.
  This does not depend on model routing or manual pins. Subagents stay `background`.

## Source surfaces

`gateway/run_busy.py`: `_human_preempts_autonomous_turn`, the `preempt` branch
in `_handle_active_session_busy_message` and `_resolve_busy_steer_or_redirect`.
`gateway/run_inbound.py` and `gateway/run_turn_pending_preemption.py`: the authority-owned busy path.
`gateway/run_goals.py`: post-turn continuation admission.
`gateway/session_automation_retry.py`: `claimable_head`.
`gateway/session_attended_hold.py`: durable `held_admissions`, checked through `SessionAuthority._claim_next`.
`gateway/run_turn_runner_attended.py`: `topic_attended`; `agent/proxy_request_class.py`: `turn_request_class`.

## Verification

`scripts/run_tests.sh tests/gateway/test_busy_human_preempts_autonomous.py tests/gateway/test_late_steer_reply_obligation.py tests/gateway/test_authority_busy_preempt_parity.py tests/gateway/test_authority_automation.py tests/gateway/test_telegram_goal_human_priority.py tests/gateway/test_attended_automation_hold.py`

The late-steer regression covers declined redirects, buffered successor delivery
exactly once, incorporated steering through busy/priority/slash/tool-redirect
routes, and a prior human obligation surviving a later leftover.

## Provenance

- Fork patch identity: `human-preempts-autonomous`.

- Evidence (2026-10-11): typed messages waited 57-85 minutes behind boot-resume,
  relay and cron turns in the same topic, including a request to pause the work
  that was running.
- Evidence (2026-12-03): in a steer-mode topic a typed message waited behind a
  relay turn and the 60-second background proxy hold while the person was in the
  topic.
- Evidence (2026-11-15): under the session authority, "check now" was admitted
  behind a 68-call goal turn and waited 12 minutes with no reply. Steering it in
  instead was reverted: a restart would have lost it.
- Upstream has no equivalent; upstream defaults to `interrupt`, which applies to
  every turn. Retire this when upstream distinguishes autonomous turns in busy
  admission.
- Rollback: revert the commit; behavior returns to plain queue semantics.

Contract tests: `tests/gateway/test_busy_human_preempts_autonomous.py`, `tests/gateway/test_late_steer_reply_obligation.py`, `tests/gateway/test_authority_busy_preempt_parity.py`, `tests/gateway/test_telegram_goal_human_priority.py`, `tests/gateway/test_attended_automation_hold.py`, `tests/gateway/test_unknown_synthetic_settles.py`, `tests/agent/test_proxy_request_class.py`.
