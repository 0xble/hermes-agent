"""A Kanban worker spawned while `hermes update` drains the owner waits for it instead of failing.

The dispatcher keeps spawning workers during an update window; the owner answers ``draining``
until the update releases the install. Exiting 1 there books a crash against the card, and two
of those trip the breaker and park a card that never ran (the in-flight handoff cell). The wait
must never submit the claim twice, and a non-transient refusal still fails at once.
"""

import asyncio
from contextlib import asynccontextmanager

import pytest

from hermes_cli import gateway_client, kanban_worker_client


def _owner(states, submitted):
    @asynccontextmanager
    async def connect():
        state = states.pop(0) if states else None
        if state:
            # The exact refusal connect_gateway raises for a draining/starting owner.
            unavailable = getattr(gateway_client, "GatewayUnavailableError", None)
            if unavailable is None:  # pre-fix tree: the same message as a plain client error
                raise gateway_client.GatewayClientError(f"Gateway {state}: update_paused")
            raise unavailable(f"Gateway {state}: update_paused", state)

        class _Client:
            events = asyncio.Queue()

            async def rpc(self, method, **params):
                submitted.append(method)
                return {"session_id": "s1", "receipt": {"status": "terminal", "admission_id": "a1"}}

        yield _Client()

    return connect


@pytest.mark.asyncio
async def test_worker_waits_out_a_draining_owner_and_submits_once(monkeypatch, tmp_path):
    submitted = []
    monkeypatch.setattr(gateway_client, "connect_gateway", _owner(["draining", "starting"], submitted))
    monkeypatch.setattr(kanban_worker_client.asyncio, "sleep", _no_sleep)
    from gateway import session_kanban
    monkeypatch.setattr(session_kanban, "worker_result",
                        lambda *_, require_bound=False: {} if require_bound else {"exit_code": 0, "last_output": "card closed"})
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)

    assert await kanban_worker_client.run({"task_id": "t1"}, str(tmp_path / "kanban.db")) == 0
    assert submitted == ["kanban.run"]


@pytest.mark.asyncio
async def test_worker_fails_at_once_when_the_owner_is_not_transiently_down(monkeypatch, tmp_path):
    submitted = []
    monkeypatch.setattr(gateway_client, "connect_gateway", _owner(["inaccessible"], submitted))
    monkeypatch.setattr(kanban_worker_client.asyncio, "sleep", _no_sleep)
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)

    with pytest.raises(gateway_client.GatewayClientError):
        await kanban_worker_client.run({"task_id": "t1"}, str(tmp_path / "kanban.db"))
    assert submitted == []


async def _no_sleep(_seconds):
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code, receipt_status", [(None, "terminal"), (1, "unknown"), (79, "unknown"), (None, "unknown")])
async def test_admitted_worker_outlasts_the_update_fence_or_reads_its_result(monkeypatch, tmp_path, exit_code, receipt_status):
    """An update may hide the receipt longer than the silence limit without ending the attempt."""
    from gateway import session_kanban

    elapsed = 0.0
    requests = []
    connections = 0
    observed_result = {"exit_code": exit_code} if exit_code is not None else {}

    class Client:
        events = asyncio.Queue()

        async def rpc(self, method, **params):
            requests.append(method)
            if method == "kanban.run":
                return {"session_id": "s1", "receipt": {"status": "started", "admission_id": "a1"}}
            if connections == 1:
                raise gateway_client.GatewayClientError(gateway_client.DISCONNECTED)
            return {"status": receipt_status}

    @asynccontextmanager
    async def connect():
        nonlocal connections
        connections += 1
        if connections == 2:
            raise gateway_client.GatewayUnavailableError("maintenance fence", "draining", "update_paused")
        yield Client()

    async def advance(seconds):
        nonlocal elapsed
        elapsed += 1 if seconds == kanban_worker_client.RECEIPT_POLL_S else kanban_worker_client.OWNER_WAIT_S

    def result(*args, require_bound=False):
        return observed_result if require_bound else {"exit_code": 0}

    monkeypatch.setattr(kanban_worker_client, "time", type("Clock", (), {"monotonic": staticmethod(lambda: elapsed)}))
    monkeypatch.setattr(kanban_worker_client.asyncio, "sleep", advance)
    monkeypatch.setattr(gateway_client, "connect_gateway", connect)
    monkeypatch.setattr(session_kanban, "worker_result", result)
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    params, board_db = {"task_id": "t1"}, tmp_path / "kanban.db"
    if exit_code is None and receipt_status == "unknown":
        with pytest.raises(gateway_client.GatewayClientError, match="Kanban execution unknown; retained by owner"):
            await kanban_worker_client.run(params, board_db)
    else:
        assert await kanban_worker_client.run(params, board_db) == (exit_code or 0)
    assert requests == ["kanban.run", "prompt.receipt"] + (["prompt.receipt"] if exit_code is None else [])
