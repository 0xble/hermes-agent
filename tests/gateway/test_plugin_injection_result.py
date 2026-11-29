"""Correlated admission receipts, following upstream #96179, against the real FIFO."""
import asyncio

import pytest

from persistence.authority.vocabulary import ADMISSION_QUEUE_MAX
from tests.gateway.test_synthetic_native_admission import native_chat
from tests.fixtures.storage_holder import raw_holder



def list_session_admissions(authority, *, session_id, pending_only=True):
    """The session's admissions as row dicts, read through the authority's storage interface handle."""
    from gateway.session_authority import admission_row
    from gateway.session_persistence import authority_persistence
    return [admission_row(row) for row in authority_persistence(authority).admissions.list(
        session_id=session_id, pending_only=pending_only)]

def inject(runner, key, text, correlation_id="relay-note"):
    return runner._schedule_plugin_message_injection(
        session_key=key, content=text, plugin_id="session-relay",
        await_dispatch=True, correlation_id=correlation_id,
    )


def setup(runner):
    runner._running = True
    runner._gateway_loop = asyncio.get_running_loop()


@pytest.mark.asyncio
async def test_queue_refusal_is_retryable_but_admitted_delayed_work_is_not(native_chat, monkeypatch):
    runner, _adapter, authority, source, _sent, turns = native_chat
    setup(runner)
    key = runner._session_key_for_source(source)
    entry = runner.session_store.lookup_by_session_key(key)
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    for n in range(ADMISSION_QUEUE_MAX):
        result = await inject(runner, key, f"filler-{n}", f"filler-{n}")
        assert result.accepted and result.admission_id
    refused = await inject(runner, key, "keyed relay note")
    assert refused.refused and refused.safe_to_retry
    assert refused.reason == "queue_full" and refused.correlation_id == "relay-note"
    rows = list_session_admissions(authority, session_id=entry.session_id)
    assert len(rows) == ADMISSION_QUEUE_MAX
    assert all("keyed relay note" not in str(row["payload"]) for row in rows)
    raw_holder(authority.persistence)._execute_write(lambda conn: conn.execute(
        "UPDATE session_admissions SET status='terminal' WHERE admission_id=?", (rows[0]["admission_id"],)))
    accepted = await inject(runner, key, "keyed relay note")
    assert accepted.accepted and accepted.reason == "adopted" and accepted.admission_id
    assert not accepted.refused and not accepted.safe_to_retry
    rows = list_session_admissions(authority, session_id=entry.session_id)
    assert sum("keyed relay note" in str(row["payload"]) for row in rows) == 1
    assert len(turns) == 1  # admission is acknowledged without waiting for execution


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["timeout_after_commit", "cancel_after_commit", "draining"])
async def test_dispatch_observation_never_turns_possible_commit_into_refusal(native_chat, monkeypatch, mode):
    runner, _adapter, authority, source, _sent, _turns = native_chat
    setup(runner)
    key = runner._session_key_for_source(source)
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    if mode == "draining":
        runner._draining = True
        result = await inject(runner, key, "drained")
        assert result.refused and result.reason == "gateway_draining"
        return
    committed, release = asyncio.Event(), asyncio.Event()
    original = authority.admit_automation

    async def delayed(*args, **kwargs):
        receipt = await original(*args, **kwargs)
        committed.set()
        await release.wait()
        return receipt

    monkeypatch.setattr(authority, "admit_automation", delayed)
    handle = inject(runner, key, "late receipt")
    await asyncio.wait_for(committed.wait(), 10)
    observed = await asyncio.to_thread(handle.result, 0)
    assert observed.reason == "timeout" and observed.indeterminate and not observed.safe_to_retry
    if mode == "cancel_after_commit":
        handle.cancel()
        await asyncio.sleep(0)
        result = await handle
        assert result.indeterminate and not result.refused and not result.safe_to_retry
    else:
        release.set()
        result = await handle
        assert result.accepted and result.admission_id and result.correlation_id == "relay-note"
    entry = runner.session_store.lookup_by_session_key(key)
    assert len(list_session_admissions(authority, session_id=entry.session_id)) == 1
    release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("route, reason", [
    ("keyless_draining", "gateway_draining"),
    ("keyless_draining_after_lookup", "gateway_draining"),
    ("malformed_origin", "not_routed"),
])
async def test_pre_admission_refusal_reason_matches_route(native_chat, monkeypatch, route, reason):
    runner, _adapter, authority, source, _sent, _turns = native_chat
    setup(runner)
    entry = runner.session_store.lookup_by_session_key(runner._session_key_for_source(source))
    if route.startswith("keyless_draining"):
        live = authority.sessions[entry.session_id]
        monkeypatch.setattr("gateway.plugin_keyless_inject.resolve", lambda *args, **kw: (authority, live))
        if route == "keyless_draining":
            runner._draining = True
        else:
            lookup = runner.async_session_store.lookup_by_session_key

            async def drain_after_lookup(key):
                found = await lookup(key)
                runner._draining = True
                return found

            monkeypatch.setattr(runner.async_session_store, "lookup_by_session_key", drain_after_lookup)
        target = {"keyless": True}
    else:
        target = {"origin": {"platform": "not-a-real-platform"}}
    before = list_session_admissions(authority, session_id=entry.session_id)
    handle = runner._schedule_plugin_message_injection(
        **target, content="must-not-land", plugin_id="relay", await_dispatch=True)
    result = await handle
    assert result.reason == reason
    assert result.refused and result.safe_to_retry and not result.indeterminate
    assert list_session_admissions(authority, session_id=entry.session_id) == before
