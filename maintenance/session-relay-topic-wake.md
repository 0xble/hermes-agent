# Session-relay topic wake

Fork patch identity: `session-relay-topic-wake`.

The session-relay plugin can open a Telegram DM topic that has no session and
admit its note as the first turn. The gateway starts the topic's session and
admits the note as a trusted producer turn on its own lane
(`gateway/session_relay_topic.py`). It posts nothing into the topic, neither an
opening brief nor anything in Brian's name, and it mints no connector
provenance.

Every other plugin keeps the origin rule that a plugin can continue a chat but
not open one (`_plugin_origin_admissible`). The relay-topic lane admits only:

- the `session-relay` producer,
- an origin that is exactly `{platform: telegram, chat_type: dm, chat_id, thread_id}`
  with positive numeric IDs and no caller-chosen sender,
- a chat the Telegram allowlist admits,
- an `await_dispatch=True` call that carries a correlation ID.

A keyed session-relay note into a topic the wake opened stays on this lane until
a human turn commits there. After that, the topic takes the ordinary keyed lane,
and the human turn's connector proof is never borrowed by a relay envelope.

A cancelled pin looks the same in the ledger whether or not it was ever claimed,
because settlement recovery clears the generation of a claim it hands back. Each
admission therefore carries a no-claim marker (`claim_state`) that triggers in
`hermes_state_common.DEFERRED_INDEX_SQL` flip to `claimed` on any claim of the
row or of another copy of the same wake, and never flip back.
`gateway/session_relay_verdict.py` reads a versioned verdict for one exact
accepted pin (`unrun`, `claimed`, `pending`, `consumed`, `unknown`), and
`take_verdict` lets one resubmitter take an `unrun` verdict. Rows without the
marker read `unknown`. The verdict injects nothing and changes no retry.
It covers accepted admissions only: a wake lost before any admission has no row
to judge.

Consumers: the session-relay plugin in `0xble/agents` (`topic-<thread>` targets
with `chat_id`) and relay's Hermes topic sender in `0xble/relay`.

Contract tests: `tests/gateway/test_session_relay_topic_wake.py`,
`tests/gateway/test_session_relay_verdict.py`,
`tests/hermes_state/test_admission_claim_marker.py`.

Verification: `scripts/run_tests.sh tests/gateway/test_session_relay_topic_wake.py tests/gateway/test_session_relay_verdict.py tests/hermes_state/test_admission_claim_marker.py`.

Removal: drop this unit when upstream offers a producer admission that opens a
topic without a visible post or connector provenance.
