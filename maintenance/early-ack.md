# Early acknowledgement

## Required behavior

A person's own turn that has posted nothing visible 30 seconds after it started gets exactly one short line, "Looking into it." (translated per locale). It goes out once, even if the send fails, and never repeats. It is not a status card and not the periodic heartbeat.

It never fires for cron, relay, Kanban, process, loop, goal, delegation or any other synthetic turn, for a bot-authored message, for a local viewer turn (TUI, Desktop, CLI), whose adapter shows nothing, or for a turn that has already posted anything (text, progress, a status card, or a clarify or approval prompt). An answer or prompt still being sent at the deadline also holds it back. A turn that ends, is stopped, is superseded by a newer run, or whose session is draining or restarting before the 30 seconds gets nothing.

The clock is the turn's own reply-latency receipt. It records `agent_start` and flips `visible` on a confirmed send, including a queue notice before admission. An in-band follow-up replaces the previous turn's timer even when both share a session slot. The line counts as the turn's first visible message, never as its answer, so the first-reply clock keeps running until real text lands.

`display.early_ack` turns it off globally or per platform. It defaults on, and off on platforms that cannot edit messages. It is independent of `display.long_running_notifications`, whose heartbeat starts after turn setup, repeats, and reads as a status card.

## Provenance and patches

Fork patch identity: `early-ack`.

Upstream `NousResearch/hermes-agent` main has the periodic heartbeat (`_run_agent_notify_long_running`, default interval 180 s) and no one-shot acknowledgement keyed to turn start. The heartbeat cannot be reused: it starts only once the agent is built, repeats, and is a status card. This patch schedules its own task at admission and cancels it when the turn ends.

## Verification

`tests/gateway/test_early_ack.py` drives the real admission path. A quiet user turn gets exactly one acknowledgement, timed from the turn's own `agent_start`. A turn that posted first, a turn waiting on its own clarify or approval prompt, an answer still sending at the deadline, a local viewer turn, a turn that ends inside the window, cron, process, Kanban, relay and loop turns, a bot-authored turn, and a platform with `early_ack` off all get none. Turning the heartbeat off does not suppress the acknowledgement.

For live verification, match `gateway_reply_latency` rows in `gateway.log` by `receipt_id`. Measure from `agent_start` to the first confirmed `first_visible`, not `first_reply`. A message already visible when the turn starts has zero wait. Count user turns with no matching `first_visible` as misses rather than dropping them from the denominator. `delivery_kind=ack_send` distinguishes an acknowledgement from other visible output.

## Retirement and rollback

Retire when an upstream release sends one acknowledgement 30 seconds after a person's turn starts and withholds it for synthetic turns and turns that already posted, with the regression passing on that release. Revert the patch and remove its test and this unit. `display.early_ack` is the runtime switch, so no revert is needed to silence it.

Contract tests: `tests/gateway/test_early_ack.py`
