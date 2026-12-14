"""The compaction hit path's active-row reads stay bounded by the live context, not archived generations.

A prepared-summary compaction still reads the session's active rows several times in the foreground: the
held-history staleness check (active ids + active transcript page), the snapshot freshness digest (twice per
publication) and the publication's tail enumeration. A long topic keeps 100k+ archived rows beside a few hundred
live ones, and an ``ORDER BY id`` read walks all of them. VM-step ratios keep the bound deterministic; exact
result comparisons with the former statements guard row choice and order.
"""

import pytest

from persistence.conversation.messages import TranscriptView
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.compaction_prepare import _session_freshness
from persistence.sqlite.conversation._store.messages import append_messages_batch, get_active_message_ids
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.transcript_paging import get_messages_page
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


@pytest.fixture()
def db(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    try:
        yield raw_holder(store)
    finally:
        store.close()


def _session(db, sid, archived):
    create_session(db, sid, source="cli")
    # Archived generations interleave with the live rows by id, as successive compactions leave them.
    for generation in range(4):
        db._execute_write(lambda conn, g=generation: conn.executemany(
            "INSERT INTO messages (session_id, role, content, timestamp, active, compacted) "
            "VALUES (?, 'tool', ?, ?, 0, 1)",
            [(sid, f"archived-{g}-{i}", float(i)) for i in range(archived // 4)],
        ))
        append_messages_batch(db, sid, [
            {"role": "user", "content": f"ask {generation}", "timestamp": 300.0},
            {"role": "assistant", "content": f"answer {generation}", "timestamp": 100.0},
        ])


def _steps(reader, read):
    calls = 0

    def progress():
        nonlocal calls
        calls += 1
        return 0

    with reader._read_ctx() as conn:
        conn.set_progress_handler(progress, 10)
        try:
            result = read(conn)
        finally:
            conn.set_progress_handler(None, 0)
    return result, calls


_READS = {
    "active_ids": lambda reader, sid: lambda conn: get_active_message_ids(reader, sid),
    "active_page": lambda reader, sid: lambda conn: [r["id"] for r in get_messages_page(
        reader, sid, view=TranscriptView.ACTIVE, with_pagination=False)[0]],
    "active_page_preview": lambda reader, sid: lambda conn: [r["id"] for r in get_messages_page(
        reader, sid, view=TranscriptView.ACTIVE, tool_preview_chars=64, with_pagination=False)[0]],
    "freshness_digest": lambda reader, sid: lambda conn: _session_freshness(conn, sid),
}


@pytest.mark.parametrize("read", sorted(_READS))
def test_active_reads_do_not_scale_with_archived_rows(db, read):
    _session(db, "small", 2_000)
    _session(db, "large", 40_000)
    reader = StoreHolder(db.db_path, read_only=True)
    try:
        small, small_steps = _steps(reader, _READS[read](reader, "small"))
        large, large_steps = _steps(reader, _READS[read](reader, "large"))
    finally:
        reader.close()
    assert small_steps > 0
    assert large_steps < small_steps * 3, (small_steps, large_steps)
    if read != "freshness_digest":
        assert len(small) == len(large) == 8


def test_active_reads_return_the_former_rows_in_id_order(db):
    _session(db, "s", 400)
    with db._read_ctx() as conn:
        expected = [r[0] for r in conn.execute(
            "SELECT id FROM messages WHERE session_id = 's' AND active = 1 ORDER BY id")]
    assert len(expected) == 8 and expected == sorted(expected)
    assert get_active_message_ids(db, "s") == expected
    for preview in (None, 64):
        rows, _, _ = get_messages_page(db, "s", view=TranscriptView.ACTIVE, tool_preview_chars=preview,
                                       with_pagination=False)
        assert [r["id"] for r in rows] == expected
        latest, _, _ = get_messages_page(db, "s", view=TranscriptView.ACTIVE, tool_preview_chars=preview,
                                         latest=True, limit=3)
        assert [r["id"] for r in latest] == expected[-3:]
    display, _, _ = get_messages_page(db, "s", view=TranscriptView.DISPLAY, with_pagination=False)
    assert len(display) > len(expected)
