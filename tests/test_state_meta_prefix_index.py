"""state_meta prefix reads use the key index: a LIKE scanned every row on each call, and on a
large state_meta those scans filled the read pool and spilled reads onto the writer connection."""

from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


def test_list_meta_prefix_is_exact_and_uses_the_key_index(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        holder = raw_holder(store)
        for key in ("heartbeat:a", "heartbeat:b", "heartbeat;z", "heartbeaT:c", "heart_beat:d",
                    "heartbeat%:e", "loop:x"):
            store.state_meta.set(key, "1")

        assert sorted(k for k, _ in holder.list_meta_prefix("heartbeat:")) == ["heartbeat:a", "heartbeat:b"]
        assert [k for k, _ in holder.list_meta_prefix("heartbeat%")] == ["heartbeat%:e"]
        assert holder.list_meta_prefix("") == []

        with holder._read_ctx() as conn:
            plan = " ".join(row[-1] for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT key, value FROM state_meta WHERE key >= ? AND key < ?",
                ("heartbeat:", "heartbeat;")))
        assert "USING INDEX" in plan and "SCAN state_meta" not in plan
