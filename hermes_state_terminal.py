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
    # Tool output can carry lone surrogates (surrogateescape reads); measuring must not raise and
    # abort settlement, so they encode as '?'. Only the kept prefix is decoded back.
    prefix = text[:keep + 1].encode('utf-8', errors='replace')
    if len(prefix) <= keep:
        # A short string is whole here. Return the replacement-encoded copy so the stored row stays
        # strictly UTF-8 serializable; it equals the input unless a lone surrogate was present.
        return prefix.decode('utf-8')
    if keep <= len(_TRUNCATED):
        # No room for even the marker: the text is omitted rather than overrunning the budget.
        return ''
    return prefix[:keep - len(_TRUNCATED)].decode('utf-8', errors='ignore') + _TRUNCATED


def _cut_content(message, keep):
    """Shorten one message's string content. A compaction summary merged into a tail row sits
    after the row's old content, so shortening keeps the summary tail and trims the old content.
    A summary leading the row (summary, end marker, live ask) keeps the marker and a bounded share
    of the ask, so the current request can still be split from the handoff."""
    from agent.context_compressor import (_MERGED_SUMMARY_DELIMITER, _SUMMARY_END_MARKER,
                                          is_compaction_summary_message)
    content = message['content']
    whole = _cut(content, keep)
    if whole == content or not is_compaction_summary_message(message):
        return whole
    at = content.find(_MERGED_SUMMARY_DELIMITER)
    if at > 0:
        tail = _cut(content[at:], keep // 2)
        return _cut(content[:at], keep - len(tail.encode('utf-8'))) + tail
    end = content.find(_SUMMARY_END_MARKER)
    room = keep - len(_SUMMARY_END_MARKER.encode('utf-8'))
    if at >= 0 or end < 0 or room <= 0:
        return whole
    after = end + len(_SUMMARY_END_MARKER)
    ask = _cut(content[after:], room // 2)
    return _cut(content[:end], room - len(ask.encode('utf-8'))) + _SUMMARY_END_MARKER + ask


def _cut_parts(message, keep):
    """Shorten the text parts of one message's list content to a shared *keep*-byte budget.
    Media parts are left to the row cap. A compaction summary's handoff part is budgeted first,
    so the handoff survives a long live ask or prior content in sibling parts."""
    from agent.context_compressor import (_MERGED_SUMMARY_DELIMITER, _SUMMARY_END_MARKER, _part_text,
                                          _with_part_text, is_compaction_summary_message)
    content = message['content']
    texts = [(i, t) for i, p in enumerate(content) if isinstance(t := _part_text(p), str)]
    if sum(len(t.encode('utf-8', errors='replace')) for _, t in texts) <= keep:
        # Within budget: only a lone surrogate changes, so the row stays UTF-8 serializable.
        clean = {i: _cut(t, keep) for i, t in texts}
        if all(clean[i] == t for i, t in texts):
            return content
        return [_with_part_text(p, clean[i]) if i in clean else p for i, p in enumerate(content)]
    summary = is_compaction_summary_message(message)
    def handoff(text):
        return summary and (_MERGED_SUMMARY_DELIMITER in text or _SUMMARY_END_MARKER in text)
    handoffs = [it for it in texts if handoff(it[1])]
    others = [it for it in texts if not handoff(it[1])]
    # Sibling parts can carry the live ask after a leading summary: reserve them a bounded share.
    reserve = min(sum(len(t.encode('utf-8', errors='replace')) for _, t in others), keep // 2) if handoffs else 0
    parts, budget = list(content), keep - reserve
    for group, cut in ((handoffs, lambda t, b: _cut_content({**message, 'content': t}, b)), (others, _cut)):
        for i, text in group:
            # Each cut fits the remaining budget, marker included, so the parts never overrun it.
            short = cut(text, budget)
            parts[i] = _with_part_text(parts[i], short)
            budget -= len(short.encode('utf-8'))
        budget += reserve
        reserve = 0
    return parts


def cap_result(result, *, content_cap=MESSAGE_CONTENT_CAP, roles=None, reasoning_cap=MESSAGE_CONTENT_CAP):
    """Shorten every over-long message ``content``, string or the text parts of a list (only roles
    in *roles* when given), and the
    ``last_reasoning`` string of a ``{'result': ..., 'usage': ...}`` row, including results already
    marked as a turn suffix. Oversized call arguments are replaced by a marker, never the call. The
    closing assistant message that carries ``final_response`` is never shortened: encode_result
    stores it once by reference, so the exact reply survives in chained Responses history.

    compact_result skips its suffix trim whenever ``_messages_are_turn_suffix`` is set, and it sets
    that flag itself, so a cap behind that check would never run. This one always runs.
    """
    value = result.get('result')
    if not isinstance(value, dict):
        return result
    changes = {}
    row = value.get('_turn_user_row')
    if roles is None and isinstance(row, dict) and len(json.dumps(row, ensure_ascii=False).encode(
            'utf-8', errors='replace')) > content_cap:
        # An oversized decorated user row is optional: the Responses chain rebuilds the user turn
        # from the request text, so the row is shed rather than stored past the message budget.
        changes['_turn_user_row'] = None
    reasoning = value.get('last_reasoning')
    if isinstance(reasoning, str):
        changes['last_reasoning'] = _cut(reasoning, reasoning_cap)
    messages = value.get('messages')
    if isinstance(messages, list):
        reply = _reply_index(value)
        capped, changed = [], False
        for index, message in enumerate(messages):
            content = message.get('content') if isinstance(message, dict) else None
            in_scope = roles is None or (isinstance(message, dict) and message.get('role') in roles)
            if index == reply or not in_scope:
                short = content
            elif isinstance(content, str):
                short = _cut_content(message, content_cap)
            elif isinstance(content, list):
                short = _cut_parts(message, content_cap)
            else:
                short = content
            if short is not content and short != content:
                # Model prep swaps api_content back in on replay, so a sidecar left beside
                # rewritten content would resend what the cut removed.
                message = {k: v for k, v in message.items() if k != 'api_content'}
                message['content'] = short
                changed = True
            elif index != reply and in_scope and isinstance(message, dict) and _over(message.get('api_content'), content_cap):
                # An oversized sidecar is optional (replay falls back to content), so it is shed
                # even when the visible content is short.
                message = {k: v for k, v in message.items() if k != 'api_content'}
                changed = True
            if in_scope and isinstance(message, dict):
                bounded = _replay_row(message, _reply_texts(value) if index == reply else (), content_cap)
                changed |= bounded is not message
                message = bounded
            capped.append(message)
        if changed:
            changes['messages'] = capped
    if not changes:
        return result
    value = dict(value, **changes)
    if '_turn_user_row' in changes:
        del value['_turn_user_row']
    return dict(result, result=value)


def _over(value, cap):
    return isinstance(value, str) and len(value[:cap + 1].encode('utf-8', errors='replace')) > cap


def _reply_texts(value):
    """The closing reply as stored: ``final_response`` and, when gateway media repair appended
    MEDIA tags to it, the model's own text that prefixes it (``_model_final_response``)."""
    reply = value.get('final_response')
    if not (isinstance(reply, str) and reply):
        return ()
    model = value.get('_model_final_response')
    if isinstance(model, str) and model and model != reply and reply.startswith(model):
        return (reply, model)
    return (reply,)


def _reply_index(value):
    """Index of the closing assistant message whose content or promoted ``api_content`` is the
    reply (``final_response`` or the model text it decorates)."""
    texts, messages = _reply_texts(value), value.get('messages')
    if not (texts and isinstance(messages, list)):
        return None
    last = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], dict)
                 and messages[i].get('role') == 'assistant'), None)
    if last is None:
        return None
    return last if messages[last].get('content') in texts or messages[last].get('api_content') in texts else None


def _size(value):
    return len(_json(value).encode('utf-8', errors='replace'))


def _live_media_row(messages, index, images):
    """``(handoff, live)`` of the user row at *index* when its live view carries exactly the
    admitted *images*, else None."""
    from agent.context_compressor import split_user_originated_turn
    if not (type(index) is int and 0 <= index < len(messages) and _role(messages[index]) == 'user'):
        return None
    handoff, live = split_user_originated_turn(messages[index])
    # Execution decorates the admitted parts (restore_api_images adds attachment hints and, for an
    # image-only request, a question), so the row is matched on the admitted images themselves.
    return (handoff, live) if live and _image_parts(live.get('content')) == images else None


def _reference_live_media(result, user_message):
    """Compressed history replaces the request. Keep its position, not another inline upload.

    Every size is anchored: a small image row would otherwise lose its pixels to the bounded text
    of the last resort. The validated ``current_turn_user_idx`` wins, else the newest user row
    carrying the admitted images, so an identical historical upload is never the one replaced."""
    value = result.get('result')
    if not (isinstance(value, dict) and value.get('_compressed') and isinstance(user_message, list)
            and isinstance(messages := value.get('messages'), list)):
        return result
    images = _image_parts(user_message)
    if not images:
        return result
    index = value.get('current_turn_user_idx')
    split = _live_media_row(messages, index, images)
    if split is None:
        index = next((i for i in range(len(messages) - 1, -1, -1)
                      if _live_media_row(messages, i, images) is not None), -1)
        if index < 0:
            return result
        split = _live_media_row(messages, index, images)
    handoff = split[0]
    anchor = {'role': 'user', 'content': '[admitted input]', '_admitted_input': True}
    replacement = [handoff, anchor] if handoff else [anchor]
    return dict(result, result=dict(value, messages=messages[:index] + replacement + messages[index + 1:]))


def _without_turn_index(result):
    """The media anchor has used ``current_turn_user_idx``. Capping can split or shed rows, so a
    stored index could name the wrong row; readers reanchor on content instead."""
    value = result.get('result')
    if isinstance(value, dict) and 'current_turn_user_idx' in value:
        return dict(result, result={k: v for k, v in value.items() if k != 'current_turn_user_idx'})
    return result


def _image_parts(content):
    if not isinstance(content, list):
        return []
    return [part for part in content if isinstance(part, dict) and part.get('type') == 'image_url']


def _replay_row(message, texts, cap):
    """Budget the serialized replay row excluding the closing reply text, which is never cut."""
    refs = {k: v for k, v in message.items() if k in ('content', 'api_content') and texts and v in texts}
    measured = {**message, **dict.fromkeys(refs)}
    if _size(measured) <= cap:
        return message
    # Keep protocol structure and output identity: every call keeps its id and name, and a
    # reasoning row keeps a short stub, so the Responses output rebuilt from this row lists the
    # same items the live stream announced. Arguments are never sliced into invalid JSON.
    row = {k: v for k, v in measured.items() if k in _REPLAY_KEYS}
    if stub := _reasoning_stub(message.get('reasoning')):
        row['reasoning'] = stub
    content = row.get('content')
    if isinstance(content, list):
        from agent.context_compressor import _part_text
        row['content'] = [part for part in content if isinstance(_part_text(part), str)]
        if not row['content']:
            row['content'] = '[media omitted]'
    if isinstance(row.get('tool_calls'), list) and _size({**row, 'content': ''}) > cap:
        row['tool_calls'] = [_call_stub(call) for call in row['tool_calls']]
    budget = cap
    while _size(row) > cap and budget:
        budget //= 2
        if isinstance(row.get('content'), list):
            row['content'] = _cut_parts(row, budget)
        elif isinstance(row.get('content'), str):
            row['content'] = _cut_content(row, budget)
        else:
            break
    return {**row, **refs}


_REPLAY_KEYS = ('role', 'content', 'tool_calls', 'tool_call_id', '_compressed_summary', '_admitted_input',
                'display_kind')
REASONING_STUB = 256
_OMITTED_ARGUMENTS = '{"_omitted": true}'
_OMITTED_OUTPUT = '[output omitted]'


def _reasoning_stub(reasoning, keep=REASONING_STUB):
    if not (isinstance(reasoning, str) and reasoning.strip()):
        return None
    return _cut(reasoning, keep) or '[reasoning omitted]'


def _call_stub(call):
    """The call's identity (id, type, function name) with its arguments replaced by a marker."""
    if not isinstance(call, dict):
        return call
    function = call.get('function')
    if not isinstance(function, dict) or len(str(function.get('arguments', ''))) <= REASONING_STUB:
        return call
    return {**call, 'function': {**function, 'arguments': _OMITTED_ARGUMENTS}}


def _identity_row(message):
    """Whether *message* yields a Responses output item: a call, a call result or reasoning."""
    return (_role(message) == 'tool'
            or (_role(message) == 'assistant' and (message.get('tool_calls') or _reasoning_stub(message.get('reasoning')))))


def _skeleton_row(message, text_cap):
    """The output identity of one of this turn's rows, every payload omitted. A compaction
    summary it carries keeps its bounded text."""
    from agent.context_compressor import is_compaction_summary_message
    summary = _bounded_text(message, text_cap) if is_compaction_summary_message(message) else None
    if _role(message) == 'tool':
        row = {'role': 'tool', 'tool_call_id': message.get('tool_call_id'), 'content': summary or _OMITTED_OUTPUT}
    else:
        row = {'role': 'assistant', 'content': summary or ''}
        if message.get('tool_calls'):
            row['tool_calls'] = [{**c, 'function': {**c['function'], 'arguments': _OMITTED_ARGUMENTS}}
                                 if isinstance(c, dict) and isinstance(c.get('function'), dict) else c
                                 for c in message['tool_calls']]
        if stub := _reasoning_stub(message.get('reasoning'), min(REASONING_STUB, text_cap)):
            row['reasoning'] = stub
    if summary:
        row['_compressed_summary'] = True
    return row


def _row_bytes(value, stored_at):
    return len(_json({**value, 'stored_at': stored_at}).encode('utf-8'))


def stored_result(result, *, user_message, stored_at):
    """The row a terminal admission stores: compacted, capped and stamped with its write time.

    Keep the exact final reply in its canonical field. Shed oversized transcript payloads,
    then whole call groups, retaining the compaction summary of a compressed transcript.
    """
    compact = compact_result(result, user_message=user_message)
    compact = cap_result(_without_turn_index(_reference_live_media(compact, user_message)))
    value = encode_result(compact)
    if _row_bytes(value, stored_at) <= RESULT_ROW_CAP:
        return {**value, 'stored_at': stored_at}
    # Tighten tool output only, on top of the general cap already applied to every message.
    compact = cap_result(compact, content_cap=TOOL_CONTENT_FLOOR, roles={'tool'})
    value = encode_result(compact)
    if _row_bytes(value, stored_at) <= RESULT_ROW_CAP or not isinstance(compact.get('result'), dict):
        return {**value, 'stored_at': stored_at}
    return _bound_transcript(compact, stored_at, user_message)


def _role(message):
    return message.get('role') if isinstance(message, dict) else None


def _call_group(messages, index):
    """Indexes of the whole tool-call group containing *index*: the assistant row that made the
    calls and every tool result answering it. A row outside any group is its own group."""
    start = index
    while _role(messages[start]) == 'tool' and start > 0:
        start -= 1
    if not (_role(messages[start]) == 'assistant' and messages[start].get('tool_calls')):
        return {index}
    end = start + 1
    while end < len(messages) and _role(messages[end]) == 'tool':
        end += 1
    return set(range(start, end))


def _summary_rows(messages):
    """Indexes the row cap never drops from a compressed transcript: its leading system/user run
    and every compaction summary row. The compressor may place the summary as an assistant row
    after the protected head or merge it into a tail row of any role, so a summary carried by a
    call group pins that whole group."""
    from agent.context_compressor import is_compaction_summary_message
    pinned = set()
    for index, message in enumerate(messages):
        if _role(message) not in ('system', 'user'):
            break
        pinned.add(index)
    for index, message in enumerate(messages):
        if isinstance(message, dict) and is_compaction_summary_message(message):
            pinned |= _call_group(messages, index)
    return pinned


def _bound_transcript(compact, stored_at, user_message=None):
    inner = compact['result']
    # The Responses chain can rebuild the user message from the request. Shed its optional
    # decorated copy before dropping tool-call groups. Keep the summary for compressed turns.
    inner = dict(inner)
    inner.pop('_turn_user_row', None)
    messages = list(inner.get('messages') or [])
    pinned = _summary_rows(messages) if inner.get('_compressed') else set()
    start = 0
    if not inner.get('_messages_are_turn_suffix'):
        # A whole transcript keeps this turn's user row: the API reanchors the turn boundary on it,
        # and without it a pinned historical call group would read as this turn's output.
        from agent.turn_context import reanchor_current_turn_user_idx
        if (anchor := reanchor_current_turn_user_idx(messages, user_message)) >= 0:
            pinned, start = pinned | {anchor}, anchor + 1
    # The closing reply row stores its text by reference (content null), so keeping it is free and a
    # chained Responses turn still replays the answer the user received.
    reply = _reply_index(inner)
    if reply is not None:
        pinned = pinned | {reply}
    pinned.update(i for i, m in enumerate(messages) if _role(m) == 'user' and m.get('_admitted_input'))
    # This turn's calls, results and reasoning are output items the live stream already announced,
    # and the terminal Responses output is rebuilt from this row. Under pressure they keep their
    # identity with every payload omitted, never disappear.
    identity = {i for i in range(start, len(messages)) if i != reply and _identity_row(messages[i])}
    order = [i for i in range(len(messages)) if i not in pinned]
    rows = dict(enumerate(messages))
    value = encode_result(dict(compact, result=inner))
    dropped = 0
    while order and _row_bytes(value, stored_at) > RESULT_ROW_CAP:
        # Shed the oldest half of the unpinned rows, extended so no tool result outlives its call.
        cut = max(1, len(order) // 2)
        while cut < len(order) and isinstance(messages[order[cut]], dict) and messages[order[cut]].get('role') == 'tool':
            cut += 1
        for i in order[:cut]:
            if i in identity:
                rows[i] = _skeleton_row(messages[i], TOOL_CONTENT_FLOOR)
            else:
                del rows[i]
                dropped += 1
        order = order[cut:]
        inner = dict(inner, messages=[rows[i] for i in sorted(rows)],
                     **({'_messages_dropped': dropped} if dropped else {}))
        value = encode_result(dict(compact, result=inner))
    if _row_bytes(value, stored_at) > RESULT_ROW_CAP:
        # A result row keeps its skeleton only beside its call: an orphan summary carrier becomes
        # an assistant handoff, as before.
        calls = {c.get('id') for i in identity if _role(messages[i]) == 'assistant'
                 for c in messages[i].get('tool_calls') or () if isinstance(c, dict)}
        kept = [(i, messages[i], i in identity and (_role(messages[i]) != 'tool'
                                                   or messages[i].get('tool_call_id') in calls))
                for i in sorted((pinned | identity) - {reply})]
        reply_row = messages[reply] if reply is not None else None
        # Shrink the optional handoff rows and reasoning together until the row fits, then drop
        # them. When the recovery fields and reply alone exceed the cap, shedding them gains
        # nothing, so they keep their bound. Output identities are kept like the reply.
        bare = encode_result(_retry_outcome(compact, inner, [], reply_row, len(messages), 0))
        text_cap = TOOL_CONTENT_FLOOR
        while True:
            value = encode_result(_retry_outcome(compact, inner, kept, reply_row, len(messages), text_cap))
            if (text_cap == 0 or _row_bytes(bare, stored_at) > RESULT_ROW_CAP
                    or _row_bytes(value, stored_at) <= RESULT_ROW_CAP):
                break
            text_cap = text_cap // 2 if text_cap >= 128 else 0
        if _row_bytes(value, stored_at) > RESULT_ROW_CAP and _row_bytes(bare, stored_at) <= RESULT_ROW_CAP:
            # Thousands of calls in one turn: even their skeletons overrun the row. The reply and
            # recovery fields win; the terminal output then lists only the answer.
            value = bare
    return {**value, 'stored_at': stored_at}


def _bounded_text(message, keep=TOOL_CONTENT_FLOOR):
    """Text-only, bounded content of a pinned row. A multimodal carrier sheds its media: a
    compaction summary keeps just its handoff text, any other row its visible text."""
    from agent.context_compressor import _handoff_only_content, is_compaction_summary_message
    from agent.message_content import flatten_message_text
    content = message.get('content')
    if isinstance(content, list):
        if is_compaction_summary_message(message):
            content = _handoff_only_content(content)
        return _cut(flatten_message_text(content).strip(), keep)
    return _cut_content(message, keep) if isinstance(content, str) else None


def _closing_row(message, texts):
    content, api = message.get('content'), message.get('api_content')
    if api in texts and content not in texts:
        row = {'role': 'assistant', 'content': '', 'api_content': api}
    else:
        row = {'role': 'assistant', 'content': content if content in texts else texts[0]}
    # The reasoning item announced before the answer keeps its place in the rebuilt output.
    if stub := _reasoning_stub(message.get('reasoning')):
        row['reasoning'] = stub
    return row


def _retry_outcome(compact, inner, summary_rows, reply_row, total, text_cap=TOOL_CONTENT_FLOOR):
    """Last resort: every field except the transcript, which recovery and unknown-resolution read
    (cron_result, interrupt_message, error...), plus each compaction summary and the reasoning
    shortened to *text_cap* bytes (dropped at 0)."""
    from agent.context_compressor import is_compaction_summary_message, split_user_originated_turn
    summary = []
    for _, m, skeleton in summary_rows:
        if not isinstance(m, dict):
            continue
        if skeleton:
            summary.append(_skeleton_row(m, text_cap))
            continue
        if not (text_cap or (_role(m) == 'user' and m.get('_admitted_input'))):
            continue
        rows = [m]
        if m.get('role') == 'user' and is_compaction_summary_message(m):
            # A user carrier can hold the live ask beside the handoff. Keep both, as the compressor
            # splits them, so the turn boundary and the request survive the projection.
            rows = [r for r in split_user_originated_turn(m) if r is not None]
        # A tool-role row that carries a summary keeps its text as an assistant row: its calls are gone.
        summary += [r if r.get('_admitted_input') else {'role': 'assistant' if r['role'] == 'tool' else r['role'], 'content': text,
                    **({'_compressed_summary': True} if r.get('_compressed_summary') else {})}
                    for r in rows
                    if (r.get('role') in ('user', 'assistant', 'system')
                        or (r.get('role') == 'tool' and is_compaction_summary_message(r)))
                    and (r.get('_admitted_input') or (text := _bounded_text(r, text_cap)))]
    minimal = {k: v for k, v in inner.items() if k != 'messages'}
    if isinstance(minimal.get('last_reasoning'), str):
        if short := _cut(minimal['last_reasoning'], text_cap):
            minimal['last_reasoning'] = short
        else:
            del minimal['last_reasoning']
    minimal['_messages_dropped'] = max(0, total - len(summary) - (reply_row is not None))
    # The closing reply keeps role, content and a short reasoning stub: encode_result stores the
    # content by reference, while full reasoning and provider replay sidecars would defeat the budget.
    reply = [_closing_row(reply_row, _reply_texts(inner))] if reply_row is not None else []
    minimal['messages'] = summary + reply
    # Keep sibling top-level fields (session_usage...) that settlement recovery republishes.
    return {**{k: v for k, v in compact.items() if k != 'result'}, 'result': minimal}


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


_REPLY_COPIES = ('delivery_text', '_model_final_response')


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
    # A gateway turn result repeats the answer as delivery_text and _model_final_response. Readers
    # fall back to final_response when either is absent, so an equal copy is not stored.
    reply = value.get('final_response')
    for key in _REPLY_COPIES:
        if key in value and value[key] == reply:
            del value[key]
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


def _lf(text):
    return text.replace('\r\n', '\n').replace('\r', '\n')


# Release step 2 of the stored-result references. The base reader decodes only ``reply_ref``; a
# release rolled back by pointer cannot read ``api_ref``, ``cron_ref``, ``document_ref`` or
# ``model_len``. This release ships their decoder and keeps writing the base-readable form.
# Flip it once every retained release carries ``model_len`` in ``load_result``.
REFERENCE_WRITES = False


def encode_result(result, *, references=None):
    """The stored row keeps the reply once. When the turn's closing assistant message carries
    exactly ``final_response``, its ``content`` is stored as null and the envelope gets
    ``reply_ref: <that message's index>``, which every release decodes.

    With *references* (default ``REFERENCE_WRITES``) the row also references a promoted
    ``api_content`` (``api_ref``), a cron settlement's ``cron_result[2]`` equal to
    ``final_response`` (``cron_ref: true``), the raw or LF-normalized archive body inside
    ``cron_result[1]`` (``document_ref``), and the model text that MEDIA tags decorate
    (``model_len``: ``_model_final_response`` and the closing row's reply fields are the first
    ``model_len`` characters of ``final_response``).

    Retirement drops ``messages`` and keeps ``final_response``, so a deleted session's exact retry
    still has its reply. A result that already has ``_stored`` is stored whole with that value
    escaped as ``{v: 1, raw: ...}``."""
    if not isinstance(result, dict):
        return result
    if _STORED in result:
        return {**result, _STORED: {'v': 1, 'raw': result[_STORED]}}
    value = result.get('result')
    if not isinstance(value, dict):
        return result
    texts = _reply_texts(value)
    if not texts:
        return result
    refs = REFERENCE_WRITES if references is None else references
    reply = texts[0]
    model = texts[1] if refs and len(texts) > 1 else None
    changes, envelope = {}, {}
    if isinstance(value.get('messages'), list):
        last = _reply_index(value)
        if last is not None:
            message = dict(value['messages'][last])
            target = reply if model is None else model
            fields = (('content', 'reply_ref'), ('api_content', 'api_ref')) if refs else (('content', 'reply_ref'),)
            for field, key in fields:
                if message.get(field) == target:
                    message[field], envelope[key] = None, last
            if envelope:
                messages = list(value['messages'])
                messages[last] = message
                changes['messages'] = messages
    if model is not None:
        changes['_model_final_response'], envelope['model_len'] = None, len(model)
    cron = value.get('cron_result')
    if refs and isinstance(cron, list) and len(cron) == 4 and cron[2] == reply:
        changes['cron_result'], envelope['cron_ref'] = [cron[0], cron[1], None, cron[3]], True
        # Script archives contain raw stdout. Model archives normalize line endings.
        if isinstance(cron[1], str):
            for mode, body in (('raw', reply), ('lf', _lf(reply))):
                prefix, match, suffix = cron[1].rpartition(body)
                if match:
                    changes['cron_result'][1] = [prefix, suffix]
                    envelope['document_ref'] = mode
                    break
    if not envelope:
        return result
    return {**result, 'result': {**value, **changes}, _STORED: {'v': 1, **envelope}}


_ENVELOPE_KEYS = frozenset({'reply_ref', 'api_ref', 'cron_ref', 'document_ref', 'model_len'})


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
    value = result.get('result')
    keys = envelope.keys() - {'v'}
    if not (keys and keys <= _ENVELOPE_KEYS and type(envelope.get('v')) is int and envelope['v'] == 1
            and isinstance(value, dict) and isinstance(reply := value.get('final_response'), str)):
        return result
    target = reply
    if 'model_len' in keys:
        size = envelope['model_len']
        if not (type(size) is int and 0 < size < len(reply) and '_model_final_response' in value
                and value['_model_final_response'] is None):
            return result
        target = reply[:size]
    messages, cron = value.get('messages'), value.get('cron_result')
    fields = {'reply_ref': 'content', 'api_ref': 'api_content'}
    for key in keys & fields.keys():
        ref = envelope[key]
        if not (type(ref) is int and isinstance(messages, list) and 0 <= ref < len(messages)
                and isinstance(messages[ref], dict) and messages[ref].get('role') == 'assistant'
                and messages[ref].get(fields[key], 0) is None):
            return result
    if 'cron_ref' in keys and not (envelope['cron_ref'] is True and isinstance(cron, list)
                                   and len(cron) == 4 and cron[2] is None):
        return result
    if 'document_ref' in keys:
        mode = envelope['document_ref']
        if not ('cron_ref' in keys and mode in ('raw', 'lf') and isinstance(cron[1], list)
                and len(cron[1]) == 2 and all(isinstance(x, str) for x in cron[1])):
            return result
        cron[1] = cron[1][0] + (reply if mode == 'raw' else _lf(reply)) + cron[1][1]
    for key in keys & fields.keys():
        messages[envelope[key]][fields[key]] = target
    if 'cron_ref' in keys:
        cron[2] = reply
    if 'model_len' in keys:
        value['_model_final_response'] = target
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