"""A worker whose owner stalls past the receipt wait resends the same journal entry instead of failing.

A stalled gateway can outlive one answer wait. Resend the identical journal entry only
while the worker's Stop reader watches and the answer budget has time left. Pre-send
owner losses are retried by WorkerRPC under its separate restart deadline.
"""
import json
import ssl
import threading
from types import SimpleNamespace

import pytest

import agent.runtime_session_store as session_store
from agent.runtime_session_store import RuntimeSessionStore, WorkerPersistenceError, WorkerRPC

SCOPE = {'session_id': 's', 'execution_id': 'w', 'epoch': 1}


@pytest.fixture
def stalling_owner(monkeypatch):
    """A real loopback owner behind real ``WorkerRPC``: it commits the first request it reads but never
    replies (like a frozen loop), and answers a resend with the receipt it already stored."""
    from websockets.sync.server import serve
    from hermes_cli import gateway_client, gateway_runtime
    import hermes_cli.gateway_runtime_discovery as discovery

    state = SimpleNamespace(connections=0, committed=[], receipts={}, swallow=1)

    def handler(ws):
        state.connections += 1
        for raw in ws:
            request = json.loads(raw)
            sequence = request['params']['sequence']
            if sequence not in state.receipts:
                state.committed.append(sequence)
                state.receipts[sequence] = {'count': 1, 'annotations': [{}], 'value': True}
            if state.swallow:
                state.swallow -= 1
                continue
            ws.send(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': state.receipts[sequence]}))

    with serve(handler, '127.0.0.1', 0, subprotocols=['hermes-gateway-v1']) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        endpoint = SimpleNamespace(api_origin=f'http://127.0.0.1:{server.socket.getsockname()[1]}', control_home=None)
        monkeypatch.setattr(gateway_runtime, 'discover_gateway_endpoint',
                            lambda home, timeout: SimpleNamespace(state='ready', endpoint=endpoint, reason_code=None))
        monkeypatch.setattr(discovery, 'query_identify', lambda home, timeout: {'pid': -1})
        monkeypatch.setattr(gateway_client, '_session_ticket', lambda home, endpoint, purpose, timeout: 'ticket')
        receive = session_store._OwnerLink.receive
        monkeypatch.setattr(session_store._OwnerLink, 'receive', lambda link, timeout: receive(link, min(timeout, 2.0)))
        try:
            yield state
        finally:
            server.shutdown()


def test_a_stalled_save_is_resent_and_the_turn_keeps_saving(stalling_owner, tmp_path):
    rpc = WorkerRPC(tmp_path)
    store = RuntimeSessionStore(rpc, SCOPE, tmp_path / 'private')
    store.stop_watch = SimpleNamespace(stopped=threading.Event(), finish=threading.Event())
    rpc.stopped = store.stop_watch.stopped
    try:
        assert store.append_messages_batch('s', [{'role': 'user', 'content': 'hi'}]) == 1
        assert store.refresh_session_turn_lease('s', 'holder') is True
        assert store.failure is None
        # One commit per entry: the resend resolved the first send's receipt on a new connection.
        assert (stalling_owner.connections, stalling_owner.committed) == (2, [1, 2])
    finally:
        store.close()
        rpc.close()


def _owner_unavailable():
    return session_store.WorkerOwnerLinkLost('owner_unavailable')


def _receipt_timeout():
    return session_store.WorkerAnswerTimeout('worker_receipt_timeout')


@pytest.mark.parametrize('failure, wait', [
    (ConnectionRefusedError, 20.0),
    (_owner_unavailable, 20.0),
    (ConnectionRefusedError, 75.0),
    (FileNotFoundError, 20.0),
])
def test_receipt_redial_stops_at_restart_deadline(tmp_path, monkeypatch, failure, wait):
    from hermes_state_errors import GatewayOwnerRestartError

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(session_store, 'time', SimpleNamespace(
        monotonic=lambda: clock.now,
        sleep=lambda seconds: setattr(clock, 'now', clock.now + seconds),
    ))
    dials, sends = [], []
    client = WorkerRPC(tmp_path)

    def unavailable(deadline):
        dials.append((clock.now, deadline))
        raise failure()

    monkeypatch.setattr(client, '_dial', unavailable)
    monkeypatch.setattr(session_store, '_wait_for_stop',
                        lambda watch, seconds: session_store.time.sleep(seconds))

    def rpc(method, **params):
        sends.append(params)
        if len(sends) == 1:
            clock.now += wait
            raise _receipt_timeout()
        return client(method, **params)

    store = RuntimeSessionStore(rpc, SCOPE, tmp_path / 'private')
    store.stop_watch = SimpleNamespace(stopped=threading.Event(), finish=threading.Event())
    try:
        with pytest.raises(GatewayOwnerRestartError, match="retry deadline") as failed:
            store.append_messages_batch('s', [{'role': 'user', 'content': 'hi'}])
        assert len(sends) == 2 and sends[0] == sends[1] and sends[0]['sequence'] == 1
        assert len(dials) > 1 and dials[0][0] == wait + 1.0
        assert {deadline for _, deadline in dials} == {wait + 1.0 + session_store.OWNER_RESTART_TIMEOUT}
        assert clock.now == dials[0][1]
        assert len(store.journal['pending']) == 1 and store.failure == str(failed.value)
        with pytest.raises(WorkerPersistenceError):
            store.append_messages_batch('s', [{'role': 'user', 'content': 'later'}])
        assert len(sends) == 2
    finally:
        store._outbox_owner.close()
        client.close()


@pytest.mark.parametrize('after_timeout, wait, cost, sends, elapsed', [
    # A 20 s answer wait starts at 0, 21, 43, 67 and 95. The next delay reaches
    # the 120 s start deadline. With 75 s waits the last call ends at 151.
    (_receipt_timeout, 20.0, 20.0, 5, 120.0),
    (_receipt_timeout, 75.0, 75.0, 2, 151.0),
    # The owner answered (even with discovery's wording), or the caller failed locally.
    (lambda: WorkerPersistenceError('owner_unavailable'), 20.0, 0.0, 2, 21.0),
    (PermissionError, 20.0, 0.0, 2, 21.0),
    (lambda: ssl.SSLError('tls'), 20.0, 0.0, 2, 21.0),
])
def test_resends_stop_at_the_window_or_the_owners_answer(tmp_path, monkeypatch, after_timeout, wait, cost,
                                                         sends, elapsed):
    clock = SimpleNamespace(now=1000.0)

    def sleep(seconds):
        clock.now += seconds
    monkeypatch.setattr(session_store, 'time', SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    monkeypatch.setattr(session_store, '_wait_for_stop', lambda watch, seconds: sleep(seconds))
    calls = []

    def rpc(method, **params):
        calls.append(params['sequence'])
        if len(calls) == 1:
            clock.now += wait
            raise _receipt_timeout()
        clock.now += cost
        raise after_timeout()

    store = RuntimeSessionStore(rpc, SCOPE, tmp_path / 'private')
    store.stop_watch = SimpleNamespace(stopped=threading.Event(), finish=threading.Event())
    try:
        with pytest.raises(type(after_timeout())):
            store.append_messages_batch('s', [{'role': 'user', 'content': 'hi'}])
        assert (calls, clock.now - 1000.0) == ([1] * sends, elapsed)
        assert store.failure == (str(after_timeout()) or type(after_timeout()).__name__)
        assert len(store.journal['pending']) == 1  # kept for the next explicit retry or adoption
        with pytest.raises(WorkerPersistenceError):
            store.append_messages_batch('s', [{'role': 'user', 'content': 'later'}])  # still sticky
        assert calls == [1] * sends
    finally:
        store._outbox_owner.close()
