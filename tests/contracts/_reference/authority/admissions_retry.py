"""The reference's automation retry clock, pause-notice markers, the unstarted-claim requeue and the captured-result adoption.

A refused automation claim keeps its admission in the FIFO; only its backoff clock lives in the meta space under
``("automation_refusal", admission_id)``. A pause episode's told marker lives under ``("pause_notice", admission_id)`` of
the episode's oldest ``unknown`` admission. Each write is one ``AuthorityState.transaction``.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Mapping, Sequence

from agent.turn_failure_copy import FAILED_TURN_DISPLAY_KIND
from persistence.authority.admissions import AdmissionRecord
from persistence.authority.vocabulary import STEERING
from persistence.core.conventions import RowVisibility

from .._authority import session_runtime
from . import admissions_rows as rows

_REFUSAL = "automation_refusal"
_PAUSE_TOLD = "pause_notice"


def _clock_key(admission_id: str) -> tuple[str, str]:
    return (_REFUSAL, admission_id)


def _readable_again(row: Mapping[str, Any] | None) -> bool:
    """A row a claim can read again: back in the FIFO, under a live claim, or handed to one as a steer."""
    return row is not None and (row["status"] in ("queued", "started") or row["outcome"] == STEERING)


def _orphaned_clocks(authority: Mapping[str, Any]) -> list[Any]:
    return [key for key in authority["meta"] if isinstance(key, tuple) and key[:1] == (_REFUSAL,)
            and not _readable_again(authority["admissions"].get(key[1]))]


def _unknown_head(authority: Mapping[str, Any], session_id: str) -> str | None:
    return next((row["admission_id"] for row in rows.session_rows(authority, session_id) if row["status"] == "unknown"), None)


class AdmissionRetryMixin:
    """Mixed into ``InMemoryAdmissionRepository``."""

    # ── automation retry clock ───────────────────────────────────────────

    def retry_clock(self, *, admission_id: str) -> Mapping[str, Any]:
        return dict(self._state().snapshot["meta"].get(_clock_key(admission_id)) or {})

    def retry_clock_cleanup_due(self, *, admission_id: str) -> bool:
        authority = self._state().snapshot
        return _clock_key(admission_id) in authority["meta"] or bool(_orphaned_clocks(authority))

    def clear_retry_clock(self, *, epoch: int, admission_id: str) -> None:
        state = self._state()
        with state.transaction() as staged:
            authority = staged.authority
            state.require_epoch(authority, epoch)
            for key in [_clock_key(admission_id), *_orphaned_clocks(authority)]:
                authority["meta"].pop(key, None)

    def defer_refused(self, *, epoch: int, admission_id: str, generation: int, retried: bool,
                      stop_accepted: Callable[[], bool], exhaustion_due_at: float | None = None,
                      since: float | None = None, transcript_mark: int | None = None) -> bool:
        state = self._state()
        with state.transaction() as staged:
            authority = staged.authority
            state.require_epoch(authority, epoch)
            row = rows.admission(authority, admission_id)
            key = _clock_key(row["admission_id"])
            if (retried and row["status"] == "queued" and row["owner_epoch"] is None and row["generation"] is None
                    and key in authority["meta"]):
                return True
            if row["status"] != "started" or row["owner_epoch"] != epoch or row["generation"] != generation:
                raise rows.stale("admission", admission_id)
            if stop_accepted():
                authority["meta"].pop(key, None)
                return False
            row.update(status="queued", owner_epoch=None, generation=None)
            prior = authority["meta"].get(key) or {}
            attempt = prior.get("attempt", 0) + 1
            now = time.time()
            if exhaustion_due_at is None:
                attempt = min(4, attempt)
                due_at = now + min(60.0, 10.0 * 2 ** (attempt - 1))
            else:
                due_at = exhaustion_due_at
                if type(transcript_mark) is int:
                    self._archive_unstarted_turn(authority, staged.scope, row["target_session_id"], transcript_mark)
            clock = {"attempt": attempt, "due_at": due_at}
            if prior.get("exhausted") or exhaustion_due_at is not None:
                clock.update(exhausted=True, since=prior.get("since", now if since is None else since))
            authority["meta"][key] = clock
            return True

    def record_retry_stop(self, *, epoch: int, key: str, stamp: float) -> None:
        state = self._state()
        with state.transaction() as staged:
            state.require_epoch(staged.authority, epoch)
            meta = staged.authority["meta"]
            stop = ("automation_stop", key)
            meta[stop] = max(stamp, meta.get(stop, stamp))
            for k in list(meta):
                if isinstance(k, tuple) and k[:1] == ("automation_stop",) and meta[k] < stamp - 7 * 86400:
                    del meta[k]

    def retry_view(self, *, admission_id: str, keys: Sequence[str]) -> tuple[Mapping[str, Any], Mapping[str, float]]:
        meta = self._state().snapshot["meta"]
        stamps = {key: meta["automation_stop", key] for key in keys if ("automation_stop", key) in meta}
        return dict(meta.get(_clock_key(admission_id)) or {}), stamps

    def adopt_captured(self, *, epoch: int, admission_id: str, generation: int) -> AdmissionRecord | None:
        state = self._state()
        with state.transaction() as staged:
            authority = staged.authority
            state.require_epoch(authority, epoch)
            row = rows.admission(authority, admission_id)
            if row["status"] == "terminal":
                return rows.record(row)
            target = row["target_session_id"]
            rows.require_session(staged.scope, target)
            if (row["status"] not in ("unknown", "started") or row["generation"] != generation
                    or session_runtime(authority, target)["generation"] != generation):
                return None
            # The captured executor's workers retire under the row's own epoch before the row moves to this one.
            rows.retire_workers(authority, row, row["owner_epoch"])
            row.update(status="started", owner_epoch=epoch)
            return rows.record(row)

    # ── pause notices ────────────────────────────────────────────────────

    def pause_notice_told(self, session_id: str) -> bool:
        authority = self._state().snapshot
        head = _unknown_head(authority, session_id)
        return head is not None and (_PAUSE_TOLD, head) in authority["meta"]

    def record_pause_notice(self, *, epoch: int, session_id: str) -> None:
        state = self._state()
        with state.transaction() as staged:
            authority = staged.authority
            state.require_epoch(authority, epoch)
            for key in [key for key in authority["meta"] if isinstance(key, tuple) and key[:1] == (_PAUSE_TOLD,)]:
                row = authority["admissions"].get(key[1])
                if row is None or row["status"] != "unknown":
                    del authority["meta"][key]
            head = _unknown_head(authority, session_id)
            if head is not None:
                authority["meta"][(_PAUSE_TOLD, head)] = "1"

    # ── unstarted claim ──────────────────────────────────────────────────

    def requeue_unstarted(self, *, epoch: int, admission_id: str, generation: int, transfers: Sequence[str] = (),
                          transcript_mark: int | None = None) -> bool:
        state = self._state()
        with state.transaction() as staged:
            authority = staged.authority
            state.require_epoch(authority, epoch)
            row = rows.admission(authority, admission_id)
            if row["status"] != "started" or row["owner_epoch"] != epoch or row["generation"] != generation:
                return False
            row.update(status="queued", outcome=None, generation=None)
            for transfer in transfers or ():
                rows.requeue_transfer(authority, transfer, epoch, generation)
            if type(transcript_mark) is int:
                self._archive_unstarted_turn(authority, staged.scope, row["target_session_id"], transcript_mark)
            rows.bump_revision(authority, row["target_session_id"])
            return True

    def _archive_unstarted_turn(self, authority: Mapping[str, Any], tables: dict[str, Any], session_id: str, mark: int) -> None:
        """Deactivate the exact shape a turn leaves without a model call (its one input row, then at most the failed-turn
        boundary) on the tip of the session's physical transcript; any other shape is left as it is."""
        target = rows.chain_tip(self._backend, tables, rows.physical_target(self._backend, authority, tables, session_id))
        transcript = tables.get("messages", {}).get("transcripts", {}).get(target)
        if transcript is None:
            return
        tail = sorted((row for row in transcript.active() if row.id > mark), key=lambda row: row.id)
        if (not tail or len(tail) > 2 or tail[0].message.role != "user" or tail[0].message.observed
                or tail[0].message.compressed_summary
                or (len(tail) == 2 and (tail[1].message.role != "assistant"
                                        or tail[1].message.display_kind != FAILED_TURN_DISPLAY_KIND))):
            return
        for row in tail:
            row.visibility = RowVisibility.REWOUND
        transcript.recount()
