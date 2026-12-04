"""A retain dispatch carries one id, and a retry of the same send reuses it."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

pytest_plugins = ["tests.plugins.memory.test_hindsight_provider"]


def test_retain_dispatch_sends_one_stable_request_id(provider):
    """The id is logged before the send and reused when the same send is retried."""
    seen = []

    async def _retain(**kwargs):
        seen.append(kwargs.get("operation_id"))
        if len(seen) == 1:
            raise TimeoutError("timed out")
        return SimpleNamespace(operation_id=kwargs.get("operation_id"), operation_ids=None)

    provider._client.aretain_batch = AsyncMock(side_effect=_retain)
    provider._resolve_retain_target = lambda fallback: (fallback, None)
    provider.sync_turn("hello", "world")
    provider._retain_queue.join()
    # The timed-out send sits in the retry backlog; the writer retries it after its backoff.
    deadline = time.monotonic() + 12
    while len(seen) < 2 and time.monotonic() < deadline:
        time.sleep(0.1)
    provider._retain_queue.join()
    assert len(seen) == 2
    assert seen[0] == seen[1]
    assert seen[0]  # a real id, not None
    # A fresh send for a different document gets its own id.
    provider._resolve_retain_target = lambda fallback: ("other-doc", None)
    provider.sync_turn("again", "please")
    provider._retain_queue.join()
    assert len(seen) == 3
    assert seen[2] != seen[0]


def test_sync_retain_sends_no_request_id(provider_with_config):
    from tests.plugins.memory.test_hindsight_provider import _make_mock_client

    p = provider_with_config(retain_async=False)
    p._client = _make_mock_client()
    p.sync_turn("hello", "world")
    p._retain_queue.join()
    assert p._client.aretain_batch.await_args.kwargs.get("operation_id") is None
