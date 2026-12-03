"""Worker claim, verify and receipt reads never run on the gateway event loop (#145022)."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from gateway import session_worker


@pytest.mark.asyncio
async def test_claim_and_verify_reads_run_off_the_loop(monkeypatch):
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
    authority = SimpleNamespace(profile_id="p")
    connection = SimpleNamespace(authority=authority,
                                 actor=SimpleNamespace(profile_id="p", capabilities={"x"}, subject="s"))
    claim = await session_worker._claim(connection, {"profile_id": "p"})
    await session_worker._verify(connection, {}, claim)
    assert seen["claim"] != loop_thread and seen["verify"] != loop_thread


@pytest.mark.asyncio
async def test_receipt_admission_read_runs_off_the_loop(monkeypatch):
    from gateway import session_authority
    loop_thread = threading.get_ident()
    seen = {}

    def read(db, admission_id):
        seen["thread"] = threading.get_ident()
        return None

    monkeypatch.setattr(session_authority, "get_session_admission", read)
    authority = SimpleNamespace(authorize=lambda *a: None, sessions={"s": object()}, db=None)
    ref = SimpleNamespace(session_id="s")
    with pytest.raises(Exception):
        await session_authority.SessionAuthority.receipt(authority, SimpleNamespace(), ref, "a")
    assert seen["thread"] != loop_thread
