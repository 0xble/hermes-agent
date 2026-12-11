"""state_meta prefix reads use the key index: a LIKE scanned every row on each call, and on a
large state_meta those scans filled the read pool and spilled reads onto the writer connection."""

from hermes_state import SessionDB


def test_list_meta_prefix_is_exact_and_uses_the_key_index(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    try:
        for key in ("heartbeat:a", "heartbeat:b", "heartbeat;z", "heartbeaT:c", "heart_beat:d",
                    "heartbeat%:e", "loop:x"):
            db.set_meta(key, "1")

        assert sorted(k for k, _ in db.list_meta_prefix("heartbeat:")) == ["heartbeat:a", "heartbeat:b"]
        assert [k for k, _ in db.list_meta_prefix("heartbeat%")] == ["heartbeat%:e"]
        assert db.list_meta_prefix("") == []

        with db._read_ctx() as conn:
            plan = " ".join(row[-1] for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT key, value FROM state_meta WHERE key >= ? AND key < ?",
                ("heartbeat:", "heartbeat;")))
        assert "USING INDEX" in plan and "SCAN state_meta" not in plan
    finally:
        db.close()
