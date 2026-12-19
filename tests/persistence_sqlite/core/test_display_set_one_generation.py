"""A resume's display read (``get_resume_conversations``) is one read generation: a compaction committing between
its display SELECT and its removed-identities SELECT hides nothing (#150102 review; session.transcript reads
inside ``transcript_read_snapshot``, so its own race test no longer reaches ``_display_set``'s transaction).
"""
import pytest

from agent.context_compressor import SUMMARY_PREFIX
from persistence.sqlite.conversation._store import messages
from persistence.sqlite.conversation._store.sessions import create_session, end_session
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


@pytest.mark.parametrize("projection", ["resume", "conversation", "lineage_page"])
def test_a_compaction_between_a_resume_reads_two_selects_drops_nothing(tmp_path, monkeypatch, projection):
    store = open_persistence(profile_scope(home=tmp_path))
    try:
        db = raw_holder(store)
        if projection == "lineage_page":
            create_session(db, "parent", source="cli")
            end_session(db, "parent", "compression")
            create_session(db, "s", source="cli", parent_session_id="parent")
        else:
            create_session(db, "s", source="cli")
        for i in (1, 2):
            messages.append_message(db, "s", "user", f"question {i}")
            messages.append_message(db, "s", "assistant", f"answer {i}")
        original, fired = messages._with_removed_identities, []

        def compaction_lands_between(holder, rows, session_ids, conn=None):
            if not fired:
                fired.append(True)
                tail = messages.get_messages_as_conversation(db, "s")[-2:]
                messages.archive_and_compact(
                    db, "s", [{"role": "user", "content": f"{SUMMARY_PREFIX}\n## Goal\nx"}, *tail],
                    watermark=messages.get_active_message_watermark(db, "s"), tail_count=2)
            return original(holder, rows, session_ids, conn)
        monkeypatch.setattr(messages, "_with_removed_identities", compaction_lands_between)
        if projection == "resume":
            _, display = messages.get_resume_conversations(db, "s")
        elif projection == "conversation":
            display = messages.get_messages_as_conversation(db, "s", include_compacted=True)
        else:
            display = messages.get_messages(db, "s", include_ancestors=True, include_compacted=True)
        assert fired
        texts = [message.get("content") for message in display]
        assert [text for text in texts if text in {"question 2", "answer 2"}] == ["question 2", "answer 2"], texts
    finally:
        store.close()
