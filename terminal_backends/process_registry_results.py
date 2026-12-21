"""Bounded, profile-local receipts for completed terminal processes.

Receipts are read through process_manage, never replayed as notifications or
adopted as live PIDs. Each producer writes its own file so independent one-shot
parents cannot overwrite each other's results in the running-PID checkpoint.
"""

import json
from functools import wraps
import logging
import math
import re
import threading
import time
from hermes_dir_acl import make_user_dir

from gateway.session_detached import detached_key
from hermes_constants import assert_named_profile_home_live, get_hermes_home
from terminal_backends.teardown_scope import profile_home_scope
from terminal_backends.hosted_scope import hosted_scope
from hermes_cli.config_backend import ConfigBackendUnavailable
from persistence import STORE_FAILURES
from gateway.session_context import get_session_env
from utils import atomic_json_write
from utils.text import strip_ansi
from persistence_assembly import open_persistence_reader, profile_scope
from session_rules.automation import admits_identity, encode_completion_identity, process_completion_identity

logger = logging.getLogger("terminal_backends.process_registry")

RESULT_RETENTION_SECONDS = 7 * 24 * 60 * 60
CUT_RECEIPT_RETENTION_SECONDS = 2 * 24 * 60 * 60
MAX_RETAINED_RESULTS = 64
MAX_RETAINED_CUT_RESULTS = 256
_CUT_COMPLETION_REASONS = frozenset({"cut_pending"})
_CUT_RECEIPT_FIELD = "cut_receipt"
_RESULT_WRITE_LOCK = threading.RLock()


def _acquire_result_lock(deadline: float | None) -> bool:
    """Take the result-write lock, giving up at a bounded stop's deadline.

    Receipts are evidence, not the stop itself: an unrelated writer holding the
    lock must never spend a shutdown budget that the signals and reaping need.
    """
    if deadline is None:
        return _RESULT_WRITE_LOCK.acquire()
    return _RESULT_WRITE_LOCK.acquire(timeout=max(0.0, deadline - time.monotonic()))


_RESULT_FIELDS = (
    "id", "command", "cwd", "task_id", "owner_task_id", "session_key",
    "parent_session_id", "started_at", "exit_code", "completion_reason",
    "termination_source", "notify_on_complete", "ssh_binding", "pid_scope",
)


def output_tail(session, n: int) -> str:
    """Last *n* chars of a session's output with ANSI sequences stripped. The buffer is masked as it
    fills (``ProcessSession._append_locked``), so this cut cannot split a registered secret."""
    return strip_ansi(session.output_buffer[-n:])


def _completion_routes(db, owner: str, route: str):
    """A job can start on the chat and finish detached after /new, or the reverse after /resume."""
    yield route
    conversation = db.sessions.get(owner)
    if conversation and conversation.session_key:
        chat = conversation.session_key
        detached = detached_key(chat, owner)
        if route == chat:
            yield detached
        elif route == detached:
            yield chat


def completion_handoff(session) -> dict:
    """Admission is evidence of a handoff, not of delivery. A missing row never authorizes replay."""
    started = session.started_at
    known_start = type(started) in (int, float) and started > 0 and math.isfinite(started)
    identity = process_completion_identity(session.id, started) if known_start else None
    result = {"parent_session_id": session.parent_session_id, "producer_identity": identity, "admission": "unknown"}
    if not identity or not isinstance(session.session_key, str) or not session.session_key:
        return result
    encoded = encode_completion_identity(identity)
    try:
        with open_persistence_reader(profile_scope().profile_dir, patience_s=0.1, record_init_error=False) as db:
            lineage = db.lineage.lineage(session.parent_session_id)
            if not lineage:
                return result
            owner = db.bindings.lineage_owner(lineage[0])
            for route in _completion_routes(db, owner, session.session_key):
                principal = "automation:" + route
                row = db.admissions.find(session_id=owner, principal_id=principal, request_id=encoded)
                # A batch's row is keyed by its primary alone; a sibling is found only in the row's identities.
                rows = [row] if row else db.admissions.match(session_id=owner, principal_id=principal)
                if any(admits_identity(item.payload, encoded) for item in rows):
                    result["admission"] = "recorded"
                    break
    except (ConfigBackendUnavailable, OSError, ValueError, TypeError, *STORE_FAILURES):
        logger.debug("Could not inspect completion admission for %s", session.id, exc_info=True)
    return result


def _receipt_header(path) -> bytes:
    try:
        with path.open("rb") as stream:
            return stream.read(1024)
    except OSError:
        return b""


def _is_cut_receipt(path) -> bool:
    header = _receipt_header(path)
    if b'"cut_receipt": true' in header or b'"completion_reason": "cut_pending"' in header:
        return True
    if b'"cut_receipt": false' in header:
        return False
    # Receipts written before the leading marker existed: classify from the full record.
    record = _read_existing_record(path)
    if _CUT_RECEIPT_FIELD in record:
        return bool(record[_CUT_RECEIPT_FIELD])
    reason = record.get("completion_reason")
    return reason in _CUT_COMPLETION_REASONS or (
        reason == "killed" and record.get("termination_source") == "gateway_shutdown"
    )


def _header_first(record: dict) -> dict:
    """Put the retention-classifier keys first: ``_is_cut_receipt`` reads only the file header,
    and ``output``/``command`` can be hundreds of KB."""
    head = {key: record[key] for key in (_CUT_RECEIPT_FIELD, "completion_reason") if key in record}
    return {**head, **{key: value for key, value in record.items() if key not in head}}


def _read_existing_record(path) -> dict:
    try:
        record = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {}
    return record if isinstance(record, dict) else {}


def _result_paths(*, deadline: float | None = None):
    """Prune independently; leave unfinished inventory untouched when the stop budget expires."""
    directory = get_hermes_home() / "logs" / "process-results"
    now = time.time()
    retained = {"normal": [], "cut": []}
    for path in directory.glob("proc_*.json"):
        if deadline is not None and time.monotonic() >= deadline:
            return []
        try:
            modified = path.stat().st_mtime
            if deadline is not None and time.monotonic() >= deadline:
                return []
            kind = "cut" if _is_cut_receipt(path) else "normal"
            if deadline is not None and time.monotonic() >= deadline:
                return []
            retention = CUT_RECEIPT_RETENTION_SECONDS if kind == "cut" else RESULT_RETENTION_SECONDS
            if modified < now - retention:
                path.unlink(missing_ok=True)
            else:
                retained[kind].append((modified, path))
        except FileNotFoundError:
            continue  # Another producer pruned it.
    if deadline is not None and time.monotonic() >= deadline:
        return []
    retained["normal"].sort(key=lambda item: (item[0], item[1].name), reverse=True)
    retained["cut"].sort(key=lambda item: (item[0], item[1].name), reverse=True)
    for _, path in retained["normal"][MAX_RETAINED_RESULTS:]:
        if deadline is not None and time.monotonic() >= deadline:
            return []
        path.unlink(missing_ok=True)
    for _, path in retained["cut"][MAX_RETAINED_CUT_RESULTS:]:
        if deadline is not None and time.monotonic() >= deadline:
            return []
        path.unlink(missing_ok=True)
    return [
        path
        for _, path in sorted(
            (*retained["normal"][:MAX_RETAINED_RESULTS], *retained["cut"][:MAX_RETAINED_CUT_RESULTS]),
            key=lambda item: (item[0], item[1].name),
            reverse=True,
        )
    ]


def _completed_result_snapshot(session) -> dict:
    from terminal_backends.process_registry import MAX_OUTPUT_CHARS
    from tools.process_registry_ssh import binding_record

    with session._lock:
        return {
            **{key: getattr(session, key) for key in _RESULT_FIELDS},
            "ssh_binding": binding_record(session.ssh_binding),
            "output": session.output_buffer[-MAX_OUTPUT_CHARS:],
            _CUT_RECEIPT_FIELD: bool(getattr(session, "_cut_receipt", False)),
        }


def _in_producer_home(*, skipped):
    """A shutdown sweep may finish jobs belonging to several profiles on the same thread."""
    def decorate(write):
        @wraps(write)
        def scoped(session, *args, **kwargs):
            if session.sandbox_key or hosted_scope() is not None:
                return skipped
            with profile_home_scope(session._producer_home) as bound:
                if not bound:
                    logger.warning("Cannot bind producer profile for process receipt %s", session.id)
                    return skipped
                return write(session, *args, **kwargs)
        return scoped
    return decorate


@_in_producer_home(skipped=None)
def save_completed_result(
    session, *, completion_reason: str | None = None, termination_source: str | None = None,
    prune: bool = True, only_if_owner_done: bool = False,
) -> None:
    from agent.redact import redact_sensitive_text, redact_terminal_output

    # An in-flight owner reconciles the kill itself; do not make the kill wait for its IO.
    with session._lock:
        if only_if_owner_done and not session._result_owner_write_done:
            return
    directory = get_hermes_home() / "logs" / "process-results"
    path = directory / f"{session.id}.json"
    try:
        assert_named_profile_home_live(directory)
        make_user_dir(directory, mode=0o700, parents=True, exist_ok=True)
        if not _acquire_result_lock(getattr(session, "_kill_deadline", None)):
            logger.info("Skipped final receipt %s: result lock busy past the stop deadline", session.id)
            return
        try:
            with session._receipt_lock:
                existing = _read_existing_record(path)
                retained_cut = bool(
                    existing.get(_CUT_RECEIPT_FIELD)
                    or existing.get("completion_reason") in _CUT_COMPLETION_REASONS
                )
                # Both the owner and a post-owner kill refresh snapshot under the result lock.
                # Only terminal changes require another write; draining output cannot monopolize IO.
                while True:
                    snapshot = _completed_result_snapshot(session)
                    record = snapshot.copy()
                    if completion_reason is not None:
                        record["completion_reason"] = completion_reason
                    if termination_source is not None:
                        record["termination_source"] = termination_source
                    # Live-output opt-out must not persist raw credentials in durable receipts.
                    record["output"] = redact_terminal_output(record["output"], record["command"], force=True)
                    record["command"] = redact_sensitive_text(record["command"], code_file=True, force=True)
                    record[_CUT_RECEIPT_FIELD] |= retained_cut
                    atomic_json_write(path, _header_first(record), mode=0o600)
                    with session._lock:
                        if all(getattr(session, key) == snapshot[key] for key in (
                            "exit_code", "completion_reason", "termination_source",
                        )):
                            # Atomic with the comparison: an earlier kill triggers another owner
                            # write; a later kill sees this flag and serializes its own refresh.
                            session._result_owner_write_done = True
                            break
            if prune:
                _result_paths()
        finally:
            _RESULT_WRITE_LOCK.release()
    except OSError:
        # Preserve live delivery on disk failure, but never silently claim durability.
        logger.warning("Could not retain completed process result %s", session.id, exc_info=True)


def refresh_completed_result(session, finalization_claimed: bool, *, prune: bool = True) -> None:
    """A kill that lost finalization refreshes only after the owner's stable write."""
    if not finalization_claimed:
        save_completed_result(session, only_if_owner_done=True, prune=prune)


@_in_producer_home(skipped=False)
def save_cut_pending_result(
    session, source: str, *, include_output: bool = True, prune: bool = True,
    lock_timeout: float | None = None,
) -> bool:
    """Persist a pre-cut snapshot without replacing a final receipt.

    ``lock_timeout`` bounds the wait for the shared result-write lock. A shutdown
    sweep passes its remaining budget so an unrelated writer holding the lock can
    never delay the stop signals; a skipped write returns False and stays retryable.
    """
    from agent.redact import redact_sensitive_text, redact_terminal_output
    from terminal_backends.process_registry import MAX_OUTPUT_CHARS

    directory = get_hermes_home() / "logs" / "process-results"
    path = directory / f"{session.id}.json"
    try:
        from hermes_constants import assert_named_profile_home_live
        assert_named_profile_home_live(directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Snapshot before taking the result lock: the two locks are never nested.
        from tools.process_registry_ssh import binding_record
        with session._lock:
            record = {key: getattr(session, key) for key in _RESULT_FIELDS}
            record["ssh_binding"] = binding_record(session.ssh_binding)
            record["output"] = session.output_buffer[-MAX_OUTPUT_CHARS:] if include_output else ""
        record["completion_reason"] = "cut_pending"
        record["termination_source"] = source
        record[_CUT_RECEIPT_FIELD] = True
        record["output"] = redact_terminal_output(record["output"], record["command"], force=True)
        record["command"] = redact_sensitive_text(record["command"], code_file=True, force=True)
        if not _acquire_result_lock(
            None if lock_timeout is None else time.monotonic() + max(0.0, lock_timeout),
        ):
            logger.info("Skipped cut receipt %s: result lock busy past the shutdown budget", session.id)
            return False
        try:
            existing = _read_existing_record(path)
            if existing and existing.get("completion_reason") not in _CUT_COMPLETION_REASONS:
                return bool(
                    existing.get(_CUT_RECEIPT_FIELD)
                    or existing.get("completion_reason") in _CUT_COMPLETION_REASONS
                )
            atomic_json_write(path, _header_first(record), mode=0o600)
            if prune:
                _result_paths()
            return True
        finally:
            _RESULT_WRITE_LOCK.release()
    except OSError:
        logger.warning("Could not retain cut process result %s", session.id, exc_info=True)
        return False


def prune_completed_results(*, deadline: float | None = None) -> None:
    if not _acquire_result_lock(deadline):
        return
    try:
        _result_paths(deadline=deadline)
    finally:
        _RESULT_WRITE_LOCK.release()



def _owns_result(owner: str, parent: str | None, *, db_path=None) -> bool:
    if not parent:
        return False
    if owner == parent:
        return True
    # Pure lineage read on the hot path of every retained-result load; a writable open here
    # was one more writer handle per call inside the gateway (#100896).
    try:
        with open_persistence_reader(db_path if db_path is not None else profile_scope().profile_dir) as persistence:
            return persistence.lineage.tip(parent) == owner
    except (OSError, *STORE_FAILURES):
        # Ownership checks are advisory when the profile store is unavailable. The direct
        # owner/session-key checks remain authoritative; an unavailable lineage store must
        # not turn an otherwise valid process action into a database error.
        return False


def continued_result(receipt, session, task_id, session_key) -> bool:
    """Whether ``session`` lists as the compression continuation of its receipt.

    ``receipt`` must come from load_completed_results, which already proved the
    current session is the receipt's parent or its compression tip. A process id
    can be reused, so the entry must also be that exited run (same start and
    parent), and the caller's task or session key must be the current session
    where the run's own key named the parent.
    """
    if (receipt is None or not session.exited or receipt.started_at != session.started_at
            or receipt.parent_session_id != session.parent_session_id):
        return False

    owner = get_session_env("HERMES_SESSION_ID", "")
    parent = receipt.parent_session_id
    return bool(owner and (
        (task_id == owner and session.owner_task_id == receipt.owner_task_id == parent)
        or (session_key == owner and session.session_key == receipt.session_key == parent)
    ))


def load_completed_results(prefix: str = "") -> dict:
    """Restore read-only snapshots; no process handles, watchers, or queue events."""
    from terminal_backends.process_registry import ProcessSession


    owner = get_session_env("HERMES_SESSION_ID", "")
    # A hosted agent's processes leave no receipt here and it sees no local one: never read or prune them.
    if not owner or hosted_scope() is not None:
        return {}
    results = {}
    try:
        paths = _result_paths()
    except OSError:
        logger.warning("Could not read retained process results", exc_info=True)
        return results
    withheld, failure = [], None
    for path in paths:
        if not path.stem.startswith(prefix):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            if record["id"] != path.stem or not re.fullmatch(r"proc_[\w]+", record["id"]):
                continue
            if record.get("completion_reason") in _CUT_COMPLETION_REASONS:
                continue
            parent = record.get("parent_session_id")
            # Stop proving after one failure: this profile's config or store is not answering, so later proofs
            # would wait and likely fail; the withheld receipts are proved again on the next read.
            if failure is not None and parent and parent != owner:
                withheld.append(path.stem)
                continue
            try:
                owned = _owns_result(owner, parent)
            except (ConfigBackendUnavailable, OSError, ValueError, *STORE_FAILURES) as exc:
                # A failed proof (an unsupported persistence.provider raises ValueError) withholds, not skips.
                failure = exc
                withheld.append(path.stem)
                continue
            if not owned:
                continue
            from tools.process_registry_ssh import restore_binding
            fields = {key: record[key] for key in _RESULT_FIELDS if key in record}
            fields["ssh_binding"] = restore_binding(record.get("ssh_binding"))
            session = ProcessSession(
                **fields, _retained_result=True,
                # Receipts written before processes carried a sandbox are a local activity's.
                sandbox_key=record.get("sandbox_key", ""), exited=True, output_buffer=record["output"],
            )
            session._completion_event.set()
            results[session.id] = session
        except (OSError, ValueError, KeyError, TypeError):
            logger.debug("Skipping unreadable process result %s", path.name, exc_info=True)
    if withheld:
        # Withheld, not dropped: without proof of the parent the receipts stay on disk for the next read.
        logger.warning("Could not verify access to %d retained process result(s) (%s): %s. Retry once the config "
                       "backend and session store answer; if state.db is missing or corrupt, run `hermes doctor`.",
                       len(withheld), failure, ", ".join(withheld))
    return results
