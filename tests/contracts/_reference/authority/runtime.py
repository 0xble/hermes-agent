"""Reference implementation of ``SessionRuntimeRepository`` in memory, every verb implemented.

The verbs live in ``runtime_meta`` (epoch, picks, policy refresh, viewer closes, retirement reads, the ledger-gated ends) and ``mutation`` (``prepare_mutation``, ``mutate``), with the command handlers in ``mutation_commands`` and the guards and local snapshot in ``mutation_guards``. Every public method runs under the backend-wide lock, so a verb is one atomic step. The local policy receipt and history-control bindings are the binding reference's own stored values, so both repositories read one store.

Reference limits: ``mutate`` with ``Reset``, ``Branch`` or ``Compress`` runs its fences and then refuses ``CapabilityUnsupported`` (see ``mutation_commands``); the rewind receipt's ``target_message`` is the reference's replay projection of the row.
"""

from __future__ import annotations

import copy
from typing import Any, Callable, Mapping, TypeVar

from persistence.conversation.messages import ConversationRequest
from persistence.core.errors import AuthorityRefusal
from persistence.core.identity import SessionId

from .._authority import AuthorityState, authority_state, record_retirement
from ..backend import register_repository
from ..conversation.lineage import _CHAIN_CAP
from . import admissions_rows as rows
from .mutation_guards import _continuation_edges
from .mutation import RECEIPT_FAILPOINT, MutationMixin
from .runtime_meta import RuntimeMetaMixin

__all__ = ["RECEIPT_FAILPOINT", "InMemorySessionRuntimeRepository"]

_T = TypeVar("_T")
_LIVE_ADMISSIONS = ("queued", "started", "unknown")
_LIVE_WORKERS = ("registered", "running", "unknown")


class InMemorySessionRuntimeRepository(MutationMixin, RuntimeMetaMixin):
    """See ``persistence.authority.runtime.SessionRuntimeRepository`` for the contract each method implements."""

    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def _state(self) -> AuthorityState:
        return authority_state(self._backend, self._backend.scope)

    def _tables(self) -> dict[str, Any]:
        return self._backend.scope_store(self._backend.scope)

    def enter_privacy(self, session_id: str, publish: Callable[[tuple[Any, ...]], _T]) -> _T:
        """Every verb already runs under the backend-wide lock, so no write begins until ``publish`` returns."""
        from agent.incognito import privacy_transition

        if not isinstance(session_id, str) or not session_id:
            raise AuthorityRefusal("invalid_params")
        with privacy_transition():
            authority, tables = self._state().snapshot, self._tables()
            targets = self._runtime_lineage(authority, tables, session_id)
            if (any(w["session_id"] in targets and w["status"] in _LIVE_WORKERS for w in authority["workers"].values())
                    or any(r["target_session_id"] in targets and r["status"] in _LIVE_ADMISSIONS
                           for r in authority["admissions"].values())):
                raise AuthorityRefusal("session_busy")
            physical = rows.physical_target(self._backend, authority, tables, session_id)
            tip = self._backend.lineage.tip(SessionId(physical))
            prefix = self._backend.messages.read_conversation(tip, ConversationRequest(repair_alternation=True))
            return publish(prefix)

    def _runtime_lineage(self, authority: Mapping[str, Any], tables: Mapping[str, Any], session_id: str) -> set[str]:
        """The id and its local segment, its local owner's when the owner's receipt lineage holds it, and their
        compression chain in both directions."""
        targets = {session_id, rows.physical_target(self._backend, authority, tables, session_id)}
        owner = rows.local_lineage_owner(authority, tables, session_id)
        if owner != session_id:
            targets |= {owner, rows.physical_target(self._backend, authority, tables, owner)}
        sessions, frontier = tables.get("sessions", {}), list(targets)
        for _ in range(_CHAIN_CAP):
            frontier = [nxt for sid in frontier for nxt in _continuation_edges(sessions, sid) if nxt not in targets]
            if not frontier:
                return targets
            targets.update(frontier)
        raise AuthorityRefusal("storage_unavailable")

    # ── fixture seeding seams ─────────────────────────────────────────────────

    def seed_local_receipt(self, session_id: str, receipt: Mapping[str, Any]) -> None:
        """Store ``receipt`` where the binding reference keeps a local policy receipt."""
        from .bindings import _RECEIPT_PREFIX

        with self._state().transaction() as staged:
            staged.authority["meta"][_RECEIPT_PREFIX + session_id] = copy.deepcopy(dict(receipt))

    def seed_retirement(self, session_id: str, *, expires: bool = False) -> None:
        """Record the retirement marker of ``session_id`` alone; ``expires`` makes it a sweep's marker."""
        with self._state().transaction() as staged:
            record_retirement(staged.authority, session_id, expires=expires)


register_repository("runtime", InMemorySessionRuntimeRepository, {"authority_fences": True})
