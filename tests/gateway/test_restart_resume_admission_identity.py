"""Each synthetic restart resume is admitted once under its own durable identity."""

import asyncio
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource


def _source(thread_id="224426"):
    return SessionSource(
        platform=Platform.TELEGRAM, chat_id="chat", chat_type="group", user_id="u",
        thread_id=thread_id, message_id="inbound",
    )


@pytest.mark.asyncio
async def test_resume_scheduler_admits_each_interruption_marker_once(tmp_path, caplog):
    """Synthetic resumes share their reply anchor but not their durable admission identity."""
    import sqlite3

    from gateway.run_inbound import _admit_outbox_event
    from gateway.run import GatewayRunner

    source = _source("resume-admission")
    source.message_id = "reply-anchor"
    entries = [
        SimpleNamespace(session_key=f"resume-key-{i}", origin=source, resume_turn_id=f"resume-{i}",
                        session_id=f"session-{i}", last_resume_marked_at=i+1, resume_pending=True, suspended=False)
        for i in range(2)
    ]
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(
        restart_resume_policy="continue", durable_outbox_enabled=True,
    )
    import threading
    runner.session_store = SimpleNamespace(_lock=threading.RLock(), _entries={e.session_key: e for e in entries})
    runner._resume_pending_candidates = lambda _platform=None: entries
    runner._auto_resume_ready = lambda _entry: (adapter, source)
    # The fixture's own state map. ``_session_states`` is a runner method (the background-turn
    # gate reads its load through it), so an instance attribute of that name would shadow it.
    fixture_states = {}
    runner._session_state = lambda key: fixture_states.setdefault(
        key, SimpleNamespace(turn=SimpleNamespace(agent=None, started_ts=None))
    )
    runner._peek_session_state = runner._session_state
    runner._release_running_agent_state = lambda key: setattr(
        runner._session_state(key).turn, "agent", None
    )
    runner._persist_active_agents = lambda: None
    tasks = []
    runner._retain_background_task = lambda task: tasks.append(task) or task
    runner._resolve_profile_home_for_source = lambda _source: tmp_path

    class _Adapter:
        _session_tasks = {}

        async def handle_message(self, event):
            await _admit_outbox_event(runner, event, event.source)
            event._gateway_accepted = True
            # A real turn reports completion; "resumed" is only logged after it.
            event._agent_turn_succeeded = True

    adapter = _Adapter()
    caplog.set_level("INFO", logger="gateway.run")
    scheduled = runner._schedule_resume_pending_sessions()
    assert scheduled == 2
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
    finally:
        await runner._get_replay_scheduler().close()

    with sqlite3.connect(tmp_path / "gateway-outbox.db") as db:
        admitted = sorted(row[0] for row in db.execute(
            "SELECT transport_event_id FROM admissions"
        ))
    assert admitted == ["resume:resume-0", "resume:resume-1"]
    assert runner._restart_resume_outcomes == {entry.session_key for entry in entries}
    outcomes = [record.args for record in caplog.records
                if record.msg == "Restart recovery outcome: session=%s outcome=%s"]
    assert sorted(outcomes) == sorted((entry.session_key, "resumed") for entry in entries)
