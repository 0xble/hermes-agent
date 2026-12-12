"""The prune and batched-delete tests' store: ``test_hermes_state``'s holder adapter, plus the old store's prune
and delete call names composed from the backend's verbs as their production callers compose them.

``prune_sessions`` runs ``store.maintenance.prune_sessions`` then ``session_retention.after_sessions_removed``
(the plugin hook, retired-media collection, transcript files), as ``gateway.session_prune`` does. The delete names
call the holder-level verbs, which raise the store's own SQLite errors as the old store did.
"""

from __future__ import annotations

from pathlib import Path

from persistence.housekeeping.maintenance import PruneCriteria
from tests.persistence_sqlite.core.test_hermes_state import SessionDB as _HolderSessionDB, _VERBS, _media_root


class SessionDB(_HolderSessionDB):
    """``SessionDB(path)``: a store holder on *path* answering the old store's prune and delete names."""

    def prune_sessions(self, older_than_days=90, source=None, sessions_dir=None, exclude_active_write_guards=False,
                       deleted_ids=None, within_deletion_window=False, max_seconds=None, **filters):
        outcome = self.store.maintenance.prune_sessions(
            older_than_days, source, criteria=PruneCriteria(**filters),
            exclude_active_write_guards=exclude_active_write_guards, media_root=_media_root(),
            within_deletion_window=within_deletion_window, max_seconds=max_seconds)
        if deleted_ids is not None:
            deleted_ids.extend(outcome.deleted_ids)
        self._removed(outcome.deleted_ids, reason="prune", sessions_dir=sessions_dir)
        return outcome.count

    def delete_session(self, session_id, sessions_dir=None, expected_delete_ids=None, expected_display_messages=None,
                       exclude_active_write_guards=False, include_compression_chain=False):
        removed = _VERBS["delete_session"](
            self, session_id, sessions_dir, expected_delete_ids, expected_display_messages,
            exclude_active_write_guards, include_compression_chain, media_root=_media_root())
        self._removed(removed, reason="delete", primary=session_id, sessions_dir=sessions_dir)
        return bool(removed)

    def delete_sessions(self, session_ids, sessions_dir=None, exclude_active_write_guards=False, skipped_ids=None,
                        include_compression_chain=False):
        count, removed = _VERBS["delete_sessions"](
            self, session_ids, sessions_dir, exclude_active_write_guards, skipped_ids, include_compression_chain,
            media_root=_media_root())
        self._removed(removed, reason="delete", sessions_dir=sessions_dir)
        return count

    def _removed(self, removed, *, reason, primary=None, sessions_dir=None):
        from session_retention import after_sessions_removed
        after_sessions_removed(self.store, Path(self.db_path).parent, removed, reason=reason, primary=primary,
                               sessions_dir=sessions_dir)
