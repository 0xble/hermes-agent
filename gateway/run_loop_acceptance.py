"""A /loop tick's turn runs only while its loop still holds the tick's claim.

A tick is claimed with a token (``LoopState.queued_turn``) that names the turn it runs as: the admission
identity ``["loop-tick", route, <token>]``. Under a session authority that turn may wait in the
durable FIFO behind a running reply; a ``/loop stop``, ``off``, ``clear`` or a replacing ``/loop`` drops
the claim meanwhile, and the turn must then never run. The admitted turn carries the identity as its
``message_id``; the adapter path (no authority) carries the token in ``metadata[LOOP_TICK_METADATA]``.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

LOOP_TICK_METADATA = "loop_tick_id"


async def interval_queue_owner(runner, sid, key, state):
    """Only an executing authority can serialize a due prompt behind its current turn."""
    from gateway.session_authorities import active_authority, admission_owner

    if state.awaiting_response or getattr(state, "mode", None) != "interval" or state.prompt.lstrip().startswith("/"):
        return None
    authority = active_authority(runner)
    if not getattr(authority, "executing", None):
        return None
    # Compression moves the loop and strict transcript pin. The original session
    # still owns the input queue. Resolve that mapping outside the gateway loop.
    epoch = runner._session_invalidation_epoch(key)
    if sid not in authority.executing:
        sid = await runner._run_in_executor_with_context(admission_owner, authority, sid)
    live = authority.sessions.get(sid)
    if live is None or live.route != key or sid not in authority.executing:
        return None
    generation = authority.executing[sid]

    def current(*, claimed=False):
        if runner._session_invalidation_epoch(key) != epoch:
            return False
        if claimed:
            # The predecessor may have finished during the writer hop. The strict
            # route pin and the exact tick claim still gate durable admission.
            return active_authority(runner) is authority
        return (authority.sessions.get(sid) is live and live.route == key
                and authority.executing.get(sid) == generation)

    return current


def loop_tick_id(event: Any) -> Optional[str]:
    """The loop-tick claim token *event* runs as, or None for any other turn."""
    if event is None:
        return None
    token = (getattr(event, "metadata", None) or {}).get(LOOP_TICK_METADATA)
    if isinstance(token, str) and token:
        return token
    return claim_of_identity(getattr(event, "message_id", None))


def claim_of_identity(identity: Any) -> Optional[str]:
    """The claim token in a ``["loop-tick", route, <token>]`` admission identity, else None."""
    if not isinstance(identity, str) or not identity.startswith('["loop-tick"'):
        return None
    try:
        parts = json.loads(identity)
    except ValueError:
        return None
    return parts[2] if isinstance(parts, list) and len(parts) == 3 and isinstance(parts[2], str) else None


async def loop_tick_is_current(runner: Any, event: Any, session_id: str) -> bool:
    """False when *event* is a loop tick whose loop no longer holds its claim (stopped, replaced, paused),
    or one that reaches its turn under ``hermes pause``: it was queued before the pause, and as an
    internal turn it skips the inbound estop gate. That claim is released without spending a run, so
    the tick stays due for the watcher after ``hermes resume``."""
    tick = loop_tick_id(event)
    if tick is None:
        return True
    from agent.estop import check_paused

    paused = check_paused("loop", logger)

    def owned() -> bool:
        from hermes_cli.loops import LoopManager
        ids = dict.fromkeys(filter(None, (session_id, (getattr(event, "metadata", None) or {}).get("gateway_session_id"))))
        for sid in ids:
            mgr = LoopManager(session_id=sid)
            if mgr.owns_tick(tick):
                if paused:
                    mgr.abandon_tick(keep_due=True)
                return not paused
        return False

    if await runner._run_in_executor_with_context(owned):
        return True
    if not paused:
        logger.info("Dropping a /loop tick whose loop was stopped or replaced before it ran (%s)", tick)
    return False
