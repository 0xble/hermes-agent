"""The admission ledger's media reads and writes: the held paths, the transcript mentions, the settled media lists
and the durable retirement candidates. File checks and unlinks stay with the owner, after these return.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from hermes_state_prune_budget import check_prune_budget, prune_sql
from persistence.sqlite._state.common import HELD_MEDIA_WHERE
from persistence.sqlite._state.keys import prefix_range
from session_rules.media import hosted_document_references

__all__ = [
    "drop_retired_candidates",
    "history_mentions",
    "record_retired_media",
    "retired_candidates",
    "settled_media",
    "unheld_media",
]


# The paths still held: each live admission's media and hosted documents, and every API turn's images.
def _held_media_paths(conn, media_root):
    # Project only references, not potentially large inline-image/history payloads; a live hosted
    # row's prompt is projected too, because its documents are held by text, not by a reference.
    # The prompt comes back as bytes: a stored payload keeps a lone surrogate as a JSON escape, which
    # json_extract decodes to bytes that are not UTF-8, so a TEXT column would fail the whole read.
    rows = conn.execute("""SELECT status, request_id, json_extract(payload_json,
            '$.attachments_v1.media', '$.native_text_v1.media', '$.api_turn_v1.media'),
            CASE WHEN status!='terminal' AND request_id LIKE 'hosted:%'
                 THEN CAST(json_extract(payload_json, '$.text') AS BLOB) END
            FROM session_admissions WHERE """ + HELD_MEDIA_WHERE).fetchall()
    held = set()
    for status, request_id, encoded, prompt in rows:
        check_prune_budget()
        attachments, native, api = json.loads(encoded)
        text = None if prompt is None else bytes(prompt).decode('utf-8', 'surrogatepass')
        # API images remain canonical history context after the turn completes.
        references = list(api or ())
        if status != 'terminal':
            references.extend(attachments or ())
            references.extend(native or ())
            references.extend(hosted_document_references(request_id, {'text': text}, media_root))
        held.update(reference['path'] for reference in references)
    return held


def _mention_scope(conn, references, media_root):
    """The sessions whose transcripts can name these bytes: every session an admission naming one
    of their digests targeted (any status), with its whole ``parent_session_id`` family. A note
    reaches a transcript through the admitting turn's prompt, and rows are copied only along that
    family (compression continuations, branches, delegates). Bounded by those conversations,
    never the whole store; ``sweep_settled_media`` bounds anything else at 24 hours anyway."""
    digests = {reference['sha256'] for reference in references}
    owners = set()
    for target, request_id, encoded, text in conn.execute("""SELECT target_session_id, request_id,
            json_extract(payload_json, '$.attachments_v1.media', '$.native_text_v1.media', '$.api_turn_v1.media'),
            CASE WHEN request_id LIKE 'hosted:%' THEN CAST(json_extract(payload_json, '$.text') AS BLOB) END
            FROM session_admissions"""):
        named = [reference for group in json.loads(encoded) for reference in group or ()]
        prompt = None if text is None else bytes(text).decode('utf-8', 'surrogatepass')
        named += hosted_document_references(request_id, {'text': prompt}, media_root)
        if any(isinstance(reference, dict) and reference.get('sha256') in digests for reference in named):
            owners.add(target)
    if not owners:
        return []
    return [row[0] for row in conn.execute("""WITH RECURSIVE
            up(id) AS (SELECT value FROM json_each(?) UNION
                       SELECT s.parent_session_id FROM sessions s JOIN up ON s.id = up.id
                       WHERE s.parent_session_id IS NOT NULL),
            family(id) AS (SELECT id FROM up UNION
                           SELECT s.id FROM sessions s JOIN family ON s.parent_session_id = family.id)
            SELECT id FROM family""", (json.dumps(sorted(owners)),))]


def _history_mentions(conn, references, after_id=0, *, sessions=None):
    """Candidate paths a transcript row (id > after_id) mentions raw or JSON-escaped, in ONE messages
    pass. With ``sessions`` (``_mention_scope``) only those sessions' rows are read, through the
    session index: a store-wide pass took 13 minutes on an 86 GB store. Rows are prefiltered in SQL
    on the literal text before each candidate's digest directory, so only rows that could name a
    candidate reach Python's exact substring test."""
    # Matched by the content-addressed tail ``<sha256>/<name>`` with either separator, so every
    # spelling a note can carry (the host path, a sandbox backend's ``to_agent_visible_cache_path``)
    # counts as a mention.
    needles = {}
    for reference in references:
        check_prune_budget()
        raw = reference['path']
        for tail in (reference['sha256'] + sep + Path(raw).name for sep in ('/', '\\')):
            needles[tail] = needles[json.dumps(tail)[1:-1]] = raw
    prefixes = sorted({reference['sha256'] for reference in references})
    # The digests are ONE bound JSON array, never one ``instr`` term each: the statement's size
    # must not grow with the candidate count (SQLite's expression-depth limit fails at ~1000 terms).
    query = 'WITH digests(value) AS MATERIALIZED (SELECT value FROM json_each(?)) SELECT content FROM messages '
    params = [json.dumps(prefixes)]
    if sessions is not None:
        if not sessions:
            return set()
        query += 'INDEXED BY idx_messages_session_id WHERE session_id IN (SELECT value FROM json_each(?)) AND '
        params.append(json.dumps(sessions))
    else:
        query += 'WHERE '
    query += 'EXISTS (SELECT 1 FROM digests WHERE instr(content, digests.value))'
    if after_id:
        query += ' AND id>?'
        params.append(after_id)
    mentioned = set()
    for (content,) in conn.execute(query, params):
        check_prune_budget()
        text = content.decode('utf-8', 'replace') if isinstance(content, bytes) else str(content)
        mentioned.update(raw for needle, raw in needles.items() if needle in text)
    return mentioned


def history_mentions(holder, references, *, admitted_root=None):
    """``(watermark, mentioned)``: the highest ``messages.id`` and the mentioned paths, from one read snapshot.
    ``admitted_root`` (the media root): the references belong to admissions still on record, so only their
    conversations are read (``_mention_scope``), never every transcript row."""
    with holder._read_ctx() as conn, prune_sql(conn):
        conn.execute('BEGIN')  # one snapshot: the id watermark and the scan agree
        try:
            last_id = conn.execute('SELECT coalesce(max(id), 0) FROM messages').fetchone()[0]
            scope = {'sessions': _mention_scope(conn, references, admitted_root)} if admitted_root is not None else {}
            seen = _history_mentions(conn, references, **scope)
        finally:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
    return last_id, seen


def unheld_media(holder, references, *, after_id, retain_history, media_root):
    """``(candidates, held)`` under the writer: a new admission cannot commit while the held set is computed."""
    def collect(conn):
        held = _held_media_paths(conn, media_root)
        if retain_history:
            held |= _history_mentions(conn, references, after_id=after_id)
        return [reference for reference in references if reference['path'] not in held], held
    return holder._execute_write(collect)


# Each settled admission's attachment and native media, one list per row.
def settled_media(holder):
    with holder._read_ctx() as conn:
        rows = conn.execute("""SELECT json_extract(payload_json, '$.attachments_v1.media', '$.native_text_v1.media')
            FROM session_admissions WHERE status='terminal' AND (json_type(payload_json, '$.attachments_v1.media')
            IS NOT NULL OR json_type(payload_json, '$.native_text_v1.media') IS NOT NULL)""").fetchall()
    media = []
    for (encoded,) in rows:
        attachments, native = json.loads(encoded)
        media.append((attachments or []) + (native or []))
    return media


# Records the references as durable retirement candidates, read back by ``retired_candidates``.
def record_retired_media(holder, references):
    from ..conversation._store.media import retire_media
    # No request id names a hosted prompt, so the media root is never read.
    holder._execute_write(lambda conn: retire_media(conn, {'attachments_v1': {'media': list(references)}}, media_root=None))


def retired_candidates(holder, kind):
    from ..conversation._store.media import PREFIX, SPILLOVER_PREFIX
    with holder._read_ctx() as conn:
        # Primary-key range, not LIKE: the common no-candidate case costs one index probe.
        rows = conn.execute('SELECT key,value FROM state_meta WHERE key>=? AND key<?',
                            prefix_range(PREFIX if kind == 'media' else SPILLOVER_PREFIX)).fetchall()
    return [(key, json.loads(raw)) for key, raw in rows]


def drop_retired_candidates(holder, keys):
    done = [(key,) for key in keys]
    holder._execute_write(lambda conn: conn.executemany('DELETE FROM state_meta WHERE key=?', done))
