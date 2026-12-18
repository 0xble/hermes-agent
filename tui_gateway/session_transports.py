"""Additive transport membership for shared live sessions."""
from __future__ import annotations

if False:
    from .server import (
        Transport,
    )

import threading
from tui_gateway.method_ctx import bind_module

# Leaf lock: callers may hold sessions/history locks, never acquire them here.
_session_transport_lock = threading.RLock()


def _new_session_publisher(transport) -> FanoutTransport:
    """One ordering authority from creation, including stdio and single-peer sessions."""
    peers = transport.transports() if isinstance(transport, FanoutTransport) else [transport]
    return FanoutTransport(*(peer for peer in peers if peer is not None and peer is not _detached_ws_transport))


def _transport_is_live_peer(transport) -> bool:
    """Exclude the process fallback sink, parked sentinel, and closed peers."""
    return (transport is not None
            and transport is not _detached_ws_transport
            and transport is not _stdio_transport
            and not isinstance(transport, (_DropTransport, StdioTransport))
            and not _transport_is_dead(transport))


def _publish_session_frame(obj: dict, transport: Transport, *, accept=None) -> bool:
    """Publish through the captured session mailbox, never resolve an owner after stamping."""
    from tui_gateway.event_replay import _stamp_event
    from tui_gateway.hosted_room_member_activity import project_room_member_activity

    admitted = False

    def prepare(frame):
        nonlocal admitted
        if accept is not None and not accept():
            return False
        line = _stamp_event(frame)
        admitted = True
        return line

    if isinstance(transport, FanoutTransport):
        result = transport.publish(obj, prepare)
    else:
        # Request-local/legacy sinks have no session mailbox. Live sessions are
        # created with one even when their only peer is stdio or a host pipe.
        from tui_gateway.transport import write_stamped
        line = prepare(obj)
        if line is False:
            return False
        result = write_stamped(transport, obj, line)
    if admitted:
        project_room_member_activity(obj, _sessions)
    return result


def _session_transport_contains(session: dict | None, transport) -> bool:
    if not session or transport is None or _transport_is_dead(transport):
        return False
    existing = session.get("transport")
    return existing is transport or (
        isinstance(existing, FanoutTransport) and existing.contains(transport))


def _session_live_transports(session: dict | None) -> list:
    existing = (session or {}).get("transport")
    peers = existing.transports() if isinstance(existing, FanoutTransport) else [existing]
    return [peer for peer in peers if _transport_is_live_peer(peer)]


def _session_has_live_transport(session: dict | None, *, excluding=None) -> bool:
    return any(peer is not excluding for peer in _session_live_transports(session))


def _transport_auth_user_id(transport) -> str | None:
    """The owner a row created over ``transport`` belongs to: the host owner's OS subject for any WS-upgrade
    login (a signed-in Webapp or dashboard tab is the machine owner, gateway.owner_identity), so native Desktop
    and the TUI resume it; None for the legacy token, stdio and the PTY child's server-internal credential."""
    from gateway.session_identity import is_authenticated_identity
    if is_authenticated_identity(getattr(transport, "auth_identity", None)):
        from gateway.owner_identity import host_owner_subject
        return host_owner_subject()
    return None


def _session_auth_user_id(session: dict | None) -> str | None:
    """The login ``session`` was created under, stamped on the record as ``auth_user_id``. A second window turns
    the transport slot into a FanoutTransport, which names no login, so only a record without the slot reads
    its transport."""
    session = session or {}
    if "auth_user_id" in session:
        return session["auth_user_id"]
    return _transport_auth_user_id(session.get("transport"))


def _session_client_answers_requests(sid: str) -> bool:
    """Whether a server→client request for *sid* can be answered: False only when every live WebSocket
    client attached to the session is a build that never sent ``client.capabilities`` (Desktop / dashboard
    update separately from this backend; the stdio TUI ships with it). No attached client is still True — the
    question waits in ``open_requests`` for the reconnect replay. Compute-host relays and other non-client
    transports never count."""
    from tui_gateway import server_requests
    from tui_gateway.ws import WSTransport
    clients = [peer for peer in _session_live_transports(_sessions.get(sid)) if isinstance(peer, WSTransport)]
    return not clients or any(server_requests.answers_requests(peer) for peer in clients)


def _session_answering_clients(sid: str) -> list:
    """The live WebSocket clients attached to *sid* that advertised answering server→client requests:
    the windows whose unanimous "not shown here" settles a window-owned request (server_requests.py)."""
    from tui_gateway import server_requests
    from tui_gateway.ws import WSTransport
    return [peer for peer in _session_live_transports(_sessions.get(sid))
            if isinstance(peer, WSTransport) and server_requests.answers_requests(peer)]


def _warn_foreign_login(session: dict, transport) -> None:
    """Ownership is not enforced; a second login sharing a session is only logged, and the agent keeps the
    creator's user id."""
    attaching = _transport_auth_user_id(transport)
    if attaching is None:
        return
    creator = _session_auth_user_id(session)
    if creator != attaching:
        logger.warning("Session %s keeps the user id %s it was created with; a client logged in as %s attached",
                       session.get("session_key"), creator or "(none)", attaching)


def _attach_session_transport(session: dict | None, transport) -> bool:
    """Add live peers; flatten captured queued fanouts without nesting authority."""
    if not session or transport is None:
        return False
    with _session_transport_lock:
        if isinstance(transport, FanoutTransport):
            # Snapshot and attach share detach's lock: a queued fanout cannot
            # resurrect a still-open peer removed during flattening.
            attached = [_attach_session_transport(session, peer) for peer in transport.transports()]
            return any(attached)
        existing = session.get("transport")
        if not isinstance(existing, FanoutTransport):
            # Compatibility for records supplied by embedders. Gateway creation
            # already installs the mailbox before the first event can be emitted.
            existing = session["transport"] = _new_session_publisher(existing)
        if _transport_is_dead(transport):
            existing.detach(transport)
            return False
        live_peer = _transport_is_live_peer(transport)
        if not live_peer and _session_has_live_transport(session):
            return False
        if live_peer and not existing.contains(transport):
            _warn_foreign_login(session, transport)
        # Replace only fallback/dead membership, never the publisher or its
        # in-flight writers. In particular, attaching WS must not leak to stdio.
        for peer in existing.transports():
            if peer is not transport and not _transport_is_live_peer(peer):
                existing.detach(peer)
        existing.attach(transport)
        return existing.contains(transport)


def _detach_session_transport(session: dict | None, transport) -> bool:
    """Remove membership; return whether another live client prevents parking."""
    if not session:
        return False
    with _session_transport_lock:
        (session.get("viewers") or {}).pop(transport, None)
        existing = session.get("transport")
        if not isinstance(existing, FanoutTransport):
            existing = session["transport"] = _new_session_publisher(existing)
        if isinstance(existing, FanoutTransport):
            existing.detach(transport)
            # A closed sibling must not keep an otherwise parked mailbox alive.
            for peer in existing.transports():
                if _transport_is_dead(peer):
                    existing.detach(peer)
            viewers = session.get("viewers") or {}
            for viewer in list(viewers):
                if not existing.contains(viewer) or _transport_is_dead(viewer):
                    viewers.pop(viewer, None)
            # Keep the surviving mailbox: collapsing to a bare transport lets
            # new frames overtake its already queued terminal/control events.
        return _session_has_live_transport(session, excluding=transport)


def _detach_transport_from_sessions(transport) -> list[tuple[str, dict]]:
    """Remove even closed/pruned peers' viewer entries; return clientless slots."""
    with _sessions_lock:
        attached = []
        for sid, session in _sessions.items():
            existing = session.get("transport")
            if (existing is transport
                    or isinstance(existing, FanoutTransport) and existing.contains(transport)
                    or transport in (session.get("viewers") or {})):
                attached.append((sid, session))
    return [(sid, session) for sid, session in attached
            if not _detach_session_transport(session, transport)]


def register(server) -> None:
    bind_module(globals(), server)
