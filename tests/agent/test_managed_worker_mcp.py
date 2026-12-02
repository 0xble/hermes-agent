"""Managed Kanban workers keep serving turns while MCP discovery is pending."""
import asyncio
import logging
import threading
from types import SimpleNamespace

import pytest

from tests.waiting import wait_until


def test_kanban_worker_registers_warm_tools_and_finishes_cold_discovery_later(monkeypatch, caplog):
    from agent.managed_worker import discover_profile_mcp
    from tools import mcp_schema_cache as cache
    from tools import mcp_tool as core
    from tools import mcp_tool_discovery as discovery
    from tools import mcp_tool_loop as loop
    from tools.mcp_tool_lifecycle import shutdown_mcp_servers
    from tools.mcp_tool_registration import _existing_tool_names

    warm, slow, excluded = 'worker-warm-test', 'worker-slow-test', 'worker-excluded-test'
    config = {name: {'command': 'fixture'} for name in (warm, slow, excluded)}
    schema = {'name': 'ping', 'inputSchema': {'type': 'object', 'properties': {}},
              'annotations': {'readOnlyHint': True}}
    # Some real servers send zero on the wire. Their tool schemas still need to
    # be available to the first Kanban turn, without a startup connection.
    cache.write_cache_entry(warm, cache.config_fingerprint(config[warm]), tools=[schema], ttl_ms=0)
    monkeypatch.setattr(discovery._config, '_load_mcp_config', lambda: config)
    monkeypatch.setattr(core, '_ensure_mcp_sdk', lambda: True)
    monkeypatch.setattr('hermes_cli.mcp_startup._resolve_discovery_timeout', lambda *_args, **_kwargs: 0.5)
    # Model the existing process lock being held by another profile consumer. This worker
    # must not even attempt to acquire it, including when it discovers cold servers.
    lock_attempted = threading.Event()

    def lock_unavailable():
        lock_attempted.set()
        return core._LOCK_UNAVAILABLE

    monkeypatch.setattr(loop, '_try_acquire_mcp_discovery_lock', lock_unavailable)
    entered, release = threading.Event(), threading.Event()
    started = []

    async def connect(name, config):
        started.append(name)
        # Before the first server connection is attempted, the worker must
        # already have registered the warm tool, even if cold discovery stalls.
        assert core._lazy_server_tool_names[warm][0] in _existing_tool_names()
        if name == slow:
            entered.set()
            assert await asyncio.to_thread(release.wait, 15)
        with core._lock:
            core._server_connecting.discard(name)
        from tools.mcp_tool_registration import _register_from_cache_sync
        return _register_from_cache_sync(name, config, {'tools': [schema]})

    monkeypatch.setattr(discovery, '_discover_and_register_server', connect)
    policy = SimpleNamespace(source='kanban', toolsets=[warm, slow])
    try:
        with caplog.at_level(logging.INFO):
            discover_profile_mcp(policy)
        assert entered.is_set()
        assert not release.is_set()
        assert not lock_attempted.is_set()
        assert started == [slow]
        assert core._lazy_server_tool_names[warm][0] in _existing_tool_names()
        assert any(slow in rec.getMessage() and 'continuing' in rec.getMessage() for rec in caplog.records)
        release.set()
        assert wait_until(lambda: slow in core._lazy_server_tool_names)
        assert core._lazy_server_tool_names[slow][0] in _existing_tool_names()
    finally:
        release.set()
        if entered.is_set():
            assert wait_until(lambda: slow not in core._server_connecting, timeout=5)
        discovery._forget_lazy_server(warm)
        discovery._forget_lazy_server(slow)
        shutdown_mcp_servers()


def test_kanban_discovery_timeout_is_not_fatal(monkeypatch, caplog):
    from agent.managed_worker import MCP_DISCOVERY_TIMEOUT, discover_profile_mcp, worker_error_reason
    from tools import mcp_tool_discovery as discovery

    def timeout(*args, **kwargs):
        raise TimeoutError('slow test server')

    monkeypatch.setattr(discovery, 'prepare_worker_mcp_discovery', lambda _: {'slow': {}})
    monkeypatch.setattr(discovery, '_run_discovery_pass', timeout)
    monkeypatch.setattr(discovery, 'discover_mcp_tools', timeout)
    discover_profile_mcp(SimpleNamespace(source='kanban', toolsets=['slow']))
    assert 'background pass timeout' in caplog.text
    # Keep the existing startup failure attribution for non-Kanban sessions.
    with pytest.raises(TimeoutError) as failure:
        discover_profile_mcp(SimpleNamespace(source='telegram', toolsets=['slow']))
    assert worker_error_reason(failure.value) == MCP_DISCOVERY_TIMEOUT
    assert str(failure.value.__cause__) == 'slow test server'


@pytest.mark.asyncio
async def test_cold_worker_reuses_schema_written_by_lock_owner(monkeypatch, tmp_path):
    from tools import mcp_schema_cache as cache
    from tools import mcp_tool_discovery as discovery
    from tools import mcp_tool_loop as loop

    name = 'cold_worker_test'
    config = {'command': 'fixture', 'lazy': True}
    first_probe = asyncio.Event()
    acquire = loop._try_acquire_path_lock
    owner = None

    def competing_acquire(path):
        nonlocal owner
        if owner is None:
            owner = acquire(path)
            assert owner is not None
            first_probe.set()
        return acquire(path)

    async def unexpected_connect(*args):
        pytest.fail('worker should use the newly seeded cache, not spawn a duplicate')

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(loop, '_try_acquire_path_lock', competing_acquire)
    monkeypatch.setattr(discovery, '_discover_and_register_server', unexpected_connect)
    slot = asyncio.Semaphore(1)
    pending = asyncio.create_task(discovery._discover_worker_server(name, config, slot))
    try:
        await asyncio.wait_for(first_probe.wait(), 3)
        assert not pending.done()
        assert not slot.locked()  # Waiting for this server cannot starve unrelated connects.
        assert owner is not None
        cache.write_cache_entry(name, cache.config_fingerprint(config), tools=[
            {'name': 'ping', 'inputSchema': {'type': 'object', 'properties': {}}},
        ], ttl_ms=0)
        owner.release()
        await asyncio.wait_for(pending, 5)
        assert f'mcp__{name}__ping' in discovery._registration._existing_tool_names()
    finally:
        if owner is not None:
            owner.release()
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        discovery._forget_lazy_server(name)
