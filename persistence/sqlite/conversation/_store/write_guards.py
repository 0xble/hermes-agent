"""Active turn-lease and compression-lock guards on session rows."""


from __future__ import annotations
from typing import Iterable
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import _check_transcript_write_guards


def _guarded_ids(holder: StoreHolder, conn, ids: Iterable[str]) -> set:
    """Ids in *ids* protected by a live turn lease / compression lock. Idle compression-ended
    parents are closed, not live, so they are not guarded (prune and delete share this)."""
    return {sid for sid in ids if _write_guards_reject(holder, conn, sid, allow_closed_compression_parent=True)}


def _write_guards_reject(holder: StoreHolder, conn, sid: str, **kwargs) -> bool:
    """True when a live turn lease / compression lock protects ``sid``; expired or
    dead-holder guards are reclaimed and fenced as a side effect."""
    from persistence.sqlite._state.errors import SessionCompressionInProgressError
    from persistence.sqlite._state.errors import SessionTurnLeaseLostError
    try:
        _check_transcript_write_guards(holder,
            conn, sid, compression_lock_holder=None, turn_lease_holder=None,
            reject_active_turn_lease=True, reject_active_compression_lock=True, **kwargs)
    except (SessionCompressionInProgressError, SessionTurnLeaseLostError):
        return True
    return False


def _holds_guard_readonly(holder: StoreHolder, conn, sid: str) -> bool:
    """True when ``sid`` has a compression lock or turn lease whose holder is not provably dead.
    Never deletes: expiry alone is not proof the holder is gone (a starved refresher renews it)."""
    from persistence.sqlite.conversation._store.compression import _session_turn_lease_key_on_conn
    from process_identity import holder_process_is_dead
    rows = [conn.execute("SELECT holder FROM compression_locks WHERE session_id = ?", (sid,)).fetchone(),
            conn.execute("SELECT holder FROM session_turn_leases WHERE conversation_id = ?",
                         (_session_turn_lease_key_on_conn(holder, conn, sid),)).fetchone()]
    return any(row is not None and not holder_process_is_dead(row["holder"]) for row in rows)
