"""Worker claim, verify and receipt reads never run on the gateway event loop (#145022)."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
from types import SimpleNamespace

import pytest

from gateway import session_worker
from persistence.core.aio import AwaitableStore
from persistence.core.errors import AuthorityRefusal


@pytest.fixture
def store():
    with ThreadPoolExecutor(max_workers=1) as executor:
        handle = SimpleNamespace(executor=executor)
        handle.aio = AwaitableStore(handle)
        yield handle


@pytest.mark.asyncio
async def test_claim_and_verify_reads_run_off_the_loop(monkeypatch, store):
    loop_thread = threading.get_ident()
    seen = {}
    monkeypatch.setattr(session_worker, "require_serving", lambda authority: None)

    def identity(authority, params, subject):
        seen["claim"] = threading.get_ident()
        return "claim"

    def verify(authority, params, claim):
        seen["verify"] = threading.get_ident()

    monkeypatch.setattr(session_worker, "worker_identity_claim", identity)
    monkeypatch.setattr(session_worker, "verify_worker_identity_claim", verify)
    authority = SimpleNamespace(profile_id="p", persistence=store)
    connection = SimpleNamespace(authority=authority,
                                 actor=SimpleNamespace(profile_id="p", capabilities={"x"}, subject="s"))
    claim = await session_worker._claim(connection, {"profile_id": "p"})
    await session_worker._verify(connection, {}, claim)
    assert seen["claim"] != loop_thread and seen["verify"] != loop_thread


@pytest.mark.asyncio
async def test_receipt_admission_read_runs_off_the_loop(monkeypatch, store):
    from gateway import session_authority
    loop_thread = threading.get_ident()
    seen = {}

    def read(*, admission_id):
        seen["thread"] = threading.get_ident()

    store.admissions = SimpleNamespace(get=read)
    authority = SimpleNamespace(authorize=lambda *a: None, sessions={"s": session_authority.LiveSession(source=None, route="s")}, persistence=store)
    ref = SimpleNamespace(session_id="s")
    with pytest.raises(AuthorityRefusal) as refused:
        await session_authority.SessionAuthority.receipt(authority, SimpleNamespace(), ref, "a")
    assert refused.value.reason == "not_found"
    assert seen["thread"] != loop_thread
