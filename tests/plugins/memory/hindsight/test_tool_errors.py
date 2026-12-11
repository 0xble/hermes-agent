"""A failed Hindsight tool call names its reason, even when the exception carries none."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from plugins.memory.hindsight import HindsightMemoryProvider, _get_loop


@pytest.fixture()
def provider(tmp_path, monkeypatch):
    # An explicit timeout keeps an inherited HINDSIGHT_TIMEOUT from racing the mocks.
    config = {"mode": "cloud", "apiKey": "test-key", "api_url": "http://localhost:9999",
              "bank_id": "test-bank", "budget": "mid", "memory_mode": "hybrid", "timeout": 120}
    config_path = tmp_path / "hindsight" / "config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(json.dumps(config))
    monkeypatch.setattr("plugins.memory.hindsight.get_hermes_home", lambda: tmp_path)
    p = HindsightMemoryProvider()
    p.initialize(session_id="test-session", hermes_home=str(tmp_path), platform="cli")
    client = MagicMock()
    client.aretain_batch = AsyncMock()
    client.arecall = AsyncMock(return_value=SimpleNamespace(results=[]))
    client.areflect = AsyncMock(return_value=SimpleNamespace(text=""))
    client.aclose = AsyncMock()
    p._client = client
    return p


@pytest.mark.parametrize("tool_name, args, client_method, expected", [
    ("hindsight_retain", {"content": "x"}, "aretain_batch",
     "Failed to store memory: timed out after 0.05s waiting for Hindsight "
     "(the write may still finish on the server)"),
    ("hindsight_recall", {"query": "q"}, "arecall",
     "Failed to search memory: timed out after 0.05s waiting for Hindsight"),
    ("hindsight_reflect", {"query": "q"}, "areflect",
     "Failed to reflect: timed out after 0.05s waiting for Hindsight"),
])
def test_tool_timeout_reports_typed_reason(provider, caplog, tool_name, args, client_method, expected):
    """The client wait raises a bare TimeoutError(); the reply must still say what happened."""
    release = asyncio.Event()

    async def _slow(**_kwargs):
        await release.wait()

    getattr(provider._client, client_method).side_effect = _slow
    provider._timeout = 0.05
    loop = _get_loop()
    try:
        with caplog.at_level("WARNING", logger="plugins.memory.hindsight"):
            result = json.loads(provider.handle_tool_call(tool_name, args))
    finally:
        loop.call_soon_threadsafe(release.set)

    assert result["error"] == expected
    record = next(r for r in caplog.records if r.getMessage().startswith(f"{tool_name} failed"))
    assert record.exc_info is not None and record.exc_info[0] is TimeoutError


def test_client_raised_timeout_keeps_its_message_without_claiming_our_limit(provider):
    provider._client.aretain_batch.side_effect = TimeoutError("socket read timed out")
    result = json.loads(provider.handle_tool_call("hindsight_retain", {"content": "x"}))
    assert result["error"] == ("Failed to store memory: timed out waiting for Hindsight: "
                               "socket read timed out (the write may still finish on the server)")


def test_tool_failure_without_message_reports_exception_type(provider):
    provider._client.arecall.side_effect = ConnectionResetError()
    result = json.loads(provider.handle_tool_call("hindsight_recall", {"query": "q"}))
    assert result["error"] == "Failed to search memory: ConnectionResetError"
