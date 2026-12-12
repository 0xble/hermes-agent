"""Admission-owned production exec; observers never own the worker lifetime."""
import asyncio
from collections.abc import Callable
from contextlib import contextmanager, suppress
from collections import deque
from dataclasses import asdict, replace
from functools import partial
import json
import logging
import os
import queue
import threading
from types import SimpleNamespace
from pathlib import Path
import subprocess
import sys
import time

from agent.managed_worker import ACTIVITY_FRAME, MCP_DISCOVERY_TIMEOUT, accept_result, activity_interval, encode_frame, read_frame
from gateway.session_worker_reservation import owner_worker_subject, reserve_admission_worker
from hermes_state_runtime import RuntimeStoreError

# The interpreter only imports psutil before it introduces itself; a child silent this long
# is wedged (loader/stdio stall), not slow.
HELLO_SECONDS = 60
# After Stop the child interrupts its agent and emits its result; the owner terminates a
# child that has not acknowledged within this window instead of waiting on the pipe forever.
STOP_ACK_SECONDS = 30
# How long a lost attempt's board note may hold up settling its admission (the note is
# advisory; a busy board's write finishes in the background).
LOSS_RECORD_WAIT_S = 10
# Own session (POSIX): a worker whose owner died kills its whole group (managed_worker
# _die_with_owner); on Windows it exits itself.
# detached-spawn: ok — covered: the worker kills its own group when its owner dies (_die_with_owner)
WORKER_POPEN = {'start_new_session': True, 'close_fds': True}

logger = logging.getLogger(__name__)


class ManagedExecutionUnknown(RuntimeError):
    """The committed unknown verdict stops the FIFO without forging failed settlement."""


class _ManagedWorkerStopped(RuntimeStoreError):
    """The owner enforced a latched Stop, rather than observing a worker failure."""

    def __init__(self):
        super().__init__('managed_worker_stopped')


class ManagedWorkerHandedOff(asyncio.CancelledError):
    """A stopping owner handed its detachable worker to the next one (``gateway.detached_workers``):
    the turn is neither settled nor lost here, and the drain ends as if cancelled."""


def managed_policy(authority, ref):
    from gateway.session_policy import policy_for_source
    return policy_if_managed(policy_for_source(authority.runner, authority.sessions[ref.session_id].source))


def policy_if_managed(policy):
    """``policy`` when its session executes out of process, else None. Bypass (safe / config-only)
    sessions always do; other local sessions only under the explicit custom-provider opt-in.
    A session the worker cannot serve (any platform but CLI, or a CLI launch without a custom
    provider and endpoint) answers None and runs in the gateway process: the flag opts sessions
    in, it never fails a turn (raising here failed 8 ``oneshot`` turns of a tool's ``chat -q`` on
    2026-12-08, so the flag had to be turned back off).

    The frozen creation snapshot, not current profile config, chooses execution.
    """
    if policy is None:
        return None
    if policy.ignore_user_config or policy.kanban_json is not None:
        return policy
    if policy.config().get('gateway', {}).get('managed_workers') is not True:
        return None
    request = json.loads(policy.request_json)
    if policy.platform != 'cli' or request.get('provider') != 'custom' or not request.get('base_url'):
        return None
    return policy


def _bootstrap(authority, ref, row, policy, scope, text=None):
    from gateway.session_ingress import row_turn_author
    from gateway.session_policy import route_launch_key
    from gateway.session_policy_credentials import recover_config_secrets
    terminal = json.loads(policy.terminal_json)
    if policy.config_secret_ref:
        for path, value in recover_config_secrets(authority, policy).items():
            if path[0] is None:
                terminal[path[1]] = value
    live = authority.sessions[ref.session_id]
    # This turn's facts ride the per-turn hydrated request (the bootstrap field set is closed):
    # the admission's one-shot flags, the route's YOLO as of now (never the frozen launch flag) and
    # the committed surface (HUD / live voice / voice turn) when admission recorded one.
    request = dict(json.loads(policy.request_json), turn_v1={
        'finite': row['payload'].get('finite', False), 'unattended': row['payload'].get('unattended') is True,
        'yolo': _session_yolo(authority, live.route, policy),
        **({'surface_v1': row['payload']['surface_v1']} if row['payload'].get('surface_v1') else {}),
        **({'display_v1': row['payload']['display_v1']} if row['payload'].get('display_v1') else {})})
    from gateway.session_worker_construct import construct_inputs
    request['construct_v1'] = construct_inputs(authority, policy, live.source.chat_id, live.source)
    # This owner consumes the worker's ACTIVITY_FRAME, often enough for its wedge timeout.
    from gateway.run import _float_env
    request['activity_frames_v1'] = {'interval': activity_interval(_float_env("HERMES_AGENT_TIMEOUT", 1800))}
    # Only the dispatcher's trusted marker makes a turn the card's own work; an operator's prompt
    # on the same live card session is a person waiting on the reply.
    if 'kanban_card_v1' in row['payload']:
        request['kanban_card_v1'] = True
    config, model = _worker_config_and_model(authority, policy)
    hydrated = replace(policy, model=model, config_json=json.dumps(config), request_json=json.dumps(request),
                       terminal_json=json.dumps(terminal), credential_ref=None, config_secret_ref=None)
    return {'version': 1, 'home': authority.profile_id, 'scope': scope,
            'policy': asdict(hydrated), 'api_key': route_launch_key(authority, policy, config),
            'text': row['payload']['text'] if text is None else text, 'route': live.route,
            **({'attachments_v1': row['payload']['attachments_v1']} if 'attachments_v1' in row['payload'] else {}),
            'user_id': live.source.user_id, 'chat_id': live.source.chat_id,
            'turn_author': row_turn_author(policy, row),
            'safe_mode': policy.safe_mode, 'ignore_user_config': policy.ignore_user_config}


def _worker_config(authority, policy):
    """The frozen session config dict alone (see ``_worker_config_and_model``)."""
    return _worker_config_and_model(authority, policy)[0]


def _worker_config_and_model(authority, policy):
    """``(config, model)``: the frozen session config the child binds as its only config (``bind_worker_policy``).
    ``command_allowlist`` is approval state rather than launch policy: an ``always`` grant an
    earlier worker of an ordinary session persisted, or one the operator removed by hand, comes
    from the live profile file, as it did before the child's config was frozen. Bypass sessions
    never read the profile."""
    config, model = policy.effective(authority)
    home = Path(str(authority.profile_id))
    if policy.ignore_user_config or not home.is_absolute():
        return config, model
    from gateway.run import _load_gateway_config
    live = _load_gateway_config(home / 'config.yaml')
    config.pop('command_allowlist', None)
    if live.get('command_allowlist') is not None:
        config['command_allowlist'] = live['command_allowlist']
    return config, model


def _session_yolo(authority, route, policy):
    """The route's bypass as the in-process turn arms it on the owner, the one place a revocation
    is recorded: a ``--yolo`` launch seeded once per boundary, then the persisted ``/yolo`` copy."""
    from tools.approval import is_session_yolo_enabled
    from tools.approval_yolo import restore_gateway_yolo
    store = getattr(authority.runner, 'session_store', None)
    entry = store.lookup_by_session_key(route) if store is not None else None
    restore_gateway_yolo(route, getattr(entry, 'yolo', None), launch=bool(policy.yolo))
    return is_session_yolo_enabled(route)


@contextmanager
def worker_turn_scope(frame):
    """Child side of ``turn_v1``: bind what the in-process turn binds on the owner
    (execute_finite_admission, the route's YOLO, the committed surface), so ``chat -q``/``-z``
    never park a prompt, the session's current YOLO governs this child and a HUD / live-voice /
    voice turn reaches the model as it does in process. Frames without it bind nothing."""
    from gateway.session_finite import finite_turn_scope
    from gateway.session_display import display_turn_scope, restore_display
    from gateway.session_surface import restore_surface, surface_turn_scope
    turn = json.loads(frame['policy'].get('request_json') or '{}').get('turn_v1')
    if turn is None:
        yield
        return
    flags = {k: v for k, v in turn.items() if k not in ('surface_v1', 'display_v1')} if isinstance(turn, dict) else None
    if (flags is None or set(flags) != {'finite', 'unattended', 'yolo'}
            or any(type(v) is not bool for v in flags.values()) or (turn['unattended'] and not turn['finite'])):
        raise ValueError('invalid_managed_worker_bootstrap')
    try:
        surface = restore_surface(turn['surface_v1']) if 'surface_v1' in turn else None
        display = restore_display(turn['display_v1']) if 'display_v1' in turn else None
    except RuntimeStoreError as exc:
        raise ValueError('invalid_managed_worker_bootstrap') from exc
    if turn['yolo']:
        from tools.approval import enable_session_yolo
        enable_session_yolo(frame['route'])
    with finite_turn_scope(turn['finite'], turn['unattended']), surface_turn_scope(surface), \
            display_turn_scope(frame['scope']['execution_id'], display):
        yield


class ManagedWorker:
    def __init__(self, process):
        self.process = process
        # Verified interpreter behind the handle (a launcher trampoline may sit between).
        self.worker: tuple[int, float] | None = None
        self.write_lock = threading.Lock()
        self.commands = queue.Queue(maxsize=16)
        self.closed = threading.Event()
        # Owner-side activity clock: a turn with no frame past agent.gateway_timeout is wedged.
        self.last_frame_at = time.monotonic()
        # Latched the moment Stop is admitted, before any pipe write: the owner's read loop
        # supervises it even while the child has not yet said hello or read its bootstrap.
        self.stop = asyncio.Event()
        # Monotonic instant of the FIRST Stop: one acknowledgment budget runs from here, never
        # renewed by the child's later output or by a repeated Stop.
        self.stopped_at = None
        # The gateway restart/shutdown reason when that stop (not a user's) signalled this worker.
        self.stop_cause = None
        self.writer = threading.Thread(target=self._write_controls, name='managed-control-writer', daemon=True)
        # One dedicated reader thread per worker (never the loop's shared default executor, which
        # parked pipe reads would exhaust). It reads one frame per demand, so the pipe keeps its
        # backpressure, and posts it here; a cancelled next_frame leaves the frame for the next.
        self.reader = None
        self._demand = threading.Semaphore(0)
        self._requested = False
        self._frames = deque()
        self._arrived = None
        self.stderr_drain = None
        # Exact secrets this worker was handed; the stderr sink scrubs them besides the patterns.
        self.secrets = []
        # Bootstrapped with ``detach_v1``: a stopping owner hands it over instead of stopping it.
        self.detachable = False
        self.detach_socket: str | None = None  # its reattach listener path, for fallback-dir cleanup
        self.handed_off = False
        # A detachable worker's durable Stop fence (``fence_stop``): written once, off the loop, by
        # the control writer before the first Stop reaches the worker.
        self.on_stop: Callable[[], None] | None = None
        self._fence_lock = threading.Lock()
        self.fence_requested = False  # a Stop (not a system hand-off) asked for the fence
        # Clear while a detach record may exist but ``on_stop`` is not armed yet (reservation to
        # arming): a Stop acknowledged in that gap would find nothing to fence.
        self.fence_armed = threading.Event()
        self.fence_armed.set()

    def _write_controls(self):
        try:
            while not self.closed.is_set():
                try:
                    frame = self.commands.get(timeout=.5)
                except queue.Empty:
                    continue
                if frame.get('type') == 'stop':
                    self.commit_fence()
                self.send(frame)
        except (OSError, ValueError):
            self.closed.set()

    def commit_fence(self):
        """Write the Stop fence once, blocking until it has committed: whichever of the control
        writer and the Stop's acknowledgment gets here second waits on the first's write."""
        with self._fence_lock:
            fence, self.on_stop = self.on_stop, None
            if fence is not None:
                fence()

    def expect_fence(self):
        """A detach record is about to be reserved: a Stop acknowledged before ``arm_fence`` (or
        ``abandon_fence``) waits for it instead of finding nothing to fence."""
        self.fence_armed.clear()

    def arm_fence(self, fence):
        self.on_stop = fence
        self.fence_armed.set()

    def abandon_fence(self):
        self.fence_armed.set()

    async def fenced(self):
        """Resolves once a latched Stop's durable fence has committed (nothing to wait on for a
        worker that is not detachable): an acknowledged Stop is then never lost to an owner crash."""
        if self.fence_requested and not self.fence_armed.is_set():
            await self._armed()
        if self.fence_requested and (self.on_stop is not None or self._fence_lock.locked()):
            await asyncio.to_thread(self.commit_fence)

    async def _armed(self):
        """Wait for ``fence_armed`` on a thread of its own: the write that arms it runs on the loop's
        shared default executor, which Stops parked on that same executor would starve."""
        from agent.memory_provider import spawn_context_thread
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        def wait():
            self.fence_armed.wait()
            with suppress(RuntimeError):  # the owner loop has closed
                loop.call_soon_threadsafe(lambda: done.done() or done.set_result(None))
        spawn_context_thread(wait, name='managed-stop-fence-armed').start()
        await done

    def _read_frames(self, loop):
        """Reader thread body. It owns ``stdout``: no other thread closes it under a blocked read."""
        try:
            while self._demand.acquire() and not self.closed.is_set():
                item = self._read_turn_frame()
                try:
                    loop.call_soon_threadsafe(self._deliver, item)
                except RuntimeError:
                    return  # the owner loop has closed; nobody is left to read for
                if isinstance(item, Exception):
                    return
        finally:
            self.process.stdout.close()

    def _read_turn_frame(self):
        """The next frame the turn loop handles. ``ACTIVITY_FRAME`` (the worker's agent is still
        active) only moves ``last_frame_at`` and never reaches it, so it renders nowhere and never
        counts as a Stop acknowledgment."""
        while True:
            try:
                item = read_frame(self.process.stdout)
            except (EOFError, ValueError, OSError, RecursionError) as exc:
                return exc  # EOF / invalid or oversized frame / closed pipe: the owner raises it
            if item != ACTIVITY_FRAME:
                return item
            self.last_frame_at = time.monotonic()

    def _deliver(self, item):
        self.last_frame_at = time.monotonic()
        self._frames.append(item)
        self._arrived.set()

    def _take(self):
        item = self._frames[0]
        if isinstance(item, Exception):
            raise item  # stays queued: the reader has exited, every later read fails the same way
        self._frames.popleft()
        self._requested = False
        if not self._frames:
            self._arrived.clear()
        return item

    def drain_stderr(self, path):
        """Route the child's stderr (its tracebacks and redirected prints) into the profile's
        bounded, redacted, private log instead of discarding it."""
        from agent.memory_provider import spawn_context_thread
        from gateway.session_managed_worker_log import drain_worker_stderr
        self.stderr_drain = spawn_context_thread(drain_worker_stderr, name='managed-stderr-drain',
                                                 args=(self.process.stderr, path, self.process.pid, lambda: self.secrets))
        self.stderr_drain.start()

    def control(self, frame):
        if self.closed.is_set():
            raise RuntimeStoreError('managed_worker_lost')
        if frame.get('type') == 'stop':
            if self.stopped_at is None:
                self.stopped_at = time.monotonic()
            self.fence_requested = True
            self.stop.set()
        try:
            self.commands.put_nowait(frame)
        except queue.Full as exc:
            if frame.get('type') == 'stop' and self.on_stop is not None:
                # The writer never sees this Stop; the latch escalates it, and the fence still lands.
                from agent.memory_provider import spawn_context_thread
                spawn_context_thread(self.commit_fence, name='managed-stop-fence').start()
            raise RuntimeStoreError('worker_control_backpressure') from exc

    def _stop_budget(self, ack):
        """Seconds left of the ``ack`` window that opened at the first Stop. Pure: only
        ``control`` stamps ``stopped_at``, so a read before any Stop (the hello) never starts
        the window a later Stop must receive in full."""
        return self.stopped_at + ack - time.monotonic()

    async def next_frame(self, timeout, ack):
        """Read one frame. A requested Stop bounds supervision to ``ack`` seconds TOTAL from the
        first Stop: a child that keeps emitting valid frames is escalated on the same deadline as a
        silent one, instead of leaving the turn started behind it."""
        if self.reader is None:
            self._arrived = asyncio.Event()
            from agent.memory_provider import spawn_context_thread
            self.reader = spawn_context_thread(self._read_frames, name='managed-frame-reader',
                                               args=(asyncio.get_running_loop(),))
            self.reader.start()
        if not self._frames and not self._requested:
            self._requested = True
            self._demand.release()
        arrived = asyncio.ensure_future(self._arrived.wait())
        stopper = asyncio.ensure_future(self.stop.wait())
        try:
            if not self._frames and not self.stop.is_set():
                await asyncio.wait({arrived, stopper}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not self._frames and not self.stop.is_set():
                    raise RuntimeStoreError('managed_worker_hello_timeout')
            if not self._frames:
                # Only a latched Stop gets here; its window runs from the first Stop.
                remaining = self._stop_budget(ack)
                if remaining > 0:
                    await asyncio.wait({arrived}, timeout=remaining)
            if not self._frames:
                if self.process.poll() is not None:
                    raise EOFError('worker exited before the owner enforced Stop')
                raise _ManagedWorkerStopped()
            return self._take()
        finally:
            stopper.cancel()
            arrived.cancel()

    def interrupt(self, message=None, *, tool_reason=None, interrupt_source=None):
        """The legacy ``interrupt(message)`` ABI ``request_hard_interrupt`` falls back to, which every
        drain reaches a worker through: a turn stays adopted after ``execute_managed`` has dropped it
        from ``_managed_workers``, so profile stop and ``session.interrupt`` resolve it as an agent.
        A worker has no in-process turn to cancel — the reason it was stopped is recorded as the
        stop cause (never overwriting one already latched, whose cause won) and the same Stop control
        ``interrupt_managed`` sends goes out.

        A control that cannot be queued is not a failure of the stop: ``managed_worker_lost`` means
        the turn already ended, and ``worker_control_backpressure`` latched Stop first, so the owner's
        read loop escalates on that latch. Raising either would abort a graceful profile restart —
        the drain has no handler for it.

        A handed-off worker (``gateway.detached_workers``) belongs to the next owner: a system stop
        (this owner's shutdown, its watchdog) leaves it running. A person's Stop cannot reach it as a
        frame (this side's stream is closed), so its group is ended here, before the Stop is
        acknowledged: a dead worker is never spared, and one already reattached hits EOF, so no
        owner runs the turn the user stopped, even if this one exits right after. Its record is then
        fenced off the loop.
        """
        if self.handed_off:
            from agent.interrupt_compat import SYSTEM_INTERRUPT_SOURCE
            if interrupt_source != SYSTEM_INTERRUPT_SOURCE:
                self._end_handed_off()
            return True
        if message is not None and self.stop_cause is None and not self.stop.is_set():
            self.stop_cause = message
        try:
            self.control({'type': 'stop'})
        except RuntimeStoreError as exc:
            logger.debug('managed Stop not queued (%s); the latch escalates it', exc.reason)
        return True

    def _end_handed_off(self):
        """End the verified worker's group now (a few syscalls), then write its Stop fence on a
        side thread."""
        if self.worker is not None:
            from gateway.session_detached_workers import kill_recorded
            kill_recorded({'pid': self.worker[0], 'birth': self.worker[1]})
        self.fence_requested = True
        if self.on_stop is not None:
            from agent.memory_provider import spawn_context_thread
            spawn_context_thread(self.commit_fence, name='managed-stop-fence').start()

    def respond(self, kind, prompt_id, value):
        self.control({'type': kind, 'prompt_id': prompt_id, 'value': value})

    def send(self, frame):
        with self.write_lock:
            self.process.stdin.write(encode_frame(frame))
            self.process.stdin.flush()

    def _signal_worker(self, kill):
        """Signal the verified interpreter, not only the handle: a launcher that exec-chained
        or exited leaves the real worker outside the Popen's reach."""
        import psutil
        if self.worker is None or self.worker[0] == self.process.pid:
            return
        try:
            proc = psutil.Process(self.worker[0])
            from hermes_cli.process_identity import worker_birth
            if worker_birth(proc) == self.worker[1]:
                (proc.kill if kill else proc.terminate)()
        except psutil.Error:
            pass

    def _signal_group(self, kill):
        """POSIX: signal the worker's whole process group (it leads one, WORKER_POPEN), so the tool
        children a killed worker never reaps with _die_with_owner go too. Only while the leader is
        unreaped and still leads its group; otherwise (Windows, gone) the handle alone."""
        if os.name != 'nt' and self.process.poll() is None:
            import signal
            try:
                if os.getpgid(self.process.pid) == self.process.pid:
                    os.killpg(self.process.pid, signal.SIGKILL if kill else signal.SIGTERM)  # windows-footgun: ok — POSIX only
                    return
            except (ProcessLookupError, PermissionError):
                pass
        (self.process.kill if kill else self.process.terminate)()

    def hand_off(self):
        """Leave the worker running for the next owner: close this side's control stream (the
        worker reads EOF and listens on its socket). No signal is sent."""
        self.handed_off = True
        with self.write_lock:
            hangup = getattr(self.process, 'hangup', None)
            with suppress(OSError, ValueError):
                (hangup or self.process.stdin.close)()

    def release(self):
        """``close`` without the signals and the wait: a handed-off worker keeps running."""
        self.closed.set()
        self._demand.release()
        if self.writer.ident is not None:
            self.writer.join(timeout=5)
        with suppress(OSError, ValueError):
            self.process.stdin.close()
        if self.reader is None:
            self.process.stdout.close()
        else:
            self.reader.join(timeout=5)
        if self.stderr_drain is not None:
            self.stderr_drain.join(timeout=5)

    def close(self):
        self.closed.set()
        self._demand.release()  # a reader parked between frames exits; one mid-read ends at EOF
        if self.process.poll() is None:
            self._signal_worker(kill=False)
            self._signal_group(kill=False)
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._signal_worker(kill=True)
            self._signal_group(kill=True)
            # Still unreaped after SIGKILL (a launcher's handle): the teardown below must still run.
            with suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=5)
        else:
            self._signal_worker(kill=True)
        if self.writer.ident is not None:
            self.writer.join(timeout=5)
        self.process.stdin.close()
        if self.reader is None:
            self.process.stdout.close()
        else:
            self.reader.join(timeout=5)
        if self.stderr_drain is not None:
            self.stderr_drain.join(timeout=5)  # EOF once the child is gone; the thread closes it
        elif self.process.stderr is not None:
            self.process.stderr.close()


def interrupt_managed(authority, actor, ref, generation):
    worker = getattr(authority, '_managed_workers', {}).get(ref.session_id)
    if worker is None:
        return False
    authority.authorize(actor, ref, 'session:control')
    authority.check_approval_generation(ref.session_id, generation)
    if worker.handed_off:
        # Still registered until its drain settles, but its stream is closed: a Stop frame would
        # never arrive. The person's Stop ends it the way ``interrupt`` does.
        return worker.interrupt()
    worker.control({'type': 'stop'})
    return True


async def fenced_stop(authority, ref):
    """A Stop is acknowledged only after its durable fence committed: an owner crash right after
    the ack must not let the next owner re-adopt the stopped turn."""
    worker = getattr(authority, '_managed_workers', {}).get(ref.session_id)
    if worker is not None:
        await worker.fenced()


def _prompt_frame(authority, ref, row, worker, frame):
    live = authority.sessions[ref.session_id]
    controls = live.controls
    kind = frame.get('type')
    if kind == 'prompt_settled' and set(frame) == {'type', 'prompt_id'}:
        prompt_id = frame['prompt_id']
        controls.remote_responders.pop(prompt_id, None)
        saved = controls.pending.pop(prompt_id, None)
        if saved:
            live.event_stream.publish(ref.session_id, {'prompt_id': prompt_id,
                'execution_generation': row['generation']}, event_type=saved[1]['kind'] + '.settled')
        return True
    if kind not in {'approval', 'clarify'}:
        return False
    if len(controls.remote_responders) >= 16:
        raise RuntimeStoreError('worker_control_backpressure')
    if kind == 'approval':
        fields = {'request_id', 'command', 'description', 'allow_session', 'allow_permanent', 'smart_denied', 'edit'}
        data = frame.get('data')
        if set(frame) != {'type', 'data'} or not isinstance(data, dict) or set(data) - fields:
            raise RuntimeStoreError('invalid_worker_frame')
        prompt_id = data.get('request_id')
    else:
        if (set(frame) != {'type', 'prompt_id', 'question', 'choices', 'multi_select'}
                or not isinstance(frame['question'], str) or not isinstance(frame['choices'], list)
                or any(not isinstance(c, str) for c in frame['choices']) or type(frame['multi_select']) is not bool):
            raise RuntimeStoreError('invalid_worker_frame')
        prompt_id = frame['prompt_id']
    if not isinstance(prompt_id, str) or not prompt_id or prompt_id in controls.pending:
        raise RuntimeStoreError('invalid_worker_frame')
    controls.remote_responders[prompt_id] = worker.respond
    if kind == 'approval':
        authority.register_approval(ref.session_id, row['generation'], live.route, data)
    else:
        entry = SimpleNamespace(clarify_id=prompt_id, question=frame['question'], choices=frame['choices'],
                                multi_select=frame['multi_select'], event=threading.Event())
        authority.register_clarify(ref.session_id, row['generation'], entry)
    return True


def _worker_env(authority):
    """Child env for the OWNING profile under multiplex: its HERMES_HOME plus its ``.env``
    secrets over a scrubbed base, never the launch profile's process environment (the same
    rule MCP stdio children and shell hooks follow) — except for the launch profile's own
    worker, whose scope legitimately includes its frozen launch env. Single-profile gateways
    inherit the process env byte-for-byte, exactly as before."""
    from pathlib import Path
    from agent.secret_scope import is_multiplex_active
    from tools.environments.local import _is_routed_home
    home = Path(str(authority.profile_id))
    if not home.is_absolute():
        return None
    # Keyed on the worker's OWNING profile, not only the process-wide multiplex flag: a worker for
    # another profile must never inherit the launch environ even when that flag reads False.
    routed = _is_routed_home(home)
    if not routed and not is_multiplex_active():
        return None
    from agent.secret_scope import build_profile_secret_scope
    from tools.environments.local import _scrub_credentials, build_subprocess_env, strip_launch_profile_env
    # The scrub removes credentials, not settings: the launch profile's TERMINAL_* policy and
    # its ``.env`` settings would otherwise reach the secondary's worker (cron/kanban rule).
    # Strip the RAW environ before the constructor injects this turn's own session/bridge context:
    # a launch ``.env`` name (HERMES_SESSION_ID...) must not erase a value derived for this turn.
    env = build_subprocess_env(base=strip_launch_profile_env(os.environ.copy(), home), scrub_secrets=True)
    secrets = build_profile_secret_scope(home)
    if routed:
        # Same rule as served_profile_child_env: env_passthrough / first-party carve-outs must not
        # forward launch-process provider credentials that no .env or source snapshot recorded.
        _scrub_credentials(env, inherit_credentials=False)
    else:
        secrets = {**_launch_env_only_credentials(home, env), **secrets}
    env.update({k: v for k, v in secrets.items() if v is not None})
    env['HERMES_HOME'] = str(home)
    from hermes_constants import apply_subprocess_home_env
    apply_subprocess_home_env(env)
    return env


def _launch_env_only_credentials(home, env):
    """Credentials the LAUNCH profile's owner resolves from its frozen launch env
    (``launch_secret_scope``: systemd ``Environment=`` / ``op run`` keys with no ``.env`` line) that
    the scrub removed from *env* — the same mapping the owner's own ``get_secret`` reads for this
    profile. Credential names only: non-credential names the constructor removed on purpose
    (unbound session context, venv markers) stay removed, and Hermes-internal secrets
    (``AUXILIARY_*_API_KEY``, relay auth) never reach a child. Only the launch home's worker calls
    this; a routed home's worker sees its own files only."""
    from tools.environments.local import _scrub_credentials
    from tools.environments.local_env_policy import _is_hermes_internal_secret
    from tui_gateway.launch_profile_policy import launch_secret_scope
    missing = {k: v for k, v in launch_secret_scope(home).items()
               if k not in env and not _is_hermes_internal_secret(k)}
    plain = _scrub_credentials(dict(missing), inherit_credentials=False)
    return {k: v for k, v in missing.items() if k not in plain}


def _interrupted_before_bootstrap(authority, row, cause=None):
    authority.pending_results[row['admission_id']] = {
        'result': {'final_response': '', 'interrupted': True, **({'interrupt_message': cause} if cause else {})},
        'usage': {}}
    return ''


def _latched_stop_cause(authority, session_id, generation):
    """The gateway restart/shutdown cause latched for this generation before its worker existed
    (``run_runtime._stop_spawning_managed``), consumed once; None for a user's Stop."""
    latched = getattr(authority, 'pending_stop_causes', {}).pop(session_id, None)
    return latched[1] if latched and latched[0] == generation else None


def _with_stop_cause(accepted, worker):
    """The wire result carries no interruption cause; the owner recorded which stop it sent."""
    if accepted.get('interrupted') and worker.stop_cause:
        return {**accepted, 'interrupt_message': worker.stop_cause}
    return accepted


def _settled_session_usage(authority, session_id, accepted, execution_id=None):
    """A managed turn's ``message.complete.usage``: the worker exits with its turn, so the session-cumulative counters come from the rows its usage writes committed. A worker that compresses mid-turn ends on a child of this reservation's session; the owner's execution row records that tip (compression moves it in the same transaction), so the path from the tip back to the reservation plus the reservation's own compression ancestors is summed, and stale siblings or the conversation a branch came from never count."""
    import sqlite3
    db = authority.db
    try:
        tip = _execution_tip(db, execution_id)
        path = _continuation_path(db, session_id, tip) if tip and tip != session_id else None
        ids = list(dict.fromkeys([*_compression_ancestors(db, session_id), *(path or [session_id])]))
        rows = [db.get_session(sid) or {} for sid in ids]
    except sqlite3.Error:  # usage is display-only; settlement never waits on it
        return {}
    counts = {key: sum(int(row.get(key) or 0) for row in rows) for key in (
        'input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens', 'reasoning_tokens')}
    prompt = counts['input_tokens'] + counts['cache_read_tokens'] + counts['cache_write_tokens']
    return {'session_usage': {**counts, 'prompt_tokens': prompt, 'completion_tokens': counts['output_tokens'],
                              'total_tokens': prompt + counts['output_tokens'],
                              'api_calls': sum(int(row.get('api_call_count') or 0) for row in rows),
                              'model': str(accepted.get('model') or rows[-1].get('model') or '')}}


def _execution_tip(db, execution_id):
    """The session this worker execution last wrote to, as the owner's ledger records it."""
    if not execution_id:
        return None
    with db._read_ctx() as conn:
        row = conn.execute('SELECT session_id FROM worker_executions WHERE execution_id=?', (execution_id,)).fetchone()
    return row[0] if row else None


def _continuation_path(db, start, tip):
    """Ids from *start* to *tip* when *tip* reaches *start* through compression continuations only, else None."""
    path, current = [tip], tip
    while current != start and len(path) <= 200:
        row = db.get_session(current)
        if not row or not db._is_compression_child_row(row):
            return None
        current = row['parent_session_id']
        path.append(current)
    return path[::-1] if current == start else None


def _compression_ancestors(db, session_id):
    """Root-first ids of the sessions *session_id* continues by compression, excluding itself."""
    ancestors, current = [], db.get_session(session_id)
    while current and db._is_compression_child_row(current) and len(ancestors) < 200:
        parent = current['parent_session_id']
        if parent in ancestors or parent == session_id:
            break
        ancestors.append(parent)
        current = db.get_session(parent)
    return ancestors[::-1]


def _mark_spawning(authority, ref, row):
    """Mark the generation pre-worker: until the worker registers, a gateway stop has nothing to
    signal, so it latches for this generation instead (#134889 GW-22). Set before ``@`` expansion,
    which may await the network, so a Stop there is never lost."""
    spawning = getattr(authority, '_managed_spawning', None)
    if spawning is None:
        spawning = authority._managed_spawning = {}
    spawning[ref.session_id] = row.get('generation')
    return spawning


async def _stopped_before_spawn(authority, ref, row, policy):
    """A Stop latched for this generation while it had no worker (a gateway stop during ``@``
    expansion, or a user's Stop): consume it and record the interrupted result, never spawning."""
    generation = row.get('generation')
    stops = getattr(authority, 'pending_stops', {})
    if generation is None or stops.get(ref.session_id) != generation:
        return False
    del stops[ref.session_id]
    authority._managed_spawning.pop(ref.session_id, None)
    cause = _latched_stop_cause(authority, ref.session_id, generation)
    exc = _ManagedWorkerStopped()
    await _note_before_settle(_record_lost_attempt(authority, policy, exc, exc.reason, None, owner_stop=bool(cause)))
    _interrupted_before_bootstrap(authority, row, cause)
    return True


def _record_lost_attempt(authority, policy, exc, reason, scope, *, owner_stop=False):
    """Start the board disposition (``worker_lost``) for a lost Kanban card attempt; the task, or None.

    A worker that dies in ``worker.adopt`` never writes ``worker_bound``/``worker_result``, so
    without it the card's run learns nothing from its own loss. A user's Stop or a superseded
    generation is not a loss. A gateway Stop is proof only when the owner enforced it (or
    latched it before bootstrap on a cancelled spawn). EOF or an invalid frame can still be
    a real crash, even with a Stop pending.
    Tracked, so retirement joins the write.
    """
    stopped = isinstance(exc, _ManagedWorkerStopped) or (scope is None and isinstance(exc, asyncio.CancelledError))
    proven_stop = owner_stop and stopped
    if (not getattr(policy, 'kanban_json', None) or reason == 'stale_generation'
            or ((stopped or isinstance(exc, asyncio.CancelledError)) and not proven_stop)):
        return None
    from gateway.session_kanban import record_worker_loss
    from gateway.session_runtime_workers import track_mutation
    return track_mutation(authority, asyncio.to_thread(partial(record_worker_loss, policy, reason, restart=proven_stop,
                                                               drain_stop=proven_stop,
                                                               pid=(scope or {}).get('pid'), bound=scope is not None)))


async def _note_before_settle(recording):
    """Let a lost attempt's board note (``recording``) land before its admission settles, at most
    ``LOSS_RECORD_WAIT_S`` (the write carries on, tracked)."""
    if recording is not None:
        await asyncio.wait({recording}, timeout=LOSS_RECORD_WAIT_S)


async def _settle_lost(authority, row, scope, recording):
    """Settle a lost worker's admission ``unknown`` once its board note (``recording``) landed.

    The note comes first: the submitter exits on the settled 'unknown' and the crash sweep then
    books the bound interpreter, so a later write is dropped and an exit-0 worker_result reads
    as a protocol violation. A busy board holds this up ``LOSS_RECORD_WAIT_S`` at most (the
    write carries on, tracked), and a cancellation during the wait still settles.
    """
    from gateway.session_worker_reservation import lose_admission_worker
    from gateway.session_runtime_workers import tracked_write
    try:
        await _note_before_settle(recording)
    finally:
        await tracked_write(authority, partial(lose_admission_worker, authority, row, scope))


def _worker_argv(authority, row, policy):
    """A detachable worker of a systemd-supervised gateway runs in its own transient user scope
    (``systemd-run --scope`` execs in place: same pid, same pipes), so the service's cgroup kill
    on a restart does not reach it. Everywhere else ``start_new_session`` already detaches it."""
    argv = [sys.executable, '-m', 'agent.managed_worker']
    from gateway.session_detached_workers import detach_enabled
    if policy is None or not detach_enabled(policy):
        return argv
    from tools.process_registry import restart_safe_gateway_child_argv
    return restart_safe_gateway_child_argv(argv, unit_suffix='mw-' + row['admission_id'][:12],
                                           require_restart_safe_scope=False).argv


async def _spawn_registered_worker(authority, ref, row, policy=None):
    """Spawn the turn's child and register it for Stops: ``(worker, process)``, or None when the spawn was cancelled (the
    interrupted result is already recorded). The generation stays marked spawning until registration."""
    spawning = _mark_spawning(authority, ref, row)
    generation = row.get('generation')
    try:
        env = await asyncio.to_thread(_worker_env, authority)
        cwd = (await asyncio.to_thread(Path(__file__).resolve)).parents[1]
        from gateway.session_worker_spawn import acquire_process
        from gateway.session_managed_worker_log import worker_log_path
        log_path = worker_log_path(authority.profile_id)
        process = await acquire_process(subprocess.Popen, _worker_argv(authority, row, policy),
            cwd=cwd, stdin=subprocess.PIPE, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if log_path is None else subprocess.PIPE, **WORKER_POPEN)
    except asyncio.CancelledError as exc:
        # acquire_process owns late-child cleanup; no bootstrap or reservation was sent.
        spawning.pop(ref.session_id, None)
        cause = _latched_stop_cause(authority, ref.session_id, generation)
        await _note_before_settle(_record_lost_attempt(authority, policy, exc, type(exc).__name__, None, owner_stop=bool(cause)))
        _interrupted_before_bootstrap(authority, row, cause)
        return None
    except BaseException:
        spawning.pop(ref.session_id, None)
        raise
    worker = ManagedWorker(process)
    if log_path is not None:
        worker.drain_stderr(log_path)
    workers = getattr(authority, '_managed_workers', None)
    if workers is None:
        workers = authority._managed_workers = {}
    workers[ref.session_id] = worker
    spawning.pop(ref.session_id, None)
    worker.stop_cause = _latched_stop_cause(authority, ref.session_id, generation)
    return worker, process


async def admit_managed(authority, ref, row, policy):
    """The ingress route into a managed worker. A removed folder is refused before a worker exists,
    like the in-process runner: a worker failing in its policy scope reads as a LOST execution
    (``unknown``) and parks every follower behind it."""
    from gateway.run_plugin_injection import reaction_admission
    from gateway.session_detached_workers import has_resume
    from gateway.session_policy import workspace_ready, workspace_unavailable_result
    if has_resume(authority, row):
        # The turn already started in its spared worker: the pre-spawn gates below decide
        # whether to start one and would settle this admission out from under it.
        return await execute_managed(authority, ref, row, policy)
    if reaction_admission(row):
        raise RuntimeStoreError('permission_denied')  # the worker process is not given the reaction tool policy
    if not workspace_ready(policy):
        result = workspace_unavailable_result(policy)
        authority.pending_results[row['admission_id']] = {'result': result, 'usage': {}}
        return result['final_response']
    result = _unsupported_command_result(row)
    if result is not None:
        authority.pending_results[row['admission_id']] = {'result': result, 'usage': {}}
        return result['final_response']
    return await execute_managed(authority, ref, row, policy)


def _unsupported_command_result(row):
    """The never-run result for a managed turn whose text is ``/moa``, else None. The worker runs the
    session's frozen route and never binds a preset, so every route into it (raw ``prompt.submit``,
    a queued row, a slash.exec that got past its own check) is refused here instead of handing the
    worker the literal command. A finite prompt's exit code is its only verdict, so it fails."""
    text = row['payload'].get('text')
    if not isinstance(text, str):
        return None
    from gateway.platforms.event import MessageEvent
    from hermes_cli.commands import resolve_command
    name = MessageEvent(text=text).get_command()
    command = resolve_command(name) if name else None
    if command is None or command.name != 'moa':
        return None
    from agent.i18n import t
    text = t('gateway.moa.managed_session')
    if row['payload'].get('finite') is not True:
        return {'final_response': text, 'messages': []}
    from agent.turn_failure_copy import stamp_failure
    return stamp_failure({'final_response': text, 'messages': [], 'api_calls': 0, 'tools': [],
                          'failed': True, 'completed': False, 'error': text}, 'command_unavailable', False)


async def _finalize_managed_refusal(authority, session_id, accepted):
    """Owner-side drop of a managed worker's safety-refused turn (Bot Chat / safe-mode).

    The worker flushed the refused turn to the SHARED transcript and has now exited (its lease
    released), but a managed worker cannot rewind its own transcript — so the refused turn must be
    dropped HERE or the next worker reloads it and the deterministic safety filter re-refuses every
    later message (the "stuck session" report; #149708 review). No cached owner agent to evict (the
    subprocess is gone), so session_key is None. Best-effort: a refusal must never crash settlement.
    """
    if accepted.get('failure_reason') != 'content_policy_blocked':
        return
    with suppress(Exception):
        await authority.runner._hmwa_retain_content_policy_refused_turn(
            session_id, None, accepted.get('refused_turn_boundary_row_id'))


async def execute_managed(authority, ref, row, policy):
    from gateway.session_detached_workers import take_resume
    record = take_resume(authority, row)
    if record is not None:
        return await _resume_managed(authority, ref, row, policy, record)
    # This route never passes the inbound prepare step, so the worker would read ``@`` tokens as typed.
    from gateway.session_context_refs import managed_turn_text, refused_turn_result
    _mark_spawning(authority, ref, row)
    try:
        text, refusal = await managed_turn_text(authority, row, policy)
    except BaseException:
        authority._managed_spawning.pop(ref.session_id, None)
        raise
    if refusal is not None:
        authority._managed_spawning.pop(ref.session_id, None)
        authority.pending_results[row['admission_id']] = {'result': refused_turn_result(row, refusal), 'usage': {}}
        return refusal
    if await _stopped_before_spawn(authority, ref, row, policy):
        return ''
    spawned = await _spawn_registered_worker(authority, ref, row, policy)
    if spawned is None:
        return ''
    worker, process = spawned
    workers = authority._managed_workers
    # A Stop acknowledged during the env/spawn awaits found no worker and was latched for this
    # generation; consume it in the same step that makes the worker reachable to interrupt_managed.
    authority.adopt_agent(ref.session_id, row['generation'], worker)
    scope, reserving = None, False
    try:
        # The interpreter behind the handle introduces itself first; the owner verifies that
        # identity (alive, same birth, descends from the handle) before reserving for it.
        hello = await worker.next_frame(HELLO_SECONDS, ack=0)
        if worker.stop.is_set():
            # Stopped before the child could receive controls: hello raced the latch; never bootstrap.
            raise _ManagedWorkerStopped()
        from gateway.session_detached_workers import detach_enabled
        from gateway.zero_cut_handover_drain import handover_runs_followups
        # A slot that released a zero-cut handover already handed its workers to the successor; a
        # turn it starts now is its own to finish, never one the successor could reattach to.
        detaches = detach_enabled(policy) and not handover_runs_followups(authority.runner)
        if detaches:
            # Before the first await: the worker is already interruptible, so a Stop acknowledged
            # while the socket path is made or the record reserved waits for the fence.
            worker.expect_fence()
        detach = await _make_socket_path(authority, row) if detaches else None
        # Owned by the turn from here: the mkdtemp fallback dir is removed with the worker even when
        # the reservation, bootstrap or send below raises.
        worker.detach_socket = detach
        # psutil + BEGIN IMMEDIATE: off-loop and retirement-tracked, like admission and claim.
        from gateway.session_runtime_workers import tracked_write
        # From here the write thread, which outlives a cancelled caller (the write is shielded), owns
        # the fence: it arms it once the record is durable, or abandons it if the reservation fails.
        if detaches:
            reserving = True
        scope = await tracked_write(authority, partial(_reserve_and_arm, authority, worker, detach,
                    admission_id=row['admission_id'], process=process, principal_id=row['principal_id'],
                    hello=hello, worker_subject=owner_worker_subject()))
        worker.worker = (scope['pid'], scope['birth'])
        # The child reads nothing else until the exact reservation has committed.
        frame = await asyncio.to_thread(_bootstrap, authority, ref, row, policy, scope, text)
        if detach is not None:
            frame['detach_v1'] = {'socket': detach}
        worker.secrets.extend(v for v in (frame['api_key'], scope['secret']) if isinstance(v, str) and v)
        await asyncio.to_thread(worker.send, frame)
        worker.detachable = detach is not None
        worker.writer.start()
        return await _pump(authority, ref, row, worker, process, scope)
    except (Exception, asyncio.CancelledError) as exc:  # health: allow BLE001 -- every loss settles unknown (or hands off)
        if not reserving:
            worker.abandon_fence()
        return await _turn_lost(authority, ref, row, policy, worker, scope, exc)
    finally:
        workers.pop(ref.session_id, None)
        await asyncio.to_thread(_closer(worker))
        if not worker.handed_off and worker.detach_socket:
            from gateway.session_detached_workers import cleanup_socket_dir
            cleanup_socket_dir(worker.detach_socket)


def _reserve_and_arm(authority, worker, detach, **reservation):
    """Reserve the worker's record and, when it detaches, arm the Stop fence for it in the same
    step: a Stop acknowledged from here on fences the record, even if the turn that asked for the
    reservation was cancelled while the write was committing."""
    try:
        scope = reserve_admission_worker(authority, detach_socket=detach, **reservation)
    except BaseException:
        worker.abandon_fence()
        raise
    if detach is not None:
        from gateway.session_detached_workers import fence_stop
        worker.arm_fence(partial(fence_stop, authority.db, scope['execution_id'], scope['pid'], scope['birth']))
    return scope


async def _make_socket_path(authority, row):
    """The worker's listener path, made off-loop. A turn lost while the thread is still making it
    never receives the path, so the fallback ``mkdtemp`` directory is removed when the thread ends."""
    from gateway.session_detached_workers import cleanup_socket_dir, socket_path
    made = asyncio.ensure_future(asyncio.to_thread(socket_path, authority.profile_id,
                                                   'admission-worker:' + row['admission_id']))
    try:
        return await asyncio.shield(made)
    except BaseException:
        made.add_done_callback(lambda done: (None if done.cancelled() or done.exception() is not None
                                             else cleanup_socket_dir(done.result())))
        raise


def _closer(worker):
    """How the turn lets go of its worker: a handed-off one keeps running for the next owner."""
    return worker.release if getattr(worker, 'handed_off', False) else worker.close


async def _resume_managed(authority, ref, row, policy, record):
    """A turn whose worker outlived the previous owner (``gateway.detached_workers``): reattach
    over its socket and take the rest of its frames; a failed reattach is the ordinary loss."""
    from gateway.session_detached_workers import kill_recorded, reattach, resume_scope
    scope, worker = resume_scope(authority, record), None
    # ``resume_live_workers`` armed ``detached_resuming`` for this record: no worker answers a Stop
    # until the handshake returns, so ``interrupt`` fences the record itself until then.
    try:
        worker = await reattach(authority, ref, row, record, ManagedWorker)
        authority.adopt_agent(ref.session_id, row['generation'], worker)
        authority.detached_resuming.pop(ref.session_id, None)
        worker.writer.start()
        return await _pump(authority, ref, row, worker, worker.process, scope)
    except (Exception, asyncio.CancelledError) as exc:  # health: allow BLE001 -- every loss settles unknown (or hands off)
        if worker is None:
            await asyncio.to_thread(kill_recorded, record)
        return await _turn_lost(authority, ref, row, policy, worker, scope, exc)
    finally:
        authority.detached_resuming.pop(ref.session_id, None)
        if worker is not None:
            authority._managed_workers.pop(ref.session_id, None)
            await asyncio.to_thread(_closer(worker))
        if worker is None or not worker.handed_off:
            from gateway.session_detached_workers import cleanup_socket_dir
            cleanup_socket_dir(record['socket'])


async def _pump(authority, ref, row, worker, process, scope):
    """The bootstrapped turn's frames until its settlement is recorded; the final response."""
    from gateway.run_turn_progress import publish_worker_tool_event
    accepted = usage = None
    while True:
        frame = await worker.next_frame(None, ack=STOP_ACK_SECONDS)
        # The claim's execution stamp, not a ledger read per frame (publish_execution fences the same way).
        if authority.executing.get(ref.session_id) != row['generation']:
            raise RuntimeStoreError('stale_generation')
        with authority.sessions[ref.session_id].event_stream.lock:
            if _prompt_frame(authority, ref, row, worker, frame):
                continue
        if (isinstance(frame, dict) and set(frame) == {'type', 'reason'}
                and frame['type'] == 'error' and isinstance(frame['reason'], str)
                and frame['reason'] in {'managed_worker_failed', 'managed_worker_exception', MCP_DISCOVERY_TIMEOUT}):
            raise RuntimeStoreError(frame['reason'])
        kind = frame.get('type')
        if kind == 'ready' and set(frame) == {'type', 'pid'} and frame['pid'] == scope['pid']:
            continue
        if kind == 'delta' and set(frame) == {'type', 'text'} and isinstance(frame['text'], str):
            authority.publish_execution(ref.session_id, row['generation'], 'message.delta', {'text': frame['text']})
            continue
        if publish_worker_tool_event(authority, ref.session_id, row['generation'], frame):
            continue
        if kind == 'result' and set(frame) == {'type', 'result'} and accepted is None:
            try:
                accepted, usage = accept_result(frame['result'])
            except ValueError as exc:
                raise RuntimeStoreError('invalid_worker_result') from exc
            authority.sessions[ref.session_id].controls.snapshot(ref.session_id, None)
            await asyncio.to_thread(worker.send, {'type': 'finish'})
            continue
        if frame == {'type': 'finished'} and accepted is not None:
            # 'finished' follows the worker's durable execution.finish: the turn is complete.
            # A slow or non-zero interpreter exit after it is close()'s cleanup, not a loss.
            with suppress(subprocess.TimeoutExpired):
                await asyncio.to_thread(process.wait, 10)
            accepted = _with_stop_cause(accepted, worker)
            await _finalize_managed_refusal(authority, scope['session_id'], accepted)
            # Like in-process execution, settlement belongs to the drain's stream lock.
            authority.pending_results[row['admission_id']] = {
                'result': {**accepted, 'local_viewer': True}, 'usage': usage,
                **await asyncio.to_thread(_settled_session_usage, authority, scope['session_id'], accepted, scope['execution_id'])}
            return accepted['final_response']
        raise RuntimeStoreError('invalid_worker_frame')


async def _turn_lost(authority, ref, row, policy, worker, scope, exc):
    """The turn's execution failed or was cancelled: settle it ``unknown`` (or interrupted before
    bootstrap) and raise; a handed-off worker is neither and ends the drain as cancelled."""
    import logging
    if getattr(worker, 'handed_off', False):
        logging.getLogger(__name__).info('Managed worker handed off for re-adoption: pid %s', (worker.worker or (None,))[0])
        # The next owner answers this turn. A zero-cut slot keeps serving until idle, so its chat
        # handler is released now (a stopping owner's retire would release it later anyway).
        authority.native_waiters.discard(row['admission_id'])
        waiter = authority.waiters.pop(row['admission_id'], None)
        if waiter is not None and not waiter.done():
            waiter.set_exception(RuntimeStoreError('runtime_draining'))
        raise ManagedWorkerHandedOff() from exc
    reason = exc.reason if isinstance(exc, RuntimeStoreError) else type(exc).__name__
    logging.getLogger(__name__).warning('Managed worker lost: %s', reason)
    if scope is None:
        if isinstance(exc, asyncio.CancelledError) or (
                isinstance(exc, RuntimeStoreError) and exc.reason == 'managed_worker_stopped'):
            # Stopped before the child ever received its bootstrap: nothing executed, so
            # this settles like an ordinary interrupted turn (the finally kills the child). A
            # card stopped by this owner's own restart is noted first, so it is not charged.
            await _note_before_settle(_record_lost_attempt(authority, policy, exc, reason, scope,
                                                           owner_stop=bool(worker.stop_cause)))
            return _interrupted_before_bootstrap(authority, row, worker.stop_cause)
        _record_lost_attempt(authority, policy, exc, reason, scope)  # nothing bound: a late note is dropped, never misbooked
        raise exc
    await _settle_lost(authority, row, scope, _record_lost_attempt(authority, policy, exc, reason, scope,
                                                                   owner_stop=bool(getattr(worker, 'stop_cause', None))))
    live = authority.sessions[ref.session_id]
    with live.event_stream.lock:
        live.controls.snapshot(ref.session_id, None)
        authority._publish_pending(ref)
        live.event_stream.publish(ref.session_id, {'text': 'Worker execution is unknown.',
            'content': 'Worker execution is unknown.', 'admission_id': row['admission_id'], 'outcome': 'unknown',
            'status': 'error'})  # the message.complete TurnStatus: never painted as a normal finish
    waiter = authority.waiters.pop(row['admission_id'], None)
    if waiter is not None and not waiter.done():
        waiter.set_result('Worker execution is unknown.')
    # Stop this drain without its ordinary Exception→failed settlement. The
    # committed unknown row deliberately pauses every accepted follower.
    raise ManagedExecutionUnknown('managed_worker_unknown') from exc
