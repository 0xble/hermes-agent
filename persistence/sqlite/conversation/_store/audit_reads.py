"""The transcript audit reads: one role's rows (``messages_by_role``) and the evidence lookups
(``find_messages_containing``, ``find_tool_results_for_call``), newest first, every row state."""

from __future__ import annotations

import json
import re
from typing import Any, Optional, Sequence

from hermes_state_deletion import visible_session_sql
from persistence.conversation.messages import CallResultMatch, ContentMatch, RoleRow
from persistence.core.identity import MessageId
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import _decode_content, _decode_display_metadata
from persistence.sqlite.conversation._store.sql_common import _placeholders

# Live and compaction-archived rows; rewound (/undo) and superseded rows carry active=0, compacted=0.
_CURRENT_CLAUSE = " AND (active = 1 OR compacted = 1)"


def role_rows_query(session_id: str, role: str, *, since: float = 0.0, until: float = 0.0, limit: int = 500,
                    current_only: bool = False, before_id: Optional[int] = None) -> tuple[str, list[Any]]:
    """The SQL and parameters of the read, for a caller that runs it on a connection it already holds."""
    upper = float(until or 0.0)
    before = int(before_id or 0)
    sql = ("SELECT id, content, timestamp, display_kind, _compressed_summary FROM messages "
           f"WHERE {visible_session_sql('session_id')} AND session_id = ? AND role = ? AND timestamp >= ?"
           f"{' AND timestamp < ?' if upper > 0 else ''}{' AND id < ?' if before > 0 else ''}"
           f"{_CURRENT_CLAUSE if current_only else ''} ORDER BY id DESC LIMIT ?")
    params: list[Any] = [session_id, role, float(since or 0.0)]
    if upper > 0:
        params.append(upper)
    if before > 0:
        params.append(before)
    params.append(max(int(limit), 1))
    return sql, params


def role_row(row: Any) -> RoleRow:
    """One fetched row of :func:`role_rows_query` as a ``RoleRow``."""
    return RoleRow(id=MessageId(int(row[0])), content=_decode_content(row[1]), timestamp=float(row[2] or 0.0),
                   display_kind=row[3], compressed_summary=bool(row[4]))


def messages_by_role(holder: StoreHolder, session_id: str, role: str, **options: Any) -> tuple[RoleRow, ...]:
    if not session_id:
        return ()
    sql, params = role_rows_query(session_id, role, **options)
    return tuple(role_row(row) for row in holder._read_all(sql, params))


def _tool_exclusion_sql(exclude_tools: Sequence[str], exclude_prefixes: Sequence[str]) -> tuple[str, list[Any]]:
    """SQL filter dropping rows whose ``tool_name`` is excluded; rows without a tool name are kept."""
    clause, params = "", []
    if exclude_tools:
        clause += f" AND COALESCE(tool_name, '') NOT IN ({_placeholders(list(exclude_tools))})"
        params += list(exclude_tools)
    for prefix in exclude_prefixes:
        clause += " AND substr(COALESCE(tool_name, ''), 1, ?) != ?"
        params += [len(prefix), prefix]
    return clause, params


def find_messages_containing(holder: StoreHolder, session_id: str, needle: str, *, role: str = "tool",
                             since: float = 0.0, limit: int = 1, exclude_tools: Sequence[str] = (),
                             exclude_prefixes: Sequence[str] = ()) -> tuple[ContentMatch, ...]:
    if not session_id or not needle:
        return ()
    excl, excl_params = _tool_exclusion_sql(exclude_tools, exclude_prefixes)
    rows = holder._read_all(
        f"""SELECT id, tool_call_id, tool_name, content, timestamp, display_kind, display_metadata FROM messages
            WHERE {visible_session_sql('session_id')} AND session_id = ? AND role = ? AND timestamp >= ?
            AND instr(content, ?) > 0{excl} ORDER BY id DESC LIMIT ?""",
        (session_id, role, float(since or 0.0), needle, *excl_params, max(int(limit), 1)))
    return tuple(ContentMatch(id=MessageId(int(row[0])), tool_call_id=row[1], tool_name=row[2],
                              content=_decode_content(row[3]), timestamp=float(row[4] or 0.0), display_kind=row[5],
                              display_metadata=_decode_display_metadata(row[6])) for row in rows)


def _decoded_argument_text(arguments: str) -> str:
    """String values of a call's JSON ``arguments``, newline-joined; ``""`` when not JSON."""
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        return ""
    out: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, str):
            out.append(value)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
    walk(parsed)
    return "\n".join(out)


def find_tool_results_for_call(holder: StoreHolder, session_id: str, needle: str, *, since: float = 0.0,
                               limit: int = 4, exclude_tools: Sequence[str] = (), exclude_prefixes: Sequence[str] = (),
                               scan_limit: int = 200) -> tuple[CallResultMatch, ...]:
    if not session_id or not needle:
        return ()
    limit = max(int(limit), 1)
    excluded, prefixes = set(exclude_tools), tuple(exclude_prefixes)
    # SQL prefilter on the longest run that serializes unchanged (ASCII, no quote/backslash/control).
    probe = max(re.split(r'["\\\x00-\x1f\x7f-\U0010ffff]', needle), key=len)
    if len(probe) < 4:
        return ()
    visible = visible_session_sql('session_id')
    calls = holder._read_all(
        f"""SELECT tool_calls FROM messages WHERE {visible} AND session_id = ? AND role = 'assistant'
            AND timestamp >= ? AND instr(tool_calls, ?) > 0 ORDER BY id DESC LIMIT ?""",
        (session_id, float(since or 0.0), probe, max(int(scan_limit), limit)))
    wanted: dict[str, str] = {}
    for (raw,) in calls:
        if len(wanted) >= limit:
            break
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        for call in parsed if isinstance(parsed, list) else []:
            fn = (call or {}).get("function") or {}
            name = str(fn.get("name") or "")
            if name in excluded or (prefixes and name.startswith(prefixes)):
                continue
            args = str(fn.get("arguments") or "")
            if call.get("id") and (needle in args or needle in _decoded_argument_text(args)):
                wanted[str(call["id"])] = args
    if not wanted:
        return ()
    excl, excl_params = _tool_exclusion_sql(exclude_tools, exclude_prefixes)
    rows = holder._read_all(
        f"""SELECT id, tool_call_id, tool_name, content, timestamp FROM messages
            WHERE {visible} AND session_id = ? AND role = 'tool' AND tool_call_id IN ({_placeholders(list(wanted))}){excl}
            ORDER BY id DESC LIMIT ?""",
        (session_id, *wanted, *excl_params, limit))
    return tuple(CallResultMatch(id=MessageId(int(row[0])), tool_call_id=row[1], tool_name=row[2],
                                 content=_decode_content(row[3]), timestamp=float(row[4] or 0.0),
                                 arguments=wanted.get(str(row[1]), "")) for row in rows)
