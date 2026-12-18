# Retired incognito topics

Fork patch identity: `incognito`.
Fork-Patch-Backfill: 0da2bfc33ff6ac935bcb2d166e8f2f3f46f32457; incognito
Fork-Patch-Backfill: c8a5f90aa94daa49a530d49f30916846c18a53b5; incognito
Fork-Patch-Backfill: 6588f7a5e2e7dffafd4eab8db445e5cebb2f728c; incognito
Fork-Patch-Backfill: eb10530b561c5c30228386c062d3679b8edac945; incognito

Contract tests: `tests/plugins/test_telegram_update_admission.py`.

The fork no longer starts private intervals. Existing saved history and the old
`sessions/incognito.json` file stay in place. The Telegram adapter reads only the
chat and topic keys at connection time. It never restores a discarded conversation
or switches models.

A Telegram DM topic marked private before the upgrade rejects incoming messages
before plugin dispatch, attachment downloads or receipt writes. The sender can
start a new, saved topic. The adapter also filters the obsolete `/incognito`
command so it cannot become a normal prompt. An unreadable marker file stops
Telegram admission until the operator can recover it.

`tests/plugins/test_telegram_update_admission.py` covers edited messages,
callbacks, media, adopted threads, replies, adjacent conversations, unrecognized
markers and old commands. Remove marker handling when every formerly private
topic has been closed and no active installation needs those routes for rollback.
