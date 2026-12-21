"""The authority family's shared vocabulary: the admission digest and the constants admissions, workers and the gateway agree on.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

__all__ = [
    "validate_input",
    "worker_owners",
    "ADMISSION_QUEUE_MAX",
    "ADMITTED_REQUEST_CONFLICT",
    "CRON_PRINCIPAL_ID",
    "CRON_REQUEST_PREFIX",
    "LEGACY_CREATION_SOURCES",
    "LEGACY_LOCAL_SOURCES",
    "NOT_CLIENT_LABELS",
    "REPLY_SURFACES",
    "RETRY_HORIZON_S",
    "STEERING",
    "OwnerRule",
    "admission_fingerprint",
    "retry_input",
]

#: Queued inputs one session holds; ``admit`` refuses the next with ``queue_full``.
ADMISSION_QUEUE_MAX = 32

#: The field and detail of the one ``admission_conflict`` that proves the request was already admitted: this principal's request id on this target holds an admission with another payload. Every other conflict (route, binding, lineage) carries no such proof, so a client tells them apart by this field.
ADMITTED_REQUEST_CONFLICT = {"field": "request_id", "detail": "this request id was already admitted with another payload"}

#: The outcome of a queued admission handed to its FIFO's running claim, bound to that claim's ``(owner_epoch, generation)`` until it settles ``steered``, ``interrupted`` or back to ``queued``.
STEERING = "steering"

#: The scheduler's principal and the prefix of its request ids (``cron:<job>:<execution>``).
CRON_PRINCIPAL_ID = "cron-owner"
CRON_REQUEST_PREFIX = "cron:"

#: Local surfaces whose unrouted rows are owner history the native resume adopts.
LEGACY_LOCAL_SOURCES = frozenset({"cli", "tui", "gui", "desktop", "oneshot", "tool", "acp"})

#: Legacy labels that are not creation sources of their own.
LEGACY_CREATION_SOURCES = {"desktop": "gui"}

#: Labels a routeless row can carry that never name a chat app: automation and recovery rows, a retired platform, and a third-party WebUI that runs its own agent on this store (its rows stay read-only).
NOT_CLIENT_LABELS = frozenset({"cron", "subagent", "kanban", "bot_room", "a2a", "webhook", "api_server", "import", "recovered",
                               "curator", "batch", "homeassistant", "webui", "local", "unknown"})


@dataclass(frozen=True, slots=True)
class OwnerRule:
    """The host data the owner rule reads (``session_rules.legacy_local.same_owner``): the host owner's own OS subject (``uid:<n>`` / ``sid:<sid>``), the dashboard sign-in providers whose stamps name that owner, and the labels of every messaging platform Hermes ships (a routeless row under one is no client app's chat). The caller builds it; operations that compare a stored owner take it as data."""

    host_subject: str
    login_providers: frozenset[str]
    messaging_labels: frozenset[str]

#: Exact-retry horizon: a retry within it gets the byte-exact settled reply; sweep tombstones age out after it.
RETRY_HORIZON_S = 7 * 86400


_NATIVE_RESTORE_PROVENANCE = ("attended_activity", "absorbed_synthetic")


def admission_fingerprint(*, canonical_target: str, payload: Any) -> str:
    """Canonical payload identity after authorization and immutable media capture."""
    native_input = payload.get("input") if isinstance(payload, dict) else None
    if isinstance(native_input, dict):
        envelope = native_input.get("native_text_v1")
        if isinstance(envelope, dict) and any(key in envelope for key in _NATIVE_RESTORE_PROVENANCE):
            # The native admission envelope keeps local activity and merge provenance for restore,
            # not delivery identity, so live and retired exact retries hash without it. Other
            # metadata, and same-named fields outside this path, stay part of the identity.
            payload = {**payload, "input": {**native_input, "native_text_v1": {
                key: value for key, value in envelope.items() if key not in _NATIVE_RESTORE_PROVENANCE}}}
    encoded = json.dumps(
        {"target": canonical_target, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8", errors="surrogatepass")
    return hashlib.sha256(encoded).hexdigest()


REPLY_SURFACES = frozenset({"desktop", "cli", "tui"})


def retry_input(payload: Any) -> Any:
    """An upgrade between send and retry can change both the owner's client stamp and the
    negotiated reply format. Keep the first admission's values but omit both from its digest.
    HUD and live voice carry distinct user intent and still participate in the comparison."""
    surface = payload.get("surface_v1") if isinstance(payload, dict) else None
    if not isinstance(surface, dict) or not surface:
        return payload
    rest = {key: value for key, value in surface.items() if key != "client"}
    if rest.get("surface") in REPLY_SURFACES:
        del rest["surface"]
    return {key: value for key, value in payload.items() if key != "surface_v1"} | ({"surface_v1": rest} if rest else {})


# Adding a receipt verb requires declaring its ownership here as well as its handler.
_ASSIGNED_ONLY = frozenset({
    'receipt.annotations', 'tool.dispatch',
    'session.title', 'session.title_source', 'session.next_title', 'session.title_collision',
    'session.activity', 'session.activity_clear', 'session.billing_route', 'session.api_content',
    'session.message_api_content', 'session.user_content', 'session.end', 'session.lifecycle',
    'session.context', 'session.prompt', 'session.sidecars', 'session.tools', 'session.tail_role',
    'session.row_role', 'transcript.append', 'transcript.append_one', 'execution.finish',
    'usage.main', 'usage.auxiliary', 'turn.acquire', 'turn.renew', 'turn.release', 'turn.expires',
    'compression.append', 'compression.reopen', 'compression.watermark', 'compression.archive',
    'compression.prune.rewrite', 'compression.stage',
    'compression.lock.acquire', 'compression.lock.renew', 'compression.lock.release', 'compression.lock.holder',
    'compression.cooldown.record', 'compression.cooldown.restore', 'compression.cooldown.clear',
    'compression.fallback', 'compression.ineffective', 'compression.recovery', 'child.reserve',
    'delegation.child', 'delegation.read', 'delegation.claim', 'delegation.unscheduled',
    'delegation.ack', 'delegation.drop', 'delegation.defer', 'delegation.release',
})
_TARGET_FIELDS = {
    'session.create': ('parent_session_id', 'session_key'),
    'compression.publish': ('child_session_id',),
    'compression.context': ('target',), 'compression.lineage': ('target',),
    'compression.history': ('target',), 'compression.cleanup': ('target',),
    'turn.cleanup': ('target',), 'compression.boundary': ('session_key',),
    'delegation.dispatch': ('parent_session_id', 'session_key', 'origin_ui_session_id', 'origin_session_id'),
    'delegation.complete': (),
}
_ROUTE_FIELDS = ('parent_session_id', 'session_key', 'origin_ui_session_id', 'origin_session_id')
_PROVENANCE_FIELDS = ('_branched_from', '_delegate_from', '_reset_from', '_compressed_from')


def _invalid_identity():
    from persistence.core.errors import AuthorityRefusal
    raise AuthorityRefusal("invalid_params")


def _identity(value: object) -> str:
    if not isinstance(value, str) or not value:
        _invalid_identity()
    return value


def _optional_owners(record, fields):
    if not isinstance(record, dict):
        _invalid_identity()
    return tuple(_identity(record[field]) for field in fields if record.get(field) not in (None, ''))


def worker_owners(session_id: str, operation: str, payload: dict) -> tuple[str, ...]:
    """Return the assigned session and the owner fields defined for this operation."""
    if (not isinstance(payload, dict) or not isinstance(operation, str)
            or operation not in _ASSIGNED_ONLY and operation not in _TARGET_FIELDS):
        _invalid_identity()
    owners = (_identity(session_id), *_optional_owners(payload, _TARGET_FIELDS.get(operation, ())))
    if operation in {'compression.context', 'compression.lineage', 'compression.history',
                     'compression.cleanup', 'turn.cleanup'}:
        _identity(payload.get('target'))
    if operation == 'compression.publish':
        _identity(payload.get('child_session_id'))
    if operation in {'session.create', 'compression.publish'} and payload.get('model_config') is not None:
        owners += _optional_owners(payload['model_config'], _PROVENANCE_FIELDS)
    if operation == 'compression.stage':
        # A staged chunk carries the owners of the receipt that will consume it.
        named = payload.get('owners')
        if not isinstance(named, list) or len(named) > 16:
            _invalid_identity()
        owners += tuple(_identity(owner) for owner in named)
    if operation == 'delegation.complete':
        # A malformed event is the handler's to refuse, after the receipt fences; only its string routes own it.
        event = payload.get('event')
        if isinstance(event, dict):
            owners += tuple(event[field] for field in _ROUTE_FIELDS if isinstance(event.get(field), str) and event[field])
    return owners


def validate_input(session_id: str, payload: dict) -> None:
    """Check the session identities carried by versioned native envelopes."""
    _identity(session_id)
    if not isinstance(payload, dict):
        _invalid_identity()
    if 'local_automation_v1' in payload:
        _optional_owners(payload['local_automation_v1'], ('owner', 'target', 'route', 'heartbeat'))
    if 'native_text_v1' in payload:
        envelope = payload['native_text_v1']
        _optional_owners(envelope, ('route',))
        if 'automation' in envelope:
            _optional_owners(envelope['automation'], ('owner', 'heartbeat'))
