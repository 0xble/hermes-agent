# User messages preempt machine-origin turns on authority and lease contention

Fork patch identity: `user-preempts-machine-turns`.

## Required behavior

A typed user message, voice note, audio, photo, video or document that arrives while an internal (machine-origin) turn owns
an authority session in `busy_input_mode: queue` must not wait for that turn to
finish. Internal turns include watch and process notifications, delegation
completions, and loop or goal wakes, all delivered with `internal=True`.

There are two contention paths. Authority-owned sessions enter
`gateway/run_inbound.py::_hm_admit_to_fifo` and `_hm_busy_preempt` before durable
FIFO admission; cold turns on a resolved session wait in
`SessionTurnLeaseRegistry.acquire` (`gateway/turn_lease.py`). Both paths preserve
the user's message as one queued FIFO row, then cooperatively soft-interrupt the
machine turn with no user text. On the authority path the interrupt starts from
the row's commit hook, never before: a cut turn's drain claims the next FIFO
head, so a cut that landed while the person's row was still in flight (a held
state.db writer) let a queued goal continuation run first. Admission never
waits on the interrupt or any pending-agent publication wait, which run in a
tracked background task.

Preemption happens only when all of these hold:

- the waiter is a genuine human user turn (`_is_human_event`, default-deny, not agent-origin text): typed `TEXT`,
  or `VOICE`, `AUDIO`, `PHOTO`, `VIDEO` or `DOCUMENT` (`_PREEMPTING_MEDIA_TYPES`); bot, webhook, notification-stamped
  and connector-relayed typed text or media stays queued
- the holder's event is internal
- the busy mode is `queue` or `interrupt`, or `steer` when the message cannot be steered into the machine turn
- the holder agent has no active subagents and no compression in flight
- the holder has a live agent (a pending sentinel or missing agent means wait)

Only typed `TEXT` and the media above, in `queue` mode, preempt when `_is_human_event` accepts the event; bot, webhook,
notification-stamped and connector-relayed typed text no longer preempts, a deliberate change from main under the
default-deny classifier. In `steer` mode the message is steered into a live machine turn when it can be; when
it cannot (the agent is still starting or declines the steer), the message is kept as a queued row and the machine
turn yields the same way, so a person never waits behind it. Plain text behind a live machine turn redirects it rather
than steering: a steer lands only at the turn's next tool result, while a redirect re-issues the in-flight model call
with the message (and degrades to steer during tool execution). A person's follow-up to their own turn keeps plain steer. Typed text behind a person's own turn stays silent, as on main, and media behind it
keeps main's busy handling.

For the authority path's pending-agent window, wait in the background on the
turn's `agent_published_event` or `turn_ended_event`, bounded by
`lease_wait_max_seconds()`, then re-check the same opener event, published agent,
and run generation. If the bound expires with no publication, the existing
queued acknowledgement is sent once and nothing is interrupted. This
keeps the wait a soft yield and prevents a late publication from interrupting a
successor turn; a pending-stop latch was not used because it is coupled to hard
stop attribution and would broaden the control path.

A preemption is scoped to the turn it was aimed at. Before `interrupt()` the
gateway stamps the target turn's context on the agent (`_gateway_preempt_ctx`); the
next turn's agent binding (`TurnContext.bind_agent_lifetime` → `settle_stale_preemption`) keeps a
gateway preemption only when the stamp is its own context and clears it otherwise. The
machine turn's finalizer clears interrupts before the gateway releases the slot, so a
preemption landing in that window would otherwise break the user's next turn at its
first iteration with no API call.

On the cold path the contention callback runs as a task beside the lease deadlines in
`SessionTurnLeaseRegistry._wait_for_lock`, so the 5 s restart-recovery spool and the
30 s notice are never held back by the long pending-agent wait.

The session task is never cancelled. Soft preemption is cooperative: if the
machine turn is inside a non-interruptible tool or step, it keeps the lease until
that step yields; the user message remains FIFO behind it and receives the
existing "Interrupting" acknowledgement instead of a second queued notice.

The cut machine turn sends nothing. `_hmwa_shape_agent_response` uses the interrupted result's
`interrupt_source=gateway_user_turn_preemption`, not the event that opened the turn. This covers goal
continuations and relays as well as machine follow-ups nested inside a human turn. The person's
message is already queued, so the unstarted-turn "send it again" notice would be false.

Contract tests: `tests/gateway/test_authority_busy_preempt_parity.py::test_typed_text_behind_machine_turn_is_soft_preempted_once`, `tests/gateway/test_authority_busy_preempt_parity.py::test_typed_text_behind_machine_turn_with_active_subagents_stays_queued`, `tests/gateway/test_authority_busy_preempt_parity.py::test_agent_origin_text_behind_machine_turn_does_not_preempt`, `tests/gateway/test_authority_busy_preempt_parity.py::test_relay_event_behind_machine_turn_does_not_preempt`, `tests/gateway/test_authority_busy_preempt_parity.py::test_typed_text_behind_a_persons_own_turn_still_queues_silently`, `tests/gateway/test_turn_lease_queue.py::test_pending_internal_holder_publishes_then_is_preempted_once`, `tests/gateway/test_turn_lease_queue.py::test_pending_internal_holder_releases_without_publication_and_is_not_preempted`, `tests/gateway/test_authority_busy_preempt_parity.py::test_pending_machine_turn_never_published_gets_one_queued_ack_and_no_interrupt`, `tests/gateway/test_authority_busy_preempt_parity.py::test_media_behind_machine_turn_is_soft_preempted_once`, `tests/gateway/test_authority_busy_preempt_parity.py::test_steer_mode_preempts_a_pending_machine_turn`, `tests/gateway/test_authority_busy_preempt_parity.py::test_steer_mode_redirects_a_live_machine_turn_at_once`, `tests/gateway/test_authority_busy_preempt_parity.py::test_pending_wait_ending_or_successor_turn_is_never_interrupted`, `tests/gateway/test_authority_busy_preempt_parity.py::test_adopt_agent_keeps_a_soft_preemption_but_still_drops_a_stale_stop`, `tests/gateway/test_authority_busy_preempt_parity.py::test_preemption_from_a_previous_generation_is_cleared_when_the_next_turn_adopts_the_agent`, `tests/gateway/test_authority_busy_preempt_parity.py::test_preemption_aimed_at_the_adopting_turn_is_kept`, `tests/gateway/test_authority_busy_preempt_parity.py::test_an_unstamped_user_interrupt_survives_adoption`, `tests/gateway/test_authority_busy_preempt_parity.py::test_preemption_after_the_machine_agent_finished_does_not_interrupt_the_next_user_turn`, `tests/gateway/test_authority_busy_preempt_parity.py::test_pending_timeout_ack_is_not_sent_once_the_slot_belongs_to_another_turn`, `tests/gateway/test_authority_busy_preempt_parity.py::test_agent_published_generation_is_never_none_for_a_pending_waiter`, `tests/gateway/test_turn_lease_queue.py::test_pending_holder_that_never_publishes_does_not_delay_the_restart_spool`, `tests/gateway/test_turn_lease.py::test_cancel_after_lock_won_while_contention_callback_runs_releases_lock`, `tests/gateway/test_turn_lease.py::test_second_cancel_while_cancelled_callback_unwinds_never_leaks_the_waiter`, `tests/gateway/test_telegram_goal_human_priority.py::test_preempted_unstarted_machine_turn_sends_no_resend_notice`, `tests/gateway/test_trailing_silence_marker.py::test_machine_preemption_shape_suppresses_partial_and_retry_copy`.

## Interrupt attribution on early returns

The gateway suppresses a preempted machine turn's reply only when its result
carries `interrupt_source == "gateway_user_turn_preemption"`. Every interrupted
return that skips `finalize_turn()` must call `stamp_interrupt_result()` before
`clear_interrupt()` resets `_tool_interrupt_reason` and `_interrupt_source`,
including message-less system stops:

- `abort_turn_on_interrupt()` (API-error recovery)
- the turn-lease early return in `agent/turn_facade_lease.py`

Without the stamp, the preemption returns `interrupted=True` with no source, so
the gateway cannot tell it from a user stop. Covered by
`tests/agent/test_system_machine_preemption.py` and
`tests/agent/test_turn_facade_lease.py::test_message_less_system_interrupt_keeps_its_source`.

## Upstream

Fork-only. Upstream has no machine-turn preemption on the turn-lease wait.
