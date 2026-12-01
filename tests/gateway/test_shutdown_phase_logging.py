"""A planned restart must log the authority-settlement phase, bounded, so a stall after
"cron interrupt notices" is attributable (2026-11-29 restart stall)."""
import asyncio
import logging
from types import SimpleNamespace

import pytest

from gateway import run_runtime


@pytest.mark.asyncio
async def test_authority_settlement_logs_its_phase_when_a_task_misses_the_budget(caplog):
    release = asyncio.Event()

    async def stuck_writer():
        await release.wait()

    task = asyncio.create_task(stuck_writer())
    authority = SimpleNamespace(sessions={}, _bot_receipt_tasks={task})
    runner = SimpleNamespace(session_authority=authority)
    authority.runner = runner

    budget = run_runtime.STOP_TAIL_RESERVE_SECONDS + 0.2
    try:
        with caplog.at_level(logging.INFO, logger=run_runtime.logger.name):
            await asyncio.wait_for(run_runtime.settle_gateway_runtime(runner, budget=budget), 5)
    finally:
        release.set()
        await task

    messages = [r.getMessage() for r in caplog.records]
    assert any("did not settle" in m for m in messages)
    assert any(m.startswith("Shutdown phase: authority settlement done") for m in messages)
