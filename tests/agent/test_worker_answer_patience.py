"""The worker's answer wait outlasts the owner's transcript-write patience (#145022)."""
from agent import runtime_session_store as rss
import persistence_assembly


def test_answer_wait_outlasts_the_owner_write_patience_by_the_margin():
    assert rss._worker_rpc_patience_s() == 75.0
    assert rss._worker_rpc_patience_s() > persistence_assembly.transcript_write_patience_s()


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
    monkeypatch.setattr(persistence_assembly, "transcript_write_patience_s", lambda: 81.0)
    rpc("worker.persist")
    assert waits == [rss._worker_rpc_patience_s()] == [96.0]
