"""The compaction hit path's active-row reads stay bounded by the live context, not archived generations.

A prepared-summary compaction still reads the session's active rows several times in the foreground: the
held-history staleness check (active ids + active transcript page), the snapshot freshness digest (twice per
publication) and the publication's tail enumeration. A long topic keeps 100k+ archived rows beside a few hundred
live ones, and an unbounded ``ORDER BY id`` read walks all of them. Compare VM steps for active IDs,
transcript pages and the freshness digest. Check the IDs and order of the rows returned by page and ID reads.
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


@pytest.mark.parametrize("preview", [None, 64])
def test_latest_active_page_stops_at_page_size(db, preview):
    def tail(reader, sid):
        rows, more, cursor = get_messages_page(
            reader, sid, view=TranscriptView.ACTIVE, latest=True, limit=20, tool_preview_chars=preview)
        assert more and cursor is not None
        return [row["content"] for row in rows]

    for sid, count in (("small", 200), ("large", 4000)):
        create_session(db, sid, source="cli")
        db._execute_write(lambda conn, size=count, key=sid: conn.executemany(
            "INSERT INTO messages (session_id, role, content, timestamp, active, compacted) "
            "VALUES (?, 'user', ?, ?, 1, 0)",
            [(key, str(i), float(size - i)) for i in range(size)]))
    reader = StoreHolder(db.db_path, read_only=True)
    try:
        small, small_steps = _steps(reader, lambda conn: tail(reader, "small"))
        large, large_steps = _steps(reader, lambda conn: tail(reader, "large"))
    finally:
        reader.close()
    assert small == [str(i) for i in range(180, 200)]
    assert large == [str(i) for i in range(3980, 4000)]
    assert 0 < small_steps and large_steps < small_steps * 3, (small_steps, large_steps)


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
