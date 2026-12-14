"""Explicit worker persistence facade; never opens the canonical SQLite store.

This operation family is deliberately NOT a complete SessionDB substitute.
Detached cron uses the covered lifecycle, transcript, usage and compression
inventory through cron.detached_authority. Other consumers must inventory their
store calls before switching to this facade.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from pathlib import Path
import queue
import sys
import threading
import time

from persistence.workers.vocabulary import sidecar_patch_too_large

logger = logging.getLogger(__name__)

OWNER_RESTART_TIMEOUT = 90.0
# A slow canonical write (WAL checkpoint, writer-lock queue) can outlast one answer wait while
# the owner is healthy. The store resends the SAME journal entry to the same owner with this backoff
# (the last delay repeats); no resend starts past the budget. The owner's (execution, sequence,
# digest) receipt resolves a resend to the original commit.
PERSIST_ANSWER_RETRY_SECONDS = 120.0
PERSIST_ANSWER_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0, 15.0)
# Owner answers that mean its write failed for now (the writer lock's patience ran out), not that
# the entry is wrong: a resend that joined that write and got this answer resends again.
TRANSIENT_PERSIST_ANSWERS = frozenset({'storage_unavailable'})
# How long the turn lease's ownership read waits behind another write before it reports contention.
LEASE_READ_PATIENCE_S = 20.0

_worker_process = False


def is_worker_process():
    """A successful self-registration makes this interpreter compute-only.

    Process-scoped (not ContextVar): import-time recovery and fresh helper threads
    must not regain owner-ledger access. This is cooperative runtime ownership,
    not OS confinement or an authorization credential.
    """
    return _worker_process



# The worker's reply deadline for an owner RPC must outlast the owner's own transcript-
# write patience: the owner answers worker.persist only after committing that write, and a
# worker that gives up first poisons its own store while the save still lands, and the
# admission books 'execution unknown' despite success, burning the card's retry budget
# (#145022 field data: worker waited 20 s against the owner's own 60 s). The margin covers
# dispatch, serialization and the reply hop; the wait stays finite and a genuinely dead
# owner still fails fast through the socket close path. The base value comes through the
# sanctioned persistence door so retuning the store's patience retunes this deadline with
# it; tests/agent/test_worker_rpc_patience.py guards the outlast-and-bounded relation.
_RPC_REPLY_MARGIN_S = 15.0


def _worker_rpc_patience_s() -> float:
    from persistence_assembly import transcript_write_patience_s
    return transcript_write_patience_s() + _RPC_REPLY_MARGIN_S


def apply_row_annotations(messages, annotations):
    """Mirror the owner's in-place row stamps onto the worker's dicts (None = the owner popped it)."""
    for message, annotation in zip(messages, annotations, strict=True):
        for key, value in annotation.items():
            if value is None:
                message.pop(key, None)
            else:
                message[key] = value

class WorkerPersistenceError(RuntimeError):
    pass


class WorkerOwnerLinkLost(WorkerPersistenceError):
    """The worker's link to its owner failed: a socket error or close on the owner link, or an
    owner that could not be reached. An owner's own refusal (invalid_params, permission_denied,
    stale_generation) is never this, so it stays a card-side failure."""


class WorkerAnswerTimeout(TimeoutError):
    """The owner did not acknowledge a worker RPC within its receipt budget (a blocked gateway loop)."""


def _resend_delays():
    yield from PERSIST_ANSWER_RETRY_DELAYS
    while True:
        yield PERSIST_ANSWER_RETRY_DELAYS[-1]


def _wait_for_stop(stop_watch, seconds):
    """Wait ``seconds`` for the worker's Stop; True when it fired. A persist resend's backoff."""
    return stop_watch.stopped.wait(seconds)


class WorkerPersistBusy(WorkerPersistenceError):
    """A bounded caller stopped waiting behind another write. The text reads as lock contention
    (the turn-lease refresher counts a missed tick, never a lost lease); nothing was sent and
    nothing is sticky."""


class GatewayHandshakeTimeout(TimeoutError):
    """A timeout during the pre-send gateway handshake, with its phase typed."""

    def __init__(self, phase, detail=None):
        self.phase = phase
        message = f"gateway handshake timed out ({phase})"
        if detail:
            message += f": {detail}"
        super().__init__(message)


def _refused_sidecar(entry, exc):
    """An owner's validation refusal of a never-sent ``session.sidecars`` patch. Sidecars are best-effort
    per-session state, and the owner refused inside the receipt transaction, which rolled back and consumed no
    sequence, so the outcome is known: the entry is dropped and the caller's write fails, never the worker."""
    from persistence.core.errors import AuthorityRefusal
    return (entry['operation'] == 'session.sidecars' and str(exc) == 'invalid_params'
            and (type(exc) is WorkerPersistenceError or isinstance(exc, AuthorityRefusal)))


def owner_link_lost(exc):
    """True when *exc*, or an exception it was explicitly raised from, is the owner link's loss:
    a typed link failure, an answer or handshake timeout, or an owner that did not return in time.
    An incidental ``__context__`` is not a cause, and an untyped error a card's own tool raised
    (a websocket close, an OSError) never counts."""
    from hermes_state_errors import GatewayOwnerRestartError
    lost = (WorkerOwnerLinkLost, WorkerAnswerTimeout, GatewayHandshakeTimeout, GatewayOwnerRestartError)
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, lost):
            return True
        seen.add(id(exc))
        exc = exc.__cause__
    return False


class WorkerRPCRefused(WorkerPersistenceError):
    """Refused before the request left this process, so nothing reached the owner.

    The owner's receipt state is untouched and the entry is still the journal's next pending one,
    so the store may re-probe such a failure on a later call instead of carrying it. Every other
    failure (answer timeout, journal write) has an outcome the store cannot re-derive and stays
    sticky until retry or adoption.
    """


class WorkerReceiptTimeout(TimeoutError):
    """The owner link's reply queue stayed empty for the receipt wait: the outcome is unknown.
    ``WorkerRPC`` re-types it as ``WorkerAnswerTimeout`` with the call's identity."""


def _caller_summary(limit=8):
    """module:function:line of the frames above this store (its own frames skipped), never
    locals or argument values: best-effort callers swallow the guard's raise (#139029)."""
    frame, frames = sys._getframe(2), []
    while frame is not None and len(frames) < limit:
        module = frame.f_globals.get('__name__', '?')
        if not module.startswith('agent.runtime_session_'):
            frames.append(f'{module}:{frame.f_code.co_name}:{frame.f_lineno}')
        frame = frame.f_back
    return ' <- '.join(frames)


def call_off_event_loop(fn, *args, **kwargs):
    """Call ``fn`` here, or on a worker thread when this thread is running an event loop.

    For synchronous best-effort writers that can run inside a callback Relay drives on its private
    loop (provider/tool callbacks): there ``WorkerRPC`` refuses the call (``synchronous_rpc_on_event_loop``;
    #139029). The callback already blocks that loop, so waiting for the
    thread costs it nothing; the context is copied so session-scoped state survives the hop, and errors
    re-raise here. Async code awaits ``asyncio.to_thread`` instead.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return fn(*args, **kwargs)
    context = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='worker-persist-off-loop') as pool:
        return pool.submit(context.run, fn, *args, **kwargs).result()


class _OwnerLink:
    """One owner WebSocket and the only thread that reads it. Events the owner broadcasts to every
    transport are discarded as they arrive, idle or not: left queued, websockets' bounded receive
    buffer pauses socket reads, which also stalls pongs and the close handshake. The reply to the
    one outstanding request id goes to its caller; a closed connection goes to it as the exception."""
    def __init__(self, ws):
        self.ws = ws
        self.awaiting = None
        self.replies = queue.SimpleQueue()
        self.reader = threading.Thread(target=self._read, name='worker-rpc-reader', daemon=True)
        self.reader.start()

    def _read(self):
        try:
            while True:
                try:
                    frame = json.loads(self.ws.recv())
                except ValueError:
                    continue
                if isinstance(frame, dict) and self.awaiting is not None and frame.get('id') == self.awaiting:
                    self.replies.put(frame)
        except Exception as exc:  # health: allow BLE001 -- handed to the caller, which raises it (ConnectionClosed included)
            self.replies.put(exc)

    def send(self, request_id, message):
        self.awaiting = request_id
        self.ws.send(message)

    def receive(self, timeout):
        try:
            reply = self.replies.get(timeout=timeout)
        except queue.Empty:
            raise WorkerReceiptTimeout('worker_receipt_timeout') from None
        if isinstance(reply, BaseException):
            raise reply
        return reply


def _connection_budget(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('owner_unavailable')
    return min(5.0, remaining)


def _owner_transition_error(exc):
    """Only pre-send owner loss, not permission/protocol errors or an ambiguous receipt."""
    from websockets.exceptions import ConnectionClosed
    return isinstance(exc, (ConnectionClosed, ConnectionRefusedError, ConnectionResetError,
                            BrokenPipeError, FileNotFoundError, TimeoutError)) or str(exc) in {
        'incomplete_control_response', 'owner_unavailable',
        'Gateway bootstrap timed out', 'Gateway bootstrap identity changed; retry launch',
    }


def _handshake_call(phase, call):
    """Name a pre-send gateway handshake timeout before owner retry classification."""
    try:
        return call()
    except TimeoutError as exc:
        if isinstance(exc, GatewayHandshakeTimeout):
            raise
        raise GatewayHandshakeTimeout(phase, str(exc)) from exc


class WorkerRPC:
    """Bounded authenticated calls to an existing owner; never starts a daemon.

    No owner-loop synchronous self-RPC or SQLite fallback is permitted.
    One connection serves every call (serialized by ``lock``, correlated by id); it is
    discovered, identified and ticketed on connect exactly as each call once was.
    """
    def __init__(self, home):
        self.home = Path(home).resolve()
        self.lock = threading.Lock()
        self.endpoint = None
        self.link = None
        self.worker_scope = None
        self.request_id = 0
        # The worker's Stop (execute() sets it): a redial through a restarting owner ends on it
        # instead of outlasting the owner's Stop window.
        self.stopped = None

    def _connection(self, deadline=None):
        if self.link is not None:
            if self.link.reader.is_alive():
                return self.link
            # The owner closed it while idle, before any send: redial with a fresh ticket.
            self._drop()
        from hermes_cli.gateway_client import GatewayClientError
        from hermes_cli.gateway_runtime_discovery import DiscoveryError
        from hermes_state_errors import GatewayOwnerRestartError
        from websockets.exceptions import ConnectionClosed

        deadline = deadline if deadline is not None else time.monotonic() + OWNER_RESTART_TIMEOUT
        while True:
            try:
                return self._dial(deadline)
            except (DiscoveryError, GatewayClientError, WorkerPersistenceError, OSError, ConnectionClosed) as exc:
                if not _owner_transition_error(exc):
                    raise
                self._drop()
                self.endpoint = None
                if self.stopped is not None and self.stopped.is_set():
                    raise GatewayOwnerRestartError('owner_restart: Stop while redialing the gateway') from exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GatewayOwnerRestartError('owner_restart: gateway did not return before the retry deadline') from exc
                if self.stopped is not None:
                    self.stopped.wait(min(0.1, remaining))
                else:
                    time.sleep(min(0.1, remaining))

    def _dial(self, deadline):
        from hermes_cli.gateway_client import _session_ticket, gateway_ws_target
        from hermes_cli.gateway_runtime_discovery import query_identify
        from websockets.sync.client import connect
        # A served secondary has no socket; its multiplexer's descriptor names it.
        from hermes_cli.gateway_runtime import discover_gateway_endpoint
        discovery = _handshake_call(
            "discover",
            lambda: discover_gateway_endpoint(self.home, timeout=_connection_budget(deadline)),
        )
        if discovery.reason_code == 'client_owned':
            from hermes_cli.gateway_worker_discovery import discover_worker_gateway_endpoint
            discovery = _handshake_call(
                "discover",
                lambda: discover_worker_gateway_endpoint(
                    self.home, self.worker_scope, timeout=_connection_budget(deadline)
                ),
            )
        if discovery.state == 'ready' and discovery.endpoint is not None:
            self.endpoint = discovery.endpoint
        elif discovery.state != 'draining' or self.endpoint is None:
            reason = getattr(discovery, 'reason_code', None)
            # Lock/descriptor uncertainty can span owner replacement. Explicit
            # protocol, authorization and malformed-peer verdicts cannot heal here.
            transient = discovery.state == 'inaccessible' and reason in (
                None, 'control_timeout', 'incomplete_control_response',
                'invalid_runtime_state', 'foreign_stale_lock')
            if discovery.state in ('inaccessible', 'incompatible') and not transient:
                raise WorkerPersistenceError(reason or 'owner_inaccessible')
            raise WorkerOwnerLinkLost('owner_unavailable')
        from hermes_cli.gateway_runtime import control_home_for
        endpoint = self.endpoint
        descriptor = _handshake_call(
            "identify",
            lambda: query_identify(
                control_home_for(self.home, endpoint), timeout=_connection_budget(deadline)
            ),
        )
        if descriptor.get('pid') == os.getpid():
            raise WorkerPersistenceError('synchronous_self_rpc')
        ticket = _handshake_call(
            "ticket",
            lambda: _session_ticket(
                self.home, endpoint, purpose='worker-adoption', timeout=_connection_budget(deadline)
            ),
        )
        url, protocols = gateway_ws_target(endpoint, ticket)
        # The owner is loopback, like connect_gateway's peer: an inherited HTTPS_PROXY must not carry it.
        # No library keepalive: its pong deadline would run independently of (and could fail) a call
        # inside its receipt budget; that budget and the observed close are the liveness checks.
        self.link = _OwnerLink(
            _handshake_call(
                "connect",
                lambda: connect(
                    url,
                    subprotocols=protocols,
                    open_timeout=_connection_budget(deadline),
                    close_timeout=1,
                    max_size=8 * 1024 * 1024,
                    proxy=None,
                    ping_interval=None,
                ),
            )
        )
        return self.link

    def _drop(self):
        link, self.link = self.link, None
        if link is not None:
            with contextlib.suppress(OSError):  # a broken socket is already gone
                link.ws.close()

    def close(self):
        with self.lock:
            self._drop()

    def __call__(self, method, **params):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            logger.warning('synchronous_rpc_on_event_loop: %s on thread %s; caller: %s',
                           method, threading.current_thread().name, _caller_summary())
            raise WorkerRPCRefused('synchronous_rpc_on_event_loop')
        from websockets.exceptions import ConnectionClosed
        with self.lock:
            # Initial adopt and subsequent requests carry the owner's private
            # assignment. Retain its closed adoption scope for rediscovery, not
            # the creator PID or a caller-selected "worker" flag.
            from gateway.session_worker import _SCOPE
            if _SCOPE <= params.keys():
                self.worker_scope = {key: params[key] for key in _SCOPE}
            deadline = time.monotonic() + OWNER_RESTART_TIMEOUT
            self.request_id += 1
            request_id = self.request_id
            message = json.dumps({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params})
            try:
                link = self._connection(deadline)
                try:
                    link.send(request_id, message)
                except ConnectionClosed as exc:
                    # websockets' send_context chains the original exception when a
                    # write fails (sendall may already have written bytes). Only an
                    # uncaused close on entry proves the unfragmented frame wasn't sent.
                    if exc.__cause__ is not None:
                        raise
                    self._drop()
                    link = self._connection(deadline)
                    link.send(request_id, message)
                try:
                    answer_timeout = _worker_rpc_patience_s()
                    response = link.receive(answer_timeout)
                except TimeoutError as exc:
                    identity = ' '.join(f'{key}={params[key]}' for key in
                                        ('execution_id', 'session_id', 'generation') if key in params)
                    raise WorkerAnswerTimeout(f'{method} phase=answer timeout={answer_timeout:g}s {identity}: {exc}') from exc
            except BaseException as exc:
                # Outcome unknown once sent: surface the error; this call never resends, and the
                # next call redials. Only the store resends, the identical journal entry, which the
                # owner joins to its write in flight or resolves by its stored receipt.
                self._drop()
                if isinstance(exc, ConnectionClosed) or (
                        isinstance(exc, OSError) and not isinstance(exc, TimeoutError)):
                    # A close or raw socket error on the owner link is the channel's loss, typed so
                    # the worker reports it as such and a card's own websocket or OSError is never
                    # mistaken for it.
                    raise WorkerOwnerLinkLost(f'owner_link_lost: {type(exc).__name__}') from exc
                raise
            if 'error' in response:
                raise WorkerPersistenceError(response['error'].get('message', 'persistence_failed'))
            if method in ('worker.register', 'worker.adopt') and params.get('pid') == os.getpid():
                global _worker_process
                _worker_process = True
            return response['result']


from agent.runtime_session_compression import RuntimeSessionCompressionMixin


from agent.runtime_session_lifecycle import RuntimeSessionLifecycleMixin


class RuntimeSessionStore(RuntimeSessionCompressionMixin, RuntimeSessionLifecycleMixin):
    """Synchronous durable results with a private byte-bounded retry journal.

    A failed write remains pending, and failure is sticky until explicit retry or
    adoption. Local queue acceptance is never returned as canonical commit.
    Pending journals live outside age-pruned cache trees.

    One class is not sticky: a refusal raised before the request left the process
    (``WorkerRPCRefused``) never reached the owner, so the next call from a thread that can
    run the RPC re-probes the pending entry instead of the refusal killing the worker for the
    rest of the turn (#139029).
    """
    # The process's async-delegation ledger belongs to the adopted execution, never a reserved child.
    binds_delegation_ledger = True

    def __init__(self, rpc, scope, outbox_dir, adopted=None, *, max_bytes=4 * 1024 * 1024):
        self.rpc = rpc
        self.scope = dict(scope)
        self.max_bytes = max_bytes
        self.lock = threading.RLock()
        self.failure = None
        self.failure_link_lost = False
        self._failure_retryable = False
        # The worker's WorkerControls (its ``stopped`` and ``finish`` events), set by execute().
        # A persist that got no answer is resent only while this Stop reader is watching.
        self.stop_watch = None
        self.path = Path(outbox_dir) / 'pending.json'
        from agent.runtime_session_privacy import open_public_outbox
        self._outbox_owner = open_public_outbox(self)
        try:
            if self.path.exists():
                from agent.runtime_session_journal import read_journal
                self.journal = read_journal(self.path, max_bytes)
                reconciled = self.journal['scope'] != self.scope
                if reconciled:
                    self._reconcile_adopted(adopted)
            else:
                reconciled = False
                self.journal = {'scope': self.scope, 'next_sequence': 1, 'pending': []}
                self._save(self.journal)
            if self.journal['pending']:
                self.retry_pending()
            if reconciled and self.scope != dict(scope):
                # Replay must land the journal exactly on the adopted assignment (a pending
                # publication moves it to the child); anything else is not this successor's outbox.
                raise WorkerPersistenceError('outbox_scope_mismatch')
            if is_worker_process() and self.binds_delegation_ledger:
                from agent.subagents.worker_ledger import bind_worker_delegation_store
                bind_worker_delegation_store(self)
        except Exception:
            self._outbox_owner.close()
            raise

    def _reconcile_adopted(self, adopted):
        """Carry a retained outbox across verified owner replacement.

        ``adopted`` is the separately authenticated ``worker.adopt`` result for the requested
        scope; never self-adopt. Only the owner epoch (forward) and the physical target may
        differ from the journal (a same-epoch restart can still find the target rotated).
        Pending entries replay under the journal's own target with the adopted epoch, so an
        exact lost-ACK retry resolves its original receipt instead of creating a second one;
        the constructor then requires the replayed scope to equal the adopted one.
        """
        old, new = self.journal['scope'], self.scope
        fixed = set(new) - {'epoch', 'session_id'}
        if (not isinstance(adopted, dict) or set(old) != set(new)
                or any(old[key] != new[key] for key in fixed)
                or adopted.get('execution_id') != new.get('execution_id')
                or adopted.get('generation') != new.get('generation')
                or adopted.get('session_id') != new.get('session_id')
                or adopted.get('owner_epoch') != new.get('epoch') or adopted.get('status') != 'running'
                or type(old.get('epoch')) is not int or type(new.get('epoch')) is not int
                or old['epoch'] > new['epoch']
                # Only a pending publication can still move the target; replay must prove it.
                or (old['session_id'] != new['session_id'] and not any(
                    entry['operation'] == 'compression.publish' for entry in self.journal['pending']))):
            raise WorkerPersistenceError('outbox_scope_mismatch')
        candidate = dict(self.journal, scope=dict(old, epoch=new['epoch']))
        self._save(candidate)
        self.scope = candidate['scope']
        self.journal = candidate

    def _save(self, journal, *, skip_privacy=False):
        from agent.runtime_session_journal import save_journal
        save_journal(self, journal, skip_privacy=skip_privacy)

    def _session(self, session_id):
        if session_id != self.scope['session_id']:
            raise WorkerPersistenceError('permission_denied')

    def _record_failure(self, exc):
        """Remember why writes stopped, whether the owner link was lost, and whether a later call
        may re-probe (only a refusal raised before the request left this process)."""
        self.failure = str(exc)
        self.failure_link_lost = owner_link_lost(exc)
        self._failure_retryable = isinstance(exc, WorkerRPCRefused)

    def _raise_if_failed(self):
        """Stop every later write on a failure, except one the store can re-derive.

        An answer timeout that outlasted ``_resend_unanswered``, or a failed journal write, has an
        unknown outcome, so the pending entry must not be overtaken: that failure stays sticky until
        ``retry_pending``, ``adopt`` or a successor replays the journal. A guard refusal is the calling
        thread's loop rather than the store's fault, and the pending entry is still exactly the next
        thing that must land, so a later call re-probes it here instead of poisoning the worker
        (#139029).
        """
        if not self.failure:
            return
        if not self._failure_retryable:
            raise (WorkerOwnerLinkLost if self.failure_link_lost else WorkerPersistenceError)(self.failure)
        self.retry_pending()

    def _apply(self, operation, payload, *, best_effort=False, patience_s=None):
        # The journal is strictly ordered, so a write behind an unanswered one can only wait. A
        # bounded caller (the turn-lease refresher) gets contention after its patience instead.
        if not self.lock.acquire(timeout=-1 if patience_s is None else max(0.0, patience_s)):
            raise WorkerPersistBusy(f'worker_persist_busy: {operation} waited {patience_s:g}s behind another write')
        try:
            self._raise_if_failed()
            from agent.runtime_session_privacy import journal_admission, queue_entry
            with journal_admission(self.scope, operation=operation, payload=payload):
                queue_entry(self, operation, payload, best_effort=best_effort)
            return self.retry_pending(_first_send=True)[0]
        finally:
            self.lock.release()

    def _persist_entry(self, entry, *, readopt=True):
        try:
            return self.rpc('worker.persist', **self.scope, **entry)
        except WorkerPersistenceError as exc:
            if str(exc) != 'stale_epoch' or not readopt:
                raise
        # The owner refused before mutation. Adopt the existing assignment, then
        # retry the SAME journal entry, never a new sequence or an ambiguous send.
        adopted = self.rpc('worker.adopt', **{k: v for k, v in self.scope.items() if k != 'epoch'})
        self.adopt(adopted['owner_epoch'])
        return self.rpc('worker.persist', **self.scope, **entry)

    def retry_pending(self, *, _first_send=False):
        with self.lock:
            results, refused = [], False
            try:
                while self.journal['pending']:
                    entry = self.journal['pending'][0]
                    from agent.runtime_session_privacy import (authoritative_privacy_denial,
                        discard_refused_entry, journal_admission)
                    with journal_admission(self.scope, self.journal):
                        pass
                    started = time.monotonic()
                    try:
                        result = self._persist_entry(entry)
                    except WorkerAnswerTimeout as exc:
                        result = self._resend_unanswered(entry, exc, started + PERSIST_ANSWER_RETRY_SECONDS)
                    except Exception as exc:
                        # Reopened/retried entries may already have committed under
                        # a lost ACK. A later privacy refusal cannot disprove that.
                        if _first_send and _refused_sidecar(entry, exc):
                            discard_refused_entry(self, entry)
                            refused = True
                        elif _first_send and authoritative_privacy_denial(exc):
                            discard_refused_entry(self, entry)
                        raise
                    candidate = dict(self.journal, pending=self.journal['pending'][1:])
                    candidate = self._compression_receipt_journal(candidate, result)
                    self._save(candidate)
                    self.scope = candidate['scope']
                    self.journal = candidate
                    results.append(result)
            except Exception as exc:
                from agent.runtime_session_privacy import authoritative_privacy_denial
                if not (authoritative_privacy_denial(exc) or refused):
                    self._record_failure(exc)
                raise
            self.failure = None
            self._failure_retryable = False
            return results

    def _resend_unanswered(self, entry, timeout, deadline):
        """Resend ``entry``, which got no answer, to the same owner until it answers.

        The owner may have committed it, so the resend is the identical entry and the owner's stored
        receipt resolves it. Resends run only while the worker's Stop reader is watching (from
        execute() until the owner's finish), so the owner's Stop is answered when the attempt in
        flight returns. The backoff waits on that Stop. No resend starts after a Stop, after the
        reader ends, or past ``deadline`` (the budget from the first send). Each of those ends with
        the last answer timeout, which reports the owner link's loss as one unanswered persist does.
        A resend refused as stale_epoch means the owner was replaced; that also ends with the last
        timeout, never a re-adoption. Any other answer, including a refusal, ends the retry at once.
        """
        for attempt, delay in enumerate(_resend_delays(), start=2):
            if not self._may_resend(deadline, delay):
                logger.warning('worker_persist_answer_retry_ended execution_id=%s sequence=%s operation=%s '
                               'attempts=%s: %s', self.scope.get('execution_id'), entry['sequence'],
                               entry['operation'], attempt - 1, timeout)
                raise timeout
            logger.warning('worker_persist_answer_retry execution_id=%s sequence=%s operation=%s attempt=%s: %s',
                           self.scope.get('execution_id'), entry['sequence'], entry['operation'], attempt, timeout)
            try:
                result = self._persist_entry(entry, readopt=False)
            except WorkerAnswerTimeout as exc:
                timeout = exc
                continue
            except WorkerPersistenceError as exc:
                if str(exc) == 'stale_epoch':
                    raise timeout  # the replaced owner settles this execution; never re-adopt here
                if str(exc) in TRANSIENT_PERSIST_ANSWERS:
                    # The write this resend joined failed for now and has ended; the next resend
                    # starts a fresh one. If none can, the entry still never got its answer.
                    logger.warning('worker_persist_answer_retry_transient execution_id=%s sequence=%s '
                                   'operation=%s attempt=%s: %s', self.scope.get('execution_id'),
                                   entry['sequence'], entry['operation'], attempt, exc)
                    continue
                raise
            logger.info('worker_persist_answer_recovered execution_id=%s sequence=%s operation=%s attempts=%s',
                        self.scope.get('execution_id'), entry['sequence'], entry['operation'], attempt)
            return result

    def _may_resend(self, deadline, delay):
        """Back off ``delay`` (within ``deadline``), then say whether a resend may start: the Stop
        reader is still watching, no Stop fired, and the budget is not spent."""
        watch = self.stop_watch
        if watch is None:
            return False
        remaining = deadline - time.monotonic()
        if watch.stopped.is_set() or watch.finish.is_set() or remaining <= 0:
            return False
        if _wait_for_stop(watch, min(delay, remaining)):
            return False
        # The wait may have spent the budget or outlived the reader: recheck before sending.
        return not watch.finish.is_set() and deadline - time.monotonic() > 0

    def adopt(self, epoch):
        """Install only a separately verified worker.adopt result; never self-adopt."""
        with self.lock:
            candidate = dict(self.journal, scope=dict(self.scope, epoch=epoch))
            self._save(candidate)
            self.scope = candidate['scope']
            self.journal = candidate
            self.failure = None
            self._failure_retryable = False

    def append_message(self, session_id, role, content=None, *, archived=False,
                       compression_lock_holder=None, turn_lease_holder=None,
                       turn_lease_ttl_seconds=300.0, **metadata):
        self._session(session_id)
        from agent.runtime_session_privacy import private_convenience
        if private_convenience(self.scope):
            return 0
        payload = dict(metadata, role=role, content=content, archived=archived,
            compression_lock_holder=compression_lock_holder, turn_lease_holder=turn_lease_holder,
            turn_lease_ttl_seconds=turn_lease_ttl_seconds)
        return self._apply('transcript.append_one', payload)['row_id']

    def append_messages_batch(self, session_id, messages, compression_lock_holder=None,
                              turn_lease_holder=None, chunk_rows=None, turn_lease_ttl_seconds=300.0):
        self._session(session_id)
        from agent.runtime_session_privacy import private_convenience
        if private_convenience(self.scope):
            return 0
        if chunk_rows is not None:
            raise WorkerPersistenceError('unsupported_operation')
        if compression_lock_holder is not None or turn_lease_ttl_seconds != 300.0:
            return self._append_compression_messages(session_id, messages, compression_lock_holder,
                turn_lease_holder, turn_lease_ttl_seconds)
        result = self._apply('transcript.append', {'messages': messages, 'turn_lease_holder': turn_lease_holder})
        apply_row_annotations(messages, result['annotations'])
        return result['count']

    def try_acquire_session_turn_lease(self, session_id, holder, *, ttl_seconds=300.0, patience_s=None, on_held=None):
        # The RPC returns a boolean only. Do not make another RPC just for the wait log.
        self._session(session_id)
        return self._apply('turn.acquire', {'holder': holder, 'ttl_seconds': ttl_seconds})['value']

    def acquire_session_turn_lease(self, session_id, holder, *, ttl_seconds=300.0,
            wait_seconds=1800.0, poll_interval_seconds=1.0, on_wait=None,
            wait_notice_interval_seconds=15.0, should_abort=None, acquire_patience_s=0.5,
            on_contended=None, on_held=None):
        # Reuse only the shared polling orchestrator over this store's RPC try. Same signature
        # as the owner's (``on_contended``: a busy-database notice; the RPC try never raises it).
        from types import SimpleNamespace
        from persistence.authority.coordination import acquire_turn_lease_waiting
        attempts = SimpleNamespace(try_acquire_turn_lease=lambda *, session_id, holder, ttl_seconds, patience_s:
                                   self.try_acquire_session_turn_lease(session_id, holder, ttl_seconds=ttl_seconds,
                                                                       patience_s=patience_s))
        return acquire_turn_lease_waiting(attempts, session_id=session_id, holder=holder,
            ttl_seconds=ttl_seconds, wait_seconds=wait_seconds,
            poll_interval_seconds=poll_interval_seconds, on_wait=on_wait,
            wait_notice_interval_seconds=wait_notice_interval_seconds,
            should_abort=should_abort, acquire_patience_s=acquire_patience_s,
            on_contended=on_contended)

    def refresh_session_turn_lease(self, session_id, holder, *, ttl_seconds=300.0, patience_s=None):
        # The refresher's patience bounds its wait behind another write, as on SessionDB: a busy
        # result is a missed tick, so a resend can never hold the renewal past the lease's TTL.
        self._session(session_id)
        return self._apply('turn.renew', {'holder': holder, 'ttl_seconds': ttl_seconds},
                           patience_s=patience_s)['value']

    def session_turn_lease_expires_at(self, session_id, holder):
        if not session_id or not holder:
            return None
        self._session(session_id)
        # Its callers read a busy answer as "not taken" or the admission floor, so the ownership read
        # never waits out another write's resends.
        return self._apply('turn.expires', {'holder': holder}, patience_s=LEASE_READ_PATIENCE_S)['value']

    def release_session_turn_lease(self, session_id, holder):
        # DurableTurnLease retains its admission target across physical rotation.
        self._apply('turn.cleanup', {'target': session_id, 'holder': holder})

    def queue_token_counts(self, session_id, **usage):
        self._session(session_id)
        from agent.runtime_session_privacy import private_convenience
        if private_convenience(self.scope):
            return
        self._apply('usage.main', usage)

    def record_auxiliary_usage(self, session_id, task, **usage):
        self._session(session_id)
        from agent.runtime_session_privacy import private_convenience
        if private_convenience(self.scope):
            return
        self._apply('usage.auxiliary', dict(usage, task=task))

    def flush_token_counts(self, timeout=5.0):
        with self.lock:
            self._raise_if_failed()
            if self.journal['pending']:
                raise WorkerPersistenceError('pending_receipt')
            return True

    def get_session_title(self, session_id):
        return self.get_session(session_id).get('title')

    # Transcript-tail reads the agent core makes on its session_db (failed-turn boundary, in-place
    # compaction coverage); a missing one raised AttributeError inside a best-effort guard.
    def latest_conversation_role(self, session_id):
        self._session(session_id)
        return self._apply('session.tail_role', {})['value']

    def get_message_role(self, session_id, row_id):
        self._session(session_id)
        return self._apply('session.row_role', {'row_id': int(row_id)})['value']

    def get_compression_failure_cooldown_row(self, session_id):
        row = self.get_session(session_id)
        return {'session_exists': True, 'cooldown_until': row.get('compression_failure_cooldown_until'),
                'error': row.get('compression_failure_error')}

    def get_compression_failure_cooldown(self, session_id):
        now = time.time()
        row = self.get_compression_failure_cooldown_row(session_id)
        deadline = row['cooldown_until']
        if deadline is None or float(deadline) <= now:
            return None
        return {'cooldown_until': float(deadline), 'remaining_seconds': float(deadline) - now,
                'error': row['error']}

    def _session_number(self, session_id, column, cast, zero):
        row = self.get_session(session_id)
        try:
            return max(zero, cast(row.get(column) or zero))
        except (TypeError, ValueError):
            return zero

    def get_compression_fallback_streak(self, session_id):
        return self._session_number(session_id, 'compression_fallback_streak', int, 0)

    def get_compression_ineffective_count(self, session_id):
        return self._session_number(session_id, 'compression_ineffective_count', int, 0)

    def get_compression_recovery_deadline(self, session_id):
        return self._session_number(session_id, 'compression_recovery_deadline', float, 0.0)

    def get_session_model_config_value(self, session_id, key, default=None):
        from persistence.conversation.sessions import parse_model_config
        return parse_model_config(self.get_session(session_id).get('model_config')).get(key, default)

    def update_conversation_model_config_value(self, session_id, key, update):
        # A worker owns exactly its session row, so the read-modify-write is that row's; the owner applies
        # the patch in its own transaction (``None`` removes the key, as on SessionDB).
        self._session(session_id)
        self.patch_session_model_config(session_id, {key: update(self.get_session_model_config_value(session_id, key))})
        return session_id

    def patch_model_config_at_tip(self, session_id, patch):
        # The row a worker owns IS the live tip of its conversation; a rotation hands it a fresh owner,
        # so there is no ended parent to resolve here.
        self._session(session_id)
        self.patch_session_model_config(session_id, dict(patch))
        return session_id

    def recent_model_config_key_ids(self, key, limit):
        # The scan a worker can answer: its own session (it may read no other row).
        sid = self.scope['session_id']
        return [sid] if limit > 0 and self.get_session_model_config_value(sid, key) is not None else []

    def session_ids_with_model_config_key(self, key):
        # The scan a worker can answer: its own session (it may read no other row).
        sid = self.scope['session_id']
        return [sid] if self.get_session_model_config_value(sid, key) is not None else []

    def update_system_prompt(self, session_id, system_prompt):
        self._session(session_id)
        self._apply('session.prompt', {'system_prompt': system_prompt})

    def patch_session_model_config(self, session_id, patch):
        self._session(session_id)
        # A never-sent sidecar must not exhaust the outbox and block mandatory writes.
        if sidecar_patch_too_large(patch):
            raise WorkerPersistenceError('invalid_params')
        self._apply('session.sidecars', {'patch': patch})

    def update_session_tool_names(self, session_id, pin):
        # The tools[] freeze pin ({"version", "tools"[, "delegation_backend"]}; None clears): without it every
        # fresh worker re-probes check_fns and a config flip between turns silently forks the cached prefix.
        self._session(session_id)
        self._apply('session.tools', {'tool_names': pin})

    def finish(self):
        return self._apply('execution.finish', {})

    def close(self):
        with self.lock:
            try:
                self.flush_token_counts()
            finally:
                self._outbox_owner.close()
