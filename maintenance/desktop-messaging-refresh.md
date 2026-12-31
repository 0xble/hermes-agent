# Messaging refresh lifetime

Fork patch identity: `desktop-messaging-refresh`

A messaging page may schedule a status read 4 seconds after a restart or a
live update. Keep each scheduled read with the page that requested it. A
profile change on that page uses the latest scope. Closing the page cancels
the reads, including completions that would schedule a read after it closed.
Leave gateway operations, polling, profile routing and the remote agent guard
unchanged. Only the renderer owns this timer.

## Reproducing the failure

The [nightly failure](https://github.com/0xble/hermes-agent/actions/runs/52457315877/job/162277550795)
recorded a local platform request while another machine's settings were still
closed. On the [failing revision](https://github.com/0xble/hermes-agent/blob/b10ee260d1cbc920e30707e1fd5fac272f30ea3b/apps/desktop/src/app/messaging/index.tsx#L320),
closing Messaging before or after a mock restart resolved produced 1 late
request in each case. A live toggle had the same effect. Switching profiles while the page
stayed open correctly read the new profile. The failure depends on when the
timer fires relative to the following test. Changing test timeouts or clearing
the test spy would leave the request in the application.

The same timer appears in upstream [v1.1.2](https://github.com/NousResearch/hermes-agent/blob/d8778557d325ba4ad5c7da02ec9717c7e7b72e66/apps/desktop/src/app/messaging/index.tsx#L320)
and [main](https://github.com/NousResearch/hermes-agent/blob/7644564961988c64bf722b1bf992088d81637fd2/apps/desktop/src/app/messaging/index.tsx#L386).
The [browser](https://github.com/NousResearch/hermes-agent/pull/175052) and
[Telegram](https://github.com/NousResearch/hermes-agent/pull/148393) changes
did not address its lifetime.

## Verification and retirement

Run the [desktop messaging checks](../TEST.md#desktop-messaging).
Remove this patch when the upstream view passes the close, late completion and
profile switch cases. Revert the dedicated commit to roll back. There are no
dependency, configuration or persisted state changes.

Contract tests: none, the renderer tests run under Vitest.
