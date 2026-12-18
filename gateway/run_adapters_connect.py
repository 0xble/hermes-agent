"""Bounded platform connect with per-platform startup and reconnect timeouts."""

import asyncio


async def connect_adapter_bounded(
    runner, adapter, platform, *, is_reconnect: bool, initial: bool
) -> bool:
    timeout = runner._platform_connect_timeout_secs(platform, initial=initial)
    connect = adapter.connect(is_reconnect=is_reconnect)
    if timeout <= 0:
        return await connect
    task = asyncio.ensure_future(connect)
    if await runner._wait_or_detach(task, timeout):
        return bool(await task)
    raise TimeoutError(f"{platform.value} connect timed out after {timeout:g}s")


async def connect_adapter_with_timeout(
    runner, adapter, platform, *, is_reconnect: bool = False, initial: bool = False
) -> bool:
    """Connect with a bound so one platform can't block others. ``is_reconnect``: cold boot
    drops the stale server-side queue, a reconnect keeps it. ``initial``: capped budget.

    ``is_reconnect`` is forwarded to ``adapter.connect()`` so platform adapters can distinguish a cold
    first boot (drop any stale server-side queue) from a watcher reconnect after a prolonged outage
    (preserve the queue so messages sent during the outage are delivered rather than silently dropped —
    #46621).
    ``initial`` selects the capped cold-start budget for platforms whose full connect budget is too long
    to spend before the gateway reaches ``running`` (#85993 — Telegram's 180s).
    """
    from hermes_cli.observability.shared_metrics_gateway import record_platform_connect
    try:
        ok = await runner._connect_adapter_bounded(
            adapter, platform, is_reconnect=is_reconnect, initial=initial)
    except Exception as exc:
        record_platform_connect(adapter, platform, is_reconnect=is_reconnect, ok=False, exc=exc)
        raise
    record_platform_connect(adapter, platform, is_reconnect=is_reconnect, ok=bool(ok))
    return ok
