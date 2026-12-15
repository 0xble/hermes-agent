"""Plugin-triggered gateway turns (``PluginContext.inject_message``): the process-wide injector this
runner publishes, the thread-safe scheduler, and the dispatch through the adapter message path.

Two targets: an existing session (``session_key``; route and session id pinned from the store) or a
messaging chat (``origin``) whose session is created — or continued — through the normal session path
in the calling plugin's OWN profile. The origin path never chooses a profile: the gateway's routing
for that chat through that profile's adapter must already land in the plugin's profile, so a human
follow-up in the same chat keys into the same session."""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import logging
import re
import sqlite3
import weakref
from pathlib import Path
from typing import Any, Mapping, Optional

from gateway.config import Platform
from gateway.delivery import prime_revived_egress
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource

logger = logging.getLogger("gateway.run")

# First element of the identity a plugin's FIFO admission carries (``_admit_plugin_injection``).
_PLUGIN_PRODUCER = "plugin"
_REACTION_PRODUCER = "reaction-prompts"
_REACTION_TAG = "reaction-v1"


def _plugin_identity(row):
    import json
    request_id, identity = row.get("request_id"), None
    if (isinstance(request_id, str) and request_id.startswith("[")
            and str(row.get("principal_id")).startswith("automation:")):
        with contextlib.suppress(ValueError):
            identity = json.loads(request_id)
    return identity if isinstance(identity, list) and identity[:1] == [_PLUGIN_PRODUCER] else ()


def _plugin_admission(row) -> bool:
    return bool(_plugin_identity(row))


def reaction_admission(row) -> bool:
    """Only the committed producer identity, never the prompt or adapter metadata. Any row the
    reaction producer committed counts, including one queued before this policy in the older
    ``["plugin", "reaction-prompts", session_key, uuid]`` shape: a false positive only restricts."""
    from hermes_cli.plugin_injection import is_reaction_identity
    return is_reaction_identity(str(row.get("principal_id")), str(row.get("request_id")))


def _reaction_key(correlation_id) -> bool:
    return isinstance(correlation_id, str) and re.fullmatch(r"seen:[0-9a-f]{64}", correlation_id) is not None


def _reaction_route_refusal(keyless, origin, plugin_home) -> Optional[str]:
    """The reaction identity is the calling plugin's own (its PluginContext), never a kwarg another
    plugin passed; and only the keyed route, which pins the session."""
    from hermes_cli.plugin_injection import is_reaction_caller
    if not is_reaction_caller(plugin_home):
        return "not_authorized"
    return "not_routed" if keyless or origin is not None else None


def _relay_topic_route_refusal(await_dispatch, correlation_id) -> Optional[str]:
    if not await_dispatch:
        return "not_routed"
    from gateway import session_relay_topic
    if not session_relay_topic.correlation_valid(correlation_id):
        return "invalid_correlation"
    return None


def admission_turn_scope(authority, ref, live, row):
    """The scope one claimed FIFO admission executes in. A plugin's message waits for the session's
    running background review and plugin forks instead of superseding them
    (:func:`agent.background_review.turn_waits_for_background_work`); every other admission, a
    person's above all, runs unscoped and supersedes them at once. A person's input queued behind
    the plugin's message (already, or arriving while it waits) or steered or redirected into it
    (:func:`wake_background_wait`) and a gateway drain or profile retirement end that wait at once,
    so neither inherits it."""
    if not _plugin_admission(row):
        return contextlib.nullcontext()
    return _waiting_turn(authority, ref, live)


@contextlib.contextmanager
def _waiting_turn(authority, ref, live):
    import threading
    from agent.background_review import turn_waits_for_background_work
    live.background_wait = person_queued = threading.Event()
    wake_background_wait(authority, ref)  # input committed before the claim stamped this wait

    def ends_wait():
        return person_queued.is_set() or authority.runner._draining or authority.retiring
    try:
        with turn_waits_for_background_work(ends_wait):
            yield
    finally:
        if live.background_wait is person_queued:
            live.background_wait = None


def wake_background_wait(authority, ref, *, person_input=False):
    """A plugin turn of *ref* waiting for background work stops waiting once a person's input is
    queued behind it (from ``SessionAuthority._schedule``, every admission's arrival signal) or,
    with ``person_input``, has landed inside the running turn (:func:`person_input_joined_turn`)."""
    live = authority.sessions.get(ref.session_id)
    wait = getattr(live, "background_wait", None)
    if wait is None or wait.is_set():
        return
    if person_input:
        wait.set()
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _wake_if_person_queued(authority, ref, wait)
        return
    # On the gateway loop (``_schedule``, the drain stamping the wait): the ledger read runs in a
    # worker, never on the loop; the waiting turn polls the event, so a late set still ends it.
    loop.run_in_executor(None, contextvars.copy_context().run, _wake_if_person_queued, authority, ref,
                         wait).add_done_callback(_log_wake_failure)


def _wake_if_person_queued(authority, ref, wait):
    from gateway.session_unattended_unknown import is_unattended
    from hermes_state_runtime import list_session_admissions
    if any(row["status"] == "queued" and not is_unattended(row)
           for row in list_session_admissions(authority.db, session_id=ref.session_id)):
        wait.set()


def _log_wake_failure(future):
    if not future.cancelled() and future.exception() is not None:
        logger.warning("Plugin turn background-wait check failed", exc_info=future.exception())


def person_input_joined_turn(runner, session_key):
    """From ``_fold_into_running_turn`` (every accepted steer and active-turn redirect, whichever
    path accepted it): the person's text went into the running turn and is never queued, so no
    arrival signal reports it."""
    from gateway.session_authorities import active_authority
    authority = active_authority(runner)
    # Every steer, /stop and /new lands here on the loop: with no plugin turn waiting (the common
    # case) nothing touches SessionDB; the owner lookup otherwise runs in a worker, never on the loop.
    if authority is None or not any(_wait_pending(live) for live in list(authority.sessions.values())):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _wake_joined_turn(runner, authority, session_key)
        return
    loop.run_in_executor(None, contextvars.copy_context().run, _wake_joined_turn, runner, authority,
                         session_key).add_done_callback(_log_wake_failure)


def _wait_pending(live):
    wait = getattr(live, "background_wait", None)
    return wait is not None and not wait.is_set()


def _wake_joined_turn(runner, authority, session_key):
    from gateway.session_contract import SessionRef
    session_id = runner.session_store.peek_session_id(session_key)
    if session_id:
        wake_background_wait(authority, SessionRef(authority.profile_id, authority.logical_owner(session_id)),
                             person_input=True)


class GatewayPluginInjectionMixin:
    def _install_plugin_message_injector(self) -> None:
        """Publish this live gateway's plugin message scheduler process-wide. Runs on the gateway
        loop at startup: its context is the one every plugin-triggered turn starts from."""
        from hermes_cli.plugins import publish_gateway_message_host

        self._plugin_injection_context = contextvars.copy_context()
        publish_gateway_message_host(self, self._schedule_plugin_message_injection)

    def _clear_plugin_message_injector(self) -> None:
        """Remove this runner's scheduler without clobbering a newer owner."""
        from hermes_cli.plugins import clear_published_gateway_message_host

        clear_published_gateway_message_host(self)

    def _pinned_session_id(self, session_key: Optional[str]) -> Optional[str]:
        """A reaction answers the conversation it was made in: pin it at schedule time, so a /new or
        /resume before dispatch refuses the turn instead of landing it in the replacement session."""
        lookup = getattr(self.session_store, "lookup_by_session_key", None)
        entry = lookup(session_key) if callable(lookup) and session_key else None
        return entry.session_id if entry is not None and entry.session_id else None

    def _keyed_session_pin(self, session_key: str, plugin_id: str, expected: Optional[str]):
        """``(session id to pin dispatch to, refusal)`` for a keyed injection: the caller's
        *expected* session if the key still holds it, the key's current one for the reaction
        producer, else no pin."""
        if expected is None and plugin_id != _REACTION_PRODUCER:
            return None, None
        current = self._pinned_session_id(session_key)
        if current is None:
            return None, "not_routed"
        return (current, None) if expected in (None, current) else (None, "session_mismatch")

    def _schedule_plugin_message_injection(
        self, *, content: str, plugin_id: str, session_key: Optional[str] = None,
        origin: Optional[Mapping[str, Any]] = None, plugin_home: Optional[Path] = None,
        keyless: bool = False, calling_session_key: str = "",
        await_dispatch: bool = False, correlation_id: Optional[str] = None,
        expected_session_id: Optional[str] = None,
    ):
        """Schedule a plugin-triggered turn on the live gateway loop (thread-safe).

        ``expected_session_id`` (keyed route only; ``inject_plugin_message`` refuses it elsewhere) is
        the conversation the caller resolved the key to: a key now bound to another session is
        refused here (``session_mismatch``), and dispatch and admission refuse the same if it moves later. The reaction producer without one pins whatever
        the key holds now.

        With ``origin`` the profile, origin and adapter checks run here, synchronously, so the plugin
        gets ``False`` for a chat it may not start; authorization is rechecked at dispatch. ``keyless``
        (neither given) picks the target here too (``gateway/plugin_keyless_inject.py``)."""
        from gateway.run import safe_schedule_threadsafe
        from hermes_cli.plugin_injection import GatewayInjectionHandle, InjectionDelivery
        delivery = InjectionDelivery(session_key, correlation_id) if await_dispatch else None

        def refused(reason):
            return GatewayInjectionHandle.resolved(delivery.result(False, reason)) if delivery else False

        loop = getattr(self, "_gateway_loop", None)
        if not getattr(self, "_running", False) or loop is None or loop.is_closed():
            return refused("gateway_unavailable")
        if plugin_id == _REACTION_PRODUCER and (reason := _reaction_route_refusal(keyless, origin, plugin_home)):
            return refused(reason)

        if keyless:
            from gateway import plugin_keyless_inject
            resolved = plugin_keyless_inject.resolve(self, plugin_home=plugin_home, plugin_id=plugin_id,
                                                     calling_session_key=calling_session_key)
            if resolved is None:
                return refused("not_routed")
            target = f"session={resolved[1].route} (no key given)"
            coro = plugin_keyless_inject.admit(self, *resolved, content=content, plugin_id=plugin_id)
        elif origin is not None:
            from gateway import session_relay_topic
            relay_topic = plugin_id == session_relay_topic.PRODUCER and session_relay_topic.origin_allowed(origin)
            # Derive the DM principal server-side. The destination is not an inbound event.
            fields = {**origin, "user_id": origin["chat_id"]} if relay_topic else origin
            source = self._plugin_origin_source(fields, plugin_home=plugin_home, plugin_id=plugin_id)
            if source is None:
                return refused("not_routed")
            target = f"origin={source.platform.value}/{source.chat_id}"
            if relay_topic:
                if (reason := _relay_topic_route_refusal(await_dispatch, correlation_id)):
                    return refused(reason)
                coro = session_relay_topic.dispatch(self, source, content, plugin_home)
            else:
                if not self._plugin_origin_admissible(source, plugin_home=plugin_home, plugin_id=plugin_id):
                    return refused("not_authorized")
                coro = self._dispatch_plugin_origin_injection(source=source, content=content, plugin_id=plugin_id)
        else:
            if not self._plugin_session_key_admissible(session_key, plugin_home=plugin_home, plugin_id=plugin_id):
                return refused("not_authorized")
            expected_session_id, reason = self._keyed_session_pin(session_key, plugin_id, expected_session_id)
            if reason:
                return refused(reason)
            target = f"session={session_key}"
            coro = self._dispatch_plugin_message_injection(
                session_key=session_key, content=content, plugin_id=plugin_id, plugin_home=plugin_home,
                expected_session_id=expected_session_id,
            )
        dispatch_coro = coro
        if delivery is not None:
            coro = delivery.observe(dispatch_coro)
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        # The dispatch, the FIFO drain it may start and every turn that drain runs begin from the
        # gateway's own context, never the caller's: called from a plugin's session fork (its tool
        # handler) or from inside a turn, the caller's context carries the fork's turn origin and
        # that turn's scopes, which the injected turn would otherwise inherit.
        context = getattr(self, "_plugin_injection_context", None)
        context = contextvars.Context() if context is None else context.copy()
        if current_loop is loop:
            try:
                future = loop.create_task(coro, context=context)
            except Exception:
                coro.close()
                if delivery is not None:
                    dispatch_coro.close()
                logger.warning("Plugin message injection scheduling failed", exc_info=True)
                return refused("schedule_failed")
            self._background_tasks.add(future)
            future.add_done_callback(self._background_tasks.discard)
        else:
            # The loop runs the scheduling callback, and so the task, in the context it was
            # submitted from.
            future = context.run(
                safe_schedule_threadsafe, coro, loop, logger=logger,
                log_message="Plugin message injection scheduling failed", log_level=logging.WARNING,
            )
            if future is None:
                if delivery is not None:
                    dispatch_coro.close()
                return refused("schedule_failed")

        def _log_result(completed) -> None:
            try:
                if completed.result():
                    return
            except (asyncio.CancelledError, concurrent.futures.CancelledError):
                return
            except Exception:  # dispatch boundary: the plugin already got True; log, never raise
                logger.warning("Plugin message injection failed: plugin=%s %s", plugin_id, target, exc_info=True)
                return
            logger.warning("Plugin message injection was not routed: plugin=%s %s", plugin_id, target)

        future.add_done_callback(_log_result)
        if delivery is not None:
            return GatewayInjectionHandle.track(future, delivery, loop, dispatch_coro)
        return True

    def _plugin_injection_accepting(self) -> bool:
        return getattr(self, "_running", False) and not getattr(self, "_draining", False)

    def _plugin_injection_scope(self, source: SessionSource, home: Optional[Path] = None):
        """Multiplex: enter the source's profile runtime scope (or *home*'s, when the owner is known)
        around ``handle_message`` so the background task it spawns — the turn AND the reply send after
        the handler returns — inherits that profile's home and secrets (this coroutine runs from the
        default loop context, not from the profile adapter's own intake task)."""
        if getattr(getattr(self, "config", None), "multiplex_profiles", False) is not True:
            return contextlib.nullcontext()
        from gateway.run import _async_profile_runtime_scope
        return _async_profile_runtime_scope(home or self._resolve_profile_home_for_source(source))

    def _plugin_injection_authorized(self, source: SessionSource, *, plugin_id: str, target: str) -> bool:
        """Current gateway authorization for the route the injected turn will run as. Host-side
        plugin code is trusted to ask, never to widen access: a stored or supplied route must pass
        today's allowlists / pairing / allow-all, and adapter-time grants (Discord roles) do not count."""
        try:
            authorized = self._is_user_authorized_for_source(source, allow_adapter_delegation=False)
        except Exception:
            logger.warning("Plugin message injection authorization check failed: plugin=%s %s",
                           plugin_id, target, exc_info=True)
            return False
        if not authorized:
            logger.warning("Plugin message injection denied by current gateway authorization: plugin=%s %s",
                           plugin_id, target)
        return authorized

    def _plugin_session_key_admissible(self, session_key: str, *, plugin_home: Optional[Path], plugin_id: str) -> bool:
        """Synchronous refusal of a keyed injection into another profile's session (local or
        messaging), so the plugin gets ``False``; an unknown key is decided at dispatch, as before.
        Dispatch rechecks."""
        lookup = getattr(self.session_store, "lookup_by_session_key", None)
        if not callable(lookup):
            # Lightweight runners and legacy plugin hosts do not expose the synchronous
            # store facade. Dispatch still performs the authoritative async lookup.
            return True
        entry = lookup(session_key)
        if entry is None or entry.origin is None:
            return True
        from gateway.session_identity import replace_source
        source = replace_source(self._restored_source(entry))
        if source.platform == Platform.LOCAL:
            return self._plugin_local_session(source, session_key, plugin_home=plugin_home,
                                              plugin_id=plugin_id) is not None
        return self._plugin_messaging_session_owned(session_key, plugin_home=plugin_home, plugin_id=plugin_id)

    def _plugin_messaging_session_owned(self, session_key: str, *, plugin_home: Optional[Path],
                                        plugin_id: str) -> bool:
        """A messaging session belongs to the profile its key names (``agent:<profile>:...``) under
        multiplexing, and to the one served profile of a standalone gateway; it must be the plugin's
        own, as on the origin path. A caller with no plugin home is left to dispatch, as before."""
        if plugin_home is None:
            return True
        profile = self._served_profile_for_home(plugin_home)
        owner = profile
        if profile is not None and getattr(getattr(self, "config", None), "multiplex_profiles", False) is True:
            from hermes_state_keys import profile_from_session_key
            owner = profile_from_session_key(session_key)
        if profile is not None and owner == profile:
            return True
        logger.warning("Plugin message injection refused: plugin=%s session=%s belongs to profile %s, not the "
                       "plugin's profile %s", plugin_id, session_key, owner, profile)
        return False

    def _plugin_local_session(self, source: SessionSource, session_key: str, *, plugin_home: Optional[Path],
                              plugin_id: str):
        """A local session's own source passes no chat allowlist, so the plugin's profile boundary is
        the only check: the session authority registered for the plugin's immutable home must hold
        the live session under this key. Its ``LiveSession``, or ``None`` (logged). Never resolved
        through the source's profile, whose fallback is the ambient scope (a default-profile local
        source carries none, so under beta's scope it would read as beta's)."""
        from gateway.session_authorities import authority_for_home
        authority = authority_for_home(self, plugin_home) if plugin_home is not None else None
        live = authority.sessions.get(source.chat_id) if authority is not None else None
        if live is not None and live.route == session_key:
            return live
        logger.warning("Plugin message injection refused: plugin=%s session=%s is not a live local session of the "
                       "plugin's profile home %s", plugin_id, session_key, plugin_home)
        return None

    async def _dispatch_plugin_local_injection(self, source: SessionSource, entry, *, content: str,
                                               plugin_id: str, plugin_home: Optional[Path],
                                               pinned: bool = False) -> bool:
        """A local (CLI/TUI/Desktop) session has no messaging adapter or chat allowlist: the plugin
        turn is committed to its FIFO on the live session's own source and adapter, as a bot delivery
        is, only when the plugin's own profile's authority holds the session (checked before entering
        that scope). Main queued key-less CLI injections into the REPL; this is where they land now."""
        live = self._plugin_local_session(source, entry.session_key, plugin_home=plugin_home, plugin_id=plugin_id)
        if live is None:
            return False
        async with self._plugin_injection_scope(source, plugin_home):
            return bool(await self._admit_plugin_injection(
                self._adapter_for_source(live.source), live.source, session_key=entry.session_key,
                session_id=entry.session_id, content=content, plugin_id=plugin_id, pinned=pinned))

    def _plugin_origin_admissible(self, source: SessionSource, *, plugin_home: Optional[Path], plugin_id: str) -> bool:
        """Under the session authority a plugin turn borrows the connector provenance of a human
        message already committed in that chat, and the gateway never mints it for a chat the
        platform did not deliver: refuse such an origin here, so the plugin gets ``False`` instead of
        a ``True`` for a turn the dispatch then drops. Dispatch rechecks."""
        from gateway.session_authorities import authority_for_home
        from gateway.session_automation import committed_route_envelope
        authority = authority_for_home(self, plugin_home) if plugin_home is not None else None
        if authority is None:
            return True  # no authority: the adapter's normal session path creates the session
        entry = self.session_store.lookup_by_session_key(self._session_key_for_source(source))
        if entry is not None and committed_route_envelope(authority, entry) is not None:
            return True
        logger.warning("Plugin message injection refused: plugin=%s origin=%s/%s has no human message admitted "
                       "yet; a plugin can continue a chat, not open one", plugin_id, source.platform.value,
                       source.chat_id)
        return False

    async def _relay_topic_lane(self, authority, source: SessionSource, session_key: str, plugin_id: str) -> bool:
        """A session-relay note into a Telegram DM topic that a relay wake opened, before any human
        turn there, stays on the relay topic lane. An older session with its own history keeps the
        pre-ledger route it already has."""
        from gateway import session_relay_topic
        if plugin_id != session_relay_topic.PRODUCER or session_relay_topic._topic(source) is None:
            return False
        from gateway.session_store_async import run_store_call
        entry = await self.async_session_store.lookup_by_session_key(session_key)
        return (entry is not None
                and await run_store_call(session_relay_topic.classify, authority, entry)
                in session_relay_topic.WAKEABLE)

    async def _admit_automation_lane(self, authority, adapter, event, identity, session_key, session_id,
                                     plugin_id, authorize, route, pinned=False) -> Any:
        """Admit on the relay topic lane only while no non-relay admission has landed on the topic,
        and only for a correlated wake (``route.identity``). The guards run in the admission's write
        transaction: a human turn that commits between the lane check and the write takes the ordinary
        lane, with the names it committed, and a twin of this wake under the other lane's identity
        makes this write a duplicate."""
        from dataclasses import replace
        from gateway import session_relay_topic
        from gateway.session_store_async import run_store_call
        from hermes_state_runtime import RuntimeStoreError
        twin = route.guard if route is not None else None
        # An unpinned topic note follows the topic if its route changes before it runs.
        follows = route is not None and not pinned and session_relay_topic._topic(event.source) is not None
        lane = (route is not None
                and await self._relay_topic_lane(authority, event.source, session_key, plugin_id))
        if not lane or authorize is not None:
            if route is not None and authorize is None and session_relay_topic._topic(event.source) is not None:
                # The source was read before the lane was chosen, and a named human may have committed
                # in between: admit against the committed names read now, and once more if a human
                # commits while this write is being prepared.
                for attempt in range(2):
                    event = replace(event, source=await session_relay_topic.committed_names(
                        self, authority, session_key, event.source))
                    try:
                        return await authority.admit_automation(
                            adapter, event, identity, authorize_write=twin, relay_topic=False, follows_topic=follows)
                    except RuntimeStoreError as exc:
                        if (attempt or exc.reason != "admission_conflict" or exc.field == "request_id"
                                or exc.field in session_relay_topic.STALE_TARGET):
                            raise
            return await authority.admit_automation(
                adapter, event, identity, authorize_write=authorize or twin, relay_topic=lane,
                follows_topic=follows and authorize is None)
        owner = await run_store_call(authority.logical_owner, session_id)
        try:
            return await authority.admit_automation(
                adapter, event, identity,
                authorize_write=session_relay_topic.TopicGuard(session_relay_topic.human_first(owner), twin),
                relay_topic=True, follows_topic=follows)
        except RuntimeStoreError as exc:
            if exc.field != "human_first":
                raise
        names = await session_relay_topic.committed_names(self, authority, session_key, event.source)
        return await authority.admit_automation(adapter, replace(event, source=names), identity, authorize_write=twin,
                                                follows_topic=follows)

    async def _admit_plugin_injection(
        self, adapter, source: SessionSource, *, session_key: str, session_id: str, content: str,
        plugin_id: str, pinned: bool = False,
    ) -> Optional[bool]:
        """Under a session authority, commit the plugin turn into the session's durable FIFO as a
        trusted producer admission (the heartbeat / completion seam) instead of running it on the
        in-process lane beside an admitted turn. ``None`` means no authority serves this scope and
        the caller keeps the standalone adapter path; a refused admission is ``False``, logged.
        ``pinned``: *session_id* is the caller's expected conversation, so the authority's route-owner
        check refusing it (``admission_conflict``: the key was reset or resumed away) is reported as
        ``session_mismatch``. A conflict on ``request_id`` (this identity was already admitted with another
        payload) stays indeterminate."""
        from agent.incognito import is_incognito
        from hermes_cli.plugin_injection import active_delivery
        # The reaction producer names each reaction by its dedupe key (``seen:<sha256>``) as the
        # injection's correlation id. That key becomes the committed identity, so replay and restart
        # keep reaction origin, and a repeat of the same reaction is refused as a duplicate, so no second turn runs.
        # A reaction-prompts injection without a valid key never takes the ordinary plugin path.
        reaction = plugin_id == _REACTION_PRODUCER
        delivery = active_delivery()
        reaction_id = getattr(delivery, "correlation_id", None) if reaction else None
        if reaction and (not session_id or not _reaction_key(reaction_id)):
            return False
        if is_incognito(session_id):
            return False if reaction else None
        from gateway.session_authorities import active_authority
        authority = active_authority(self)
        if authority is None:
            return False if reaction else None
        import json
        import uuid
        from gateway.session_authority import AdmissionStorageBusy
        from hermes_state_runtime import RuntimeStoreError
        components = [_PLUGIN_PRODUCER, plugin_id, session_key, _REACTION_TAG, reaction_id] if reaction \
            else [_PLUGIN_PRODUCER, plugin_id, session_key, uuid.uuid4().hex]
        identity = json.dumps(components, separators=(",", ":"))
        from gateway import session_relay_topic
        route = None
        if plugin_id == session_relay_topic.PRODUCER:
            # A session-relay note into a Telegram DM topic keeps the wake's identity and the
            # committed human turn's names, whichever route resolved it here.
            route = await session_relay_topic.keyed_route(self, authority, delivery, session_key, session_id,
                                                          content, source, pinned)
            if route.refusal is not None:
                if delivery is not None:
                    delivery.finish(False, route.refusal)
                return False
            if route.settled is not None:
                return route.settled
            source, identity = route.source, route.identity or identity

        event = MessageEvent(
            text=content, message_type=MessageType.TEXT, source=source, internal=True,
            allow_gateway_control=False, message_id=identity,
            metadata={"gateway_session_key": session_key, "gateway_session_id": session_id},
        )
        if delivery is not None:
            delivery.started = True
            delivery.session_key = session_key
            delivery.session_id = session_id
        inserted = []

        def authorize_reaction(conn):
            # The write lock covers the lookup across chat rebinds and the insert.
            if conn.execute("SELECT 1 FROM session_admissions WHERE principal_id=? AND request_id=? LIMIT 1",
                            ("automation:" + session_key, identity)).fetchone() is not None:
                raise RuntimeStoreError("duplicate")
            inserted.append(True)

        try:
            receipt = await self._admit_automation_lane(
                authority, adapter, event, identity, session_key, session_id, plugin_id,
                authorize_reaction if reaction else None, route, pinned)
            if reaction and not inserted:
                if delivery is not None:
                    delivery.finish(False, "duplicate")
                return False
            if delivery is not None:
                delivery.finish(True, "adopted", admission_id=receipt.admission_id)
        except (AdmissionStorageBusy, sqlite3.OperationalError) as exc:
            # Only a held writer is a proven pre-commit refusal, and only for a wake that owns its
            # identity; any other storage error may follow a commit and stays indeterminate.
            if delivery is None or route is None or route.identity is None or not session_relay_topic.lock_refusal(exc):
                raise
            logger.warning("Relay note refused while state.db was locked: session=%s correlation=%s",
                           session_key, delivery.correlation_id)
            return await session_relay_topic.settle_failure(authority, delivery, session_key, session_id,
                                                            content, "storage_busy", pinned)
        except RuntimeStoreError as exc:
            # This error is raised before INSERT; other failures may follow a
            # shielded commit and must remain ambiguous rather than replayable.
            if route is not None and route.guard is not None and exc.field in session_relay_topic.STALE_TARGET:
                # The topic's session ended after its route was read: the caller decides whether the
                # note follows the topic (see session_relay_topic.recover_keyed).
                raise session_relay_topic.TopicEnded(session_key) from exc
            if delivery is not None and route is not None and route.identity is not None:
                # A wake owns its identity: its refusal settles the delivery unless it already committed.
                reason = exc.reason
                if pinned and reason == "admission_conflict" and exc.field != "request_id":
                    reason = "session_mismatch"
                logger.warning("Relay note refused by the session authority: session=%s correlation=%s (%s)",
                               session_key, delivery.correlation_id, exc.reason)
                return await session_relay_topic.settle_failure(authority, delivery, session_key, session_id,
                                                                content, reason, pinned)
            if delivery is not None and exc.reason in {"duplicate", "queue_full"}:
                delivery.finish(False, exc.reason)
            elif (delivery is not None and pinned and exc.reason == "admission_conflict"
                  and exc.field != "request_id"):
                delivery.finish(False, "session_mismatch")
            logger.warning("Plugin message injection refused by the session authority: plugin=%s session=%s "
                           "correlation=%s (%s)", plugin_id, session_key,
                           delivery.correlation_id if delivery else None, exc.reason)
            return False
        logger.info("Plugin message injection admitted: plugin=%s session=%s session_id=%s correlation=%s admission=%s",
                    plugin_id, session_key, session_id, delivery.correlation_id if delivery else None,
                    getattr(receipt, "admission_id", None))
        return True

    async def _dispatch_plugin_message_injection(
        self, *, session_key: str, content: str, plugin_id: str, plugin_home: Optional[Path] = None,
        expected_session_id: Optional[str] = None, topic_locked: bool = False,
    ) -> bool:
        """Route a plugin-triggered turn through the session's live adapter."""
        if not self._plugin_injection_accepting():
            from hermes_cli.plugin_injection import active_delivery
            if delivery := active_delivery():
                delivery.finish(False, "gateway_draining")
            return False
        entry = await self.async_session_store.lookup_by_session_key(session_key)
        if entry is None or entry.origin is None or not self._plugin_injection_accepting():
            return False
        # A requester can retain a session key while /new or /resume rebinds it.
        # Keep an explicitly pinned outcome on the original durable conversation.
        if expected_session_id is not None:
            # Re-read immediately before admission. The first lookup establishes the
            # source, but /new or /resume can rebind the key while ownership and
            # authorization checks run. A pinned requester outcome must not enter the
            # replacement conversation.
            current_entry = await self.async_session_store.lookup_by_session_key(session_key)
            if current_entry is None or current_entry.origin is None or current_entry.session_id != expected_session_id:
                if topic_locked:
                    # The outer topic dispatch supplied a snapshot, not a caller pin.
                    from gateway.session_relay_topic import TopicEnded
                    raise TopicEnded(session_key)
                from hermes_cli.plugin_injection import active_delivery
                if delivery := active_delivery():
                    delivery.finish(False, "session_mismatch")
                return False
            entry = current_entry

        # The outer topic dispatch's snapshot (``topic_locked``) is not a caller pin: its note follows the topic.
        pinned = expected_session_id is not None and not topic_locked
        from gateway.session_identity import replace_source
        source = replace_source(self._restored_source(entry))
        if source.platform == Platform.LOCAL:
            return await self._dispatch_plugin_local_injection(
                source, entry, content=content, plugin_id=plugin_id, plugin_home=plugin_home,
                pinned=pinned)
        if not self._plugin_messaging_session_owned(session_key, plugin_home=plugin_home, plugin_id=plugin_id):
            return False
        if not self._plugin_injection_authorized(source, plugin_id=plugin_id, target=f"session={session_key}"):
            return False

        adapter = self._delivery_adapter_for(source)
        if adapter is None:
            return False

        from gateway import session_relay_topic
        if plugin_id == session_relay_topic.PRODUCER and session_relay_topic._topic(source) is not None:
            from gateway.session_store_async import run_store_call
            live = await run_store_call(self.session_store.settled_live_route, session_key)
            if live is None or live.session_id != entry.session_id:
                if topic_locked:
                    raise session_relay_topic.TopicEnded(session_key)
                return await session_relay_topic.recover_keyed(
                    self, source, session_key, content, plugin_home, pinned)

        event = MessageEvent(
            text=content, message_type=MessageType.TEXT, source=source, internal=True,
            allow_gateway_control=False,
            metadata={
                "hermes_plugin_id": plugin_id, "hermes_plugin_injection": True,
                "gateway_session_key": session_key, "gateway_session_id": entry.session_id,
                "gateway_session_strict": True,
            },
        )
        # Both lanes below answer through this adapter: warm a Relay's egress routing first.
        prime_revived_egress(adapter, event)
        from gateway.wake import WakeNotAccepted, admit_internal_event
        try:
            async with self._plugin_injection_scope(source):
                admitted = await self._admit_plugin_injection(
                    adapter, source, session_key=session_key, session_id=entry.session_id,
                    content=content, plugin_id=plugin_id, pinned=pinned)
                if admitted is not None:
                    return admitted
                # True only on the adapter's admission receipt: a busy queue can refuse the event
                # without raising, and callers treat True as a durable delivery acknowledgement.
                from hermes_cli.plugin_injection import active_delivery
                if delivery := active_delivery():
                    delivery.started = True
                await admit_internal_event(adapter, event)
        except WakeNotAccepted:
            logger.info(
                "Plugin message injection not admitted: plugin=%s session=%s", plugin_id, session_key,
            )
            return False
        except session_relay_topic.TopicEnded:
            # The session ended between the live-route check above and the admission's write.
            if topic_locked:
                raise
            return await session_relay_topic.recover_keyed(
                self, source, session_key, content, plugin_home, pinned)
        logger.info(
            "Plugin message injection dispatched: plugin=%s session=%s session_id=%s",
            plugin_id, session_key, entry.session_id,
        )
        return True

    def _served_profile_for_home(self, home: Optional[Path]) -> Optional[str]:
        """Name of the profile this gateway serves at *home* (a plugin manager's immutable home), or
        ``None`` when this gateway does not serve it."""
        if home is None:
            return None
        from hermes_constants import get_routing_process_hermes_home, hermes_home_key
        key = hermes_home_key(home)
        if getattr(getattr(self, "config", None), "multiplex_profiles", False):
            from gateway.run import _multiplex_profile_homes
            try:
                served = _multiplex_profile_homes(self.config)
            except Exception:
                logger.warning("Plugin message injection: served-profile set unavailable", exc_info=True)
                return None
            return next((name for name, served_home in served if hermes_home_key(served_home) == key), None)
        if hermes_home_key(get_routing_process_hermes_home()) != key:
            return None
        return getattr(self, "_primary_profile_name", None) or self._active_profile_name()

    def _plugin_origin_source(
        self, origin: Mapping[str, Any], *, plugin_home: Optional[Path], plugin_id: str,
    ) -> Optional[SessionSource]:
        """The canonicalized source for a plugin-supplied *origin*, or ``None`` (logged) when the
        plugin may not start a turn there: its profile is not served, the origin is malformed or
        names another profile, that profile has no live adapter for the platform, or the gateway's
        own routing for the chat lands in a different profile."""
        def _refuse(reason: str, *args: Any) -> None:
            logger.warning("Plugin message injection refused: plugin=%s " + reason, plugin_id, *args)

        profile = self._served_profile_for_home(plugin_home)
        if profile is None:
            return _refuse("its profile home %s is not served by this gateway", plugin_home)
        fields = dict(origin)
        requested = fields.pop("profile", None)
        if requested and requested != profile:
            return _refuse("origin names profile %r; plugins may only start sessions in their own profile (%s)",
                           requested, profile)
        try:
            source = SessionSource.from_dict(fields)
        except (KeyError, TypeError, ValueError) as exc:
            return _refuse("invalid origin (%s)", exc)
        where = f"{source.platform.value}/{source.chat_id}"
        adapter = self._adapters_for_profile(profile).get(source.platform)
        if adapter is None:
            return _refuse("no connected %s adapter for profile %s", source.platform.value, profile)
        # Same provenance build_source() stamps on a live inbound event from this adapter, so the
        # identity (receiving bot, runtime profile, authorization home) resolves exactly as it would
        # for a human message in this chat.
        source._transport_adapter_ref = weakref.ref(adapter)
        identity = self._canonicalize(source)
        if identity is None:
            return _refuse("origin %s does not resolve to a served profile", where)
        if identity.runtime_profile != profile:
            return _refuse("origin %s routes to profile %s, not the plugin's profile %s",
                           where, identity.runtime_profile, profile)
        return source

    async def _dispatch_plugin_origin_injection(
        self, *, source: SessionSource, content: str, plugin_id: str
    ) -> bool:
        """Start (or continue) the session at a plugin-supplied origin through the adapter's normal
        message path: ``get_or_create_session`` creates it, the reply goes back to that chat."""
        target = f"origin={source.platform.value}/{source.chat_id}"
        if not self._plugin_injection_accepting():
            from hermes_cli.plugin_injection import active_delivery
            if delivery := active_delivery():
                delivery.finish(False, "gateway_draining")
            return False
        adapter = self._delivery_adapter_for(source)
        if adapter is None:
            logger.warning("Plugin message injection: adapter for %s went away before dispatch", target)
            return False
        if not self._plugin_injection_authorized(source, plugin_id=plugin_id, target=target):
            return False
        from gateway.session_authorities import active_authority
        session_key = self._session_key_for_source(source)
        async with self._plugin_injection_scope(source):
            if plugin_id == _REACTION_PRODUCER and active_authority(self) is None:
                return False  # a reaction turn runs only from the committed FIFO identity, never unrestricted
            if active_authority(self) is not None:
                # The FIFO admits a producer turn only into a session that already holds a
                # committed human turn (its connector provenance is borrowed, never minted), so
                # an origin with no session yet is refused rather than run outside the FIFO.
                entry = await self.async_session_store.lookup_by_session_key(session_key)
                if entry is None:
                    logger.warning("Plugin message injection refused: plugin=%s %s has no session under "
                                   "the session authority yet", plugin_id, target)
                    return False
                return await self._admit_plugin_injection(
                    adapter, source, session_key=session_key, session_id=entry.session_id,
                    content=content, plugin_id=plugin_id)
            from hermes_cli.plugin_injection import active_delivery
            if delivery := active_delivery():
                delivery.started = True
            await adapter.handle_message(MessageEvent(
                text=content, message_type=MessageType.TEXT, source=source, internal=True,
                allow_gateway_control=False,
                # Non-strict: the key is pinned against topic recovery, the session may not exist yet.
                metadata={
                    "hermes_plugin_id": plugin_id, "hermes_plugin_injection": True,
                    "gateway_session_key": session_key,
                },
            ))
        logger.info("Plugin message injection dispatched: plugin=%s %s session=%s", plugin_id, target, session_key)
        return True
