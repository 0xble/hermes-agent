"""Private terminal-only tombstone queries; never reconstruct executable history.

The authenticated edge supplies the original principal/target/request and frozen
payload. A retired target permits only that exact digest, never fresh admission.
Worker receipt reads additionally require the original private adoption proof.
"""
import hmac
import json
import time

from hermes_state_runtime import ADMITTED_REQUEST_CONFLICT, RuntimeStoreError, _epoch, _json, _row, _secret_digest, _text, admission_fingerprint

RESULT_PREFIX = 'gateway.admission.result.v1.'
ADMISSION_PREFIX = 'gateway.terminal_admission.v1.'
IDENTITY_PREFIX = 'gateway.terminal_identity.v1.'
WORKER_PREFIX = 'gateway.terminal_worker.v1.'


# Stored-row budget. The transcript is replay context, not the reply: exact retry, recovery and the
# API read final_response, usage and persisted_turn, so a runaway tool payload is shed, not stored.
# The API chain path also replays the stored transcript, so the cap only shortens payloads and never
# splits a tool call from its result.
MESSAGE_CONTENT_CAP = 32 * 1024
TOOL_CONTENT_FLOOR = 4 * 1024
RESULT_ROW_CAP = 256 * 1024
_TRUNCATED = '...[truncated]'


def _cut(text, keep):
    # Read at most keep + 1 code points even for a multi-MB payload.
    prefix = text[:keep + 1].encode('utf-8')
    if len(prefix) <= keep:
        return text
    return prefix[:keep - len(_TRUNCATED)].decode('utf-8', errors='ignore') + _TRUNCATED


def cap_result(result, *, content_cap=MESSAGE_CONTENT_CAP, roles=None, reasoning_cap=MESSAGE_CONTENT_CAP):
    """Shorten every over-long message ``content`` (only roles in *roles* when given) and the
    ``last_reasoning`` string of a ``{'result': ..., 'usage': ...}`` row, including results already
    marked as a turn suffix. No message is removed, so every tool call keeps its result.

    compact_result skips its suffix trim whenever ``_messages_are_turn_suffix`` is set, and it sets
    that flag itself, so a cap behind that check would never run. This one always runs.
    """
    value = result.get('result')
    if not isinstance(value, dict):
        return result
    changes = {}
    reasoning = value.get('last_reasoning')
    if isinstance(reasoning, str):
        changes['last_reasoning'] = _cut(reasoning, reasoning_cap)
    messages = value.get('messages')
    if isinstance(messages, list):
        capped, changed = [], False
        for message in messages:
            content = message.get('content') if isinstance(message, dict) else None
            if (isinstance(content, str) and (roles is None or message.get('role') in roles)
                    and (short := _cut(content, content_cap)) != content):
                message = dict(message, content=short)
                changed = True
            capped.append(message)
        if changed:
            changes['messages'] = capped
    return dict(result, result=dict(value, **changes)) if changes else result


def _row_bytes(value, stored_at):
    return len(_json({**value, 'stored_at': stored_at}).encode('utf-8'))


def stored_result(result, *, user_message, stored_at):
    """The row a terminal admission stores: compacted, capped and stamped with its write time.

    Keep the exact final reply in its canonical field. Shed oversized transcript payloads,
    then whole call groups, retaining the leading summary of a compressed transcript.
    """
    compact = compact_result(result, user_message=user_message)
    # Encode the reply reference before shortening message strings so a long final answer
    # doesn't turn into a separate truncated message in chained Responses history.
    value = cap_result(encode_result(compact))
    if _row_bytes(value, stored_at) <= RESULT_ROW_CAP:
        return {**value, 'stored_at': stored_at}
    compact = cap_result(compact, content_cap=TOOL_CONTENT_FLOOR, roles={'tool'})
    value = encode_result(compact)
    if _row_bytes(value, stored_at) <= RESULT_ROW_CAP or not isinstance(compact.get('result'), dict):
        return {**value, 'stored_at': stored_at}
    return _bound_transcript(compact, stored_at)


def _bound_transcript(compact, stored_at):
    inner = compact['result']
    # The Responses chain can rebuild the user message from the request. Shed its optional
    # decorated copy before dropping tool-call groups. Keep the summary for compressed turns.
    inner = dict(inner)
    inner.pop('_turn_user_row', None)
    messages = list(inner.get('messages') or [])
    prefix = []
    if inner.get('_compressed'):
        for msg in messages:
            if not isinstance(msg, dict) or msg.get('role') not in ('system', 'user'):
                break
            prefix.append(msg)
        messages = messages[len(prefix):]
    value = encode_result(dict(compact, result=inner))
    dropped = 0
    while messages and _row_bytes(value, stored_at) > RESULT_ROW_CAP:
        cut = max(1, len(messages) // 2)
        while cut < len(messages) and isinstance(messages[cut], dict) and messages[cut].get('role') == 'tool':
            cut += 1
        messages, dropped = messages[cut:], dropped + cut
        inner = dict(inner, messages=prefix + messages, _messages_dropped=dropped)
        value = encode_result(dict(compact, result=inner))
    if _row_bytes(value, stored_at) > RESULT_ROW_CAP:
        value = _retry_outcome(compact, inner, prefix)
    return {**value, 'stored_at': stored_at}


def _retry_outcome(compact, inner, prefix):
    # Last resort: only the exact reply, status, accounting and a small compressed summary.
    summary = [{'role': m['role'], 'content': _cut(m['content'], TOOL_CONTENT_FLOOR)}
               for m in prefix[:2] if isinstance(m.get('content'), str)]
    minimal = {k: v for k, v in inner.items() if k in ('final_response', 'persisted_turn')
               or isinstance(v, (bool, int, float)) or v is None}
    for k in ('error', 'error_code', 'failure_reason', 'failure_kind'):
        if isinstance(inner.get(k), str):
            minimal[k] = _cut(inner[k], TOOL_CONTENT_FLOOR)
    minimal['messages'] = summary
    return {'result': minimal, 'usage': compact.get('usage', {})}


# Secondary expiry entries use the existing state_meta key index. Only new writes enqueue;
# neither a schema migration nor a scan of historical result values is necessary.
RESULT_AGE_PREFIX = 'gateway.admission.result_age.v1.'


def result_age_key(stored_at, admission_id):
    return f'{RESULT_AGE_PREFIX}{int(stored_at):016d}:{admission_id}'


def write_result(conn, admission_id, result, *, user_message):
    stamp = time.time()
    value = stored_result(result, user_message=user_message, stored_at=stamp)
    conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                 (RESULT_PREFIX + admission_id, _json(value)))
    conn.execute("INSERT OR IGNORE INTO state_meta(key,value) VALUES(?, 'null')",
                 (result_age_key(stamp, admission_id),))


def compact_result(result, *, user_message=None):
    """Retain replay/accounting and current-turn API output, never cumulative history."""
    result = dict(result)
    value = result.get('result')
    if not isinstance(value, dict):
        return result
    value = dict(value)
    # The tool schema list rides every turn result for in-process transcript logging; it is the
    # same session-wide copy each turn (tens of KB, more with MCP) and no stored-result reader uses it.
    value.pop('tools', None)
    messages = value.get('messages')
    if isinstance(messages, list):
        # Agent results include all previous turns. APIs only project this turn's
        # assistant/tool suffix; previous_response_id stores its own history. Compression
        # is the exception: its replacement snapshot is the only immutable record of the
        # rewritten prefix for this turn. A later live transcript may include a successor.
        if not value.get('_compressed') and not value.get('_messages_are_turn_suffix'):
            from agent.turn_context import reanchor_current_turn_user_idx
            anchor = value.get('current_turn_user_idx')
            if not (type(anchor) is int and 0 <= anchor < len(messages)
                    and isinstance(messages[anchor], dict) and messages[anchor].get('role') == 'user'):
                anchor = reanchor_current_turn_user_idx(messages, user_message)
            value['messages'] = messages[anchor + 1:]
            if anchor >= 0 and isinstance(messages[anchor], dict) and messages[anchor].get('api_content'):
                # The user row as the model saw it (memory prefetch, plugin context): a chained
                # Responses turn replays it instead of a row rebuilt from the raw request text.
                value['_turn_user_row'] = {k: messages[anchor][k] for k in ('role', 'content', 'api_content')}
            # Recovery/verification nudges are later user-role rows within this same turn.
            # Consumers must not infer a new boundary from them after the real anchor is gone.
            value['_messages_are_turn_suffix'] = True
            value.pop('current_turn_user_idx', None)
    result['result'] = value
    return result


# Top-level row key only ``encode_result`` writes. The row's top level is built by the gateway
# (``result``/``usage``), never by the agent or a message, so message fields can't collide with it.
_STORED = '_stored'


def encode_result(result):
    """The stored row keeps the reply once. When the turn's closing assistant message carries
    exactly ``final_response``, its ``content`` is stored as null and the row gets
    ``_stored: {v: 1, reply_ref: <that message's index>}``. Retirement drops ``messages`` and
    keeps ``final_response``, so a deleted session's exact retry still has its reply. A result
    that already has ``_stored`` is stored whole with that value escaped as ``{v: 1, raw: ...}``."""
    if not isinstance(result, dict):
        return result
    if _STORED in result:
        return {**result, _STORED: {'v': 1, 'raw': result[_STORED]}}
    value = result.get('result')
    if not isinstance(value, dict) or not isinstance(value.get('messages'), list):
        return result
    reply, messages = value.get('final_response'), list(value['messages'])
    last = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], dict)
                 and messages[i].get('role') == 'assistant'), None)
    if not (isinstance(reply, str) and reply and last is not None and messages[last].get('content') == reply):
        return result
    messages[last] = {**messages[last], 'content': None}
    return {**result, 'result': {**value, 'messages': messages}, _STORED: {'v': 1, 'reply_ref': last}}


def load_result(text):
    """Decode a stored result row. Only a row carrying ``encode_result``'s exact envelope is
    decoded (to the dict it encoded, key order included); every other row, including all rows
    written before it, is returned as stored."""
    # Decodes in place: safe only because each call parses its own copy. A cache in front of this
    # must hand out copies, never the decoded dict itself.
    result = json.loads(text)
    if not isinstance(result, dict) or not isinstance(envelope := result.get(_STORED), dict):
        return result
    if envelope.keys() == {'v', 'raw'} and type(envelope['v']) is int and envelope['v'] == 1:
        result[_STORED] = envelope['raw']
        return result
    value, ref = result.get('result'), envelope.get('reply_ref')
    messages = value.get('messages') if isinstance(value, dict) else None
    if not (envelope.keys() == {'v', 'reply_ref'} and type(envelope['v']) is int and envelope['v'] == 1
            and type(ref) is int and isinstance(messages, list) and 0 <= ref < len(messages)
            and isinstance(value.get('final_response'), str) and isinstance(messages[ref], dict)
            and messages[ref].get('role') == 'assistant' and messages[ref].get('content', 0) is None):
        return result
    messages[ref] = {k: value['final_response'] if k == 'content' else v for k, v in messages[ref].items()}
    del result[_STORED]
    return result


def identity_key(principal_id, session_id, request_id):
    return IDENTITY_PREFIX + admission_fingerprint(canonical_target=session_id,
        payload={'principal': principal_id, 'request': request_id})


def terminal_api_admissions(conn, request_id):
    """Retired API admissions that carried *request_id*: a deleted session's tombstones, kept for
    the exact-retry horizon, still spend its Idempotency-Key for every other target."""
    return [json.loads(row[0]) for row in conn.execute(
        "SELECT value FROM state_meta WHERE key GLOB ? "
        "AND json_extract(value, '$.principal_id')='api' AND json_extract(value, '$.request_id')=?",
        (ADMISSION_PREFIX + '*', request_id))]


def terminal_admission(conn, admission_id):
    saved = conn.execute('SELECT value FROM state_meta WHERE key=?',
                         (ADMISSION_PREFIX + admission_id,)).fetchone()
    return json.loads(saved[0]) if saved else None


def retry_terminal_admission(db, *, epoch, principal_id, session_id, request_id, payload, intent='queue'):
    """None means a live target; a retired miss/conflict is a definitive refusal.

    This is a read-only identity lookup, not authorization to attach, restore a
    route, or write. HTTP authentication/grant checks must precede this query.
    """
    for value in (principal_id, session_id, request_id):
        _text(value)
    digest = admission_fingerprint(canonical_target=session_id,
        payload={'input': json.loads(_json(payload)), 'intent': intent})
    with db._read_ctx() as conn:
        _epoch(conn, epoch)
        from hermes_state_mutation_retirement import RETIRED_PREFIX
        if not conn.execute('SELECT 1 FROM state_meta WHERE key=?', (RETIRED_PREFIX + session_id,)).fetchone():
            return None
        saved = conn.execute('SELECT value FROM state_meta WHERE key=?',
                             (identity_key(principal_id, session_id, request_id),)).fetchone()
        if saved is None:
            raise RuntimeStoreError('not_found')
        row = terminal_admission(conn, json.loads(saved[0]))
        if row['payload_digest'] != digest:
            raise RuntimeStoreError('admission_conflict', **ADMITTED_REQUEST_CONFLICT)
        return _row(row)


def terminal_worker_receipt(db, *, execution_id, session_id, generation, sequence,
                            adoption_secret, payload_digest):
    """Exact retired producer evidence; possession never reactivates the worker."""
    proof = _secret_digest(adoption_secret)
    with db._read_ctx() as conn:
        saved = conn.execute('SELECT value FROM state_meta WHERE key=?',
                             (WORKER_PREFIX + execution_id,)).fetchone()
        if saved is None:
            raise RuntimeStoreError('not_found')
        worker = json.loads(saved[0])
        if worker['session_id'] != session_id or not hmac.compare_digest(worker['adoption_digest'], proof):
            raise RuntimeStoreError('permission_denied')
        if type(generation) is not int or generation != worker['generation']:
            raise RuntimeStoreError('stale_generation')
        receipt = next((r for r in worker['receipts'] if r['sequence'] == sequence), None)
        if receipt is None:
            raise RuntimeStoreError('stale_generation')
        if receipt['payload_digest'] != payload_digest:
            raise RuntimeStoreError('admission_conflict')
        if receipt['result_json'] is None:
            raise RuntimeStoreError('stale_generation')
        return json.loads(receipt['result_json'])
