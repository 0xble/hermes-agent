# Desktop idle session refresh cost

Fork patch identity: `desktop-idle-cpu`.

## Required behavior

Use the upstream session list revision and bounded change journal. The
watcher checks the file identity, revision and schema version in read-only
mode. The UI compares the changed rows before emitting a notice. Heartbeats,
transcript writes and no-op updates must leave the list alone. A project move
outside the recent window must still name the changed session.

Both writable schema paths retire the old rowid triggers and leave their
journal rows available for rollback. Repair missing columns before installing
the current trigger. Compare text with binary collation and check SQLite
storage classes so legacy column definitions cannot hide edits. Reuse settled
triggers to avoid taking the writer lock on subsequent opens.

Session IDs survive physical row moves. A schema change, including VACUUM or
a SQLite restore, invalidates the old revision. Without revision triggers or
WAL mode, use the content digest. A raw copy over a closed rollback-journal
database can tie the old revision and schema version on the same inode.
Encode scalar values with their exact types and binary doubles. This digest
stays local to the reader and requires no deserialization.

Count compaction writes from each statement, excluding journal and search
index writes. Include completed statements in rolled-back attempts.

Recent session lists must choose their ordered page before transcript preview
projection. Compression-lineage recency, search filters, pagination and pinned
backfill retain their existing contracts. CR/LF normalization preserves character
length, so preview windows can be sliced first; legacy BLOB messages still use
text character boundaries.

## Provenance and adoption

The earlier watcher repeatedly formatted every session row while the gateway
updated its heartbeat. The session sidebar also built previews for rows that
fell outside the requested page. Preserve the polling cadence, failed-read
fallback and bounded preview cost.

Owning surfaces are `tui_gateway/change_watcher.py`,
`persistence/sqlite/housekeeping/maintenance.py`, `persistence/sqlite/_schema_ddl.py` and
`list_sessions_rich` in `persistence/sqlite/conversation/_store/sessions.py`. Deterministic cost
and semantic regressions live in `tests/tui_gateway/test_change_watcher_sessions.py`
and `tests/hermes_cli/test_session_skill_previews.py`; existing lineage, paging,
archive/pin and sidebar-cache tests cover the surrounding behavior.
Trigger migration and publication accounting are covered by
`tests/persistence_sqlite/core/test_session_signature_triggers.py`,
`tests/persistence_sqlite/core/test_publication_rowcounts.py` and
`tests/persistence_sqlite/core/test_publication_wait_budget.py`.

The native journal replaces the fork's second set of session triggers.
During release reconciliation retain these cost bounds unless the adopted query
plan and signature implementation independently satisfy the regression tests.
Retire the patch when the accepted baseline supplies equivalent bounded work.
Rollback by reverting the commit carrying `Fork-Patch: desktop-idle-cpu`.

Contract tests: `tests/tui_gateway/test_change_watcher_sessions.py`, `tests/hermes_cli/test_session_skill_previews.py`, `tests/persistence_sqlite/core/test_session_signature_triggers.py`, `tests/persistence_sqlite/core/test_publication_rowcounts.py`, `tests/persistence_sqlite/core/test_publication_wait_budget.py`.
