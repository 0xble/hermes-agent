"""The worker's answer wait outlasts the owner's transcript-write patience (#145022)."""
from agent import runtime_session_store as rss
from persistence.core.conventions import TRANSCRIPT_WRITE_PATIENCE_S


# The source constant is patched in tests, so this imports the canonical module directly.


def test_answer_wait_outlasts_the_owner_write_patience_by_the_margin():
    assert rss.worker_answer_timeout_s() == 75.0
    assert rss.worker_answer_timeout_s() > TRANSCRIPT_WRITE_PATIENCE_S


def test_rpc_waits_the_derived_deadline_for_the_owner_reply(monkeypatch, tmp_path):
    waits = []

    class Link:
        def send(self, request_id, message):
            pass

        def receive(self, timeout):
            waits.append(timeout)
            return {"jsonrpc": "2.0", "id": 1, "result": {}}

    rpc = rss.WorkerRPC(tmp_path)
    monkeypatch.setattr(rpc, "_connection", lambda deadline: Link())
    rpc("worker.persist")
    assert waits == [rss.worker_answer_timeout_s()]
