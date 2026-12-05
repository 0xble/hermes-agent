"""Privacy boundaries on the admission and observability owners extracted by main."""

import asyncio

import pytest

from agent.incognito import incognito_scope, register_session
from tests.fakes.runtime_owner import begin_runtime_epoch


def test_private_turn_cannot_create_relay_host_or_shared_metrics(monkeypatch):
    from agent import relay_runtime
    from hermes_cli.observability import relay_shared_metrics

    def unexpected_profile_lookup():
        raise AssertionError("private instrumentation reached profile discovery")

    monkeypatch.setattr(relay_runtime, "current_profile_key", unexpected_profile_lookup)
    registry = relay_runtime.RelayHostRegistry()
    monkeypatch.setattr(relay_shared_metrics, "_consent_reconcile_done", False)
    with incognito_scope():
        assert registry.for_profile() is None
        assert not relay_runtime.relay_instrumentation_enabled()
        assert not relay_shared_metrics.enabled()
        relay_shared_metrics.observe_lifecycle("session:start")
        assert not relay_shared_metrics._consent_reconcile_done
    assert not registry._hosts


def test_cached_relay_lease_is_revoked_by_private_session():
    from agent import relay_runtime

    host = object.__new__(relay_runtime.RelayRuntime)
    lease = relay_runtime.ConversationLease(
        profile_key="default", session_id="session", platform="telegram",
        host=host, session=object.__new__(relay_runtime.RelaySession),
    )
    assert lease.live_runtime() is host
    register_session("session", True)
    try:
        assert lease.live_runtime() is None
    finally:
        register_session("session", False)
    assert lease.live_runtime() is host


def test_private_inbound_stays_off_durable_authority():
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run_inbound import GatewayInboundMixin
    from gateway.session import SessionSource

    runner = object.__new__(GatewayInboundMixin)
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="chat")
    event = MessageEvent(text="saved", source=source)
    with incognito_scope():
        assert asyncio.run(runner._hm_authority_admission(
            event, source, "topic", False,
        )) == (False, None)


def _open_store(tmp_path):
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_holder import raw_holder
    from tests.fixtures.storage_seed import seed_session
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, "session", "telegram")
    return db, raw_holder(db)


def _admit(db, epoch):
    record, _created = db.admissions.admit(
        epoch=epoch, principal_id="telegram:topic", session_id="session",
        request_id="request", payload={"text": "saved"},
    )
    return record


def test_delayed_native_result_and_worker_receipt_are_withheld(tmp_path):
    from persistence.core.errors import AuthorityRefusal

    db, raw = _open_store(tmp_path)
    try:
        epoch = begin_runtime_epoch(db, instance_id="test")
        admitted = _admit(db, epoch)
        connection = raw._conn
        assert connection is not None
        changes = connection.total_changes
        register_session("session", True)
        try:
            with pytest.raises(AuthorityRefusal, match="^privacy_denied$") as refusal:
                db.admissions.settle(
                    epoch=epoch, admission_id=admitted.admission_id, generation=1,
                    outcome="completed", result={"response": "saved"},
                )
            assert refusal.value.field is None and refusal.value.detail is None

            # The receipt is refused on its owners before its assignment, handler or receipt row.
            with pytest.raises(AuthorityRefusal, match="^privacy_denied$") as refusal:
                db.worker_executions.persist_operation(
                    epoch=epoch, execution_id="worker", session_id="session", generation=1,
                    sequence=1, operation="transcript.append", payload={"messages": []},
                )
            assert refusal.value.field is None and refusal.value.detail is None
            assert connection.total_changes == changes
            assert db.admissions.get(admission_id=admitted.admission_id).status == "queued"
        finally:
            register_session("session", False)
        claimed = db.admissions.claim(epoch=epoch, session_id="session")
        settled = db.admissions.settle(
            epoch=epoch, admission_id=admitted.admission_id, generation=claimed.generation,
            outcome="completed", result={"response": "saved"},
        )
        assert settled.status == "terminal"
    finally:
        db.close()


def test_native_result_carries_identity_across_privacy_transition(tmp_path, monkeypatch):
    from persistence.core.errors import AuthorityRefusal

    db, raw = _open_store(tmp_path)
    try:
        epoch = begin_runtime_epoch(db, instance_id="test")
        admitted = _admit(db, epoch)
        write = raw._execute_write
        changes = raw._conn.total_changes

        def entering_private(fn, *args, **kwargs):
            register_session("session", True)
            return write(fn, *args, **kwargs)

        monkeypatch.setattr(raw, "_execute_write", entering_private)
        try:
            with pytest.raises(AuthorityRefusal, match="^privacy_denied$") as refusal:
                db.admissions.settle(
                    epoch=epoch, admission_id=admitted.admission_id, generation=1,
                    outcome="completed", result={"response": "withheld"},
                )
            assert refusal.value.field is None and refusal.value.detail is None
            assert raw._conn.total_changes == changes
            assert db.admissions.get(admission_id=admitted.admission_id).status == "queued"
        finally:
            register_session("session", False)
            monkeypatch.setattr(raw, "_execute_write", write)
        claimed = db.admissions.claim(epoch=epoch, session_id="session")
        settled = db.admissions.settle(
            epoch=epoch, admission_id=admitted.admission_id, generation=claimed.generation,
            outcome="completed", result={"response": "saved after off"},
        )
        assert settled.status == "terminal"
    finally:
        db.close()
