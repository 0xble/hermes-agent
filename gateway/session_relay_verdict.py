"""Versioned, read-only verdict on whether an accepted session-relay wake ever reached a claim.

Each admission written by a release that carries ``session_admissions_claim_marker`` starts with
``claim_state='unclaimed'``. The marker triggers (``hermes_state_common.DEFERRED_INDEX_SQL``) move it
to ``'claimed'`` in the same statement as any status change other than queued -> cancelled, so a
claim that a requeue later hands back (generation reset to NULL) still reads claimed. A claim of one
copy of a wake also marks every sibling copy (both lanes, any conversation, retired suffixes).
Nothing moves a marker back. An admission with no marker (written by an older release, imported,
or retired before the marker existed) reads ``unknown``, never ``unrun``.

``unrun`` means: this exact admission and every copy of its wake, live or retired, still hold the
marker and are terminal, so none of them was ever claimed and none can be. It changes nothing that
can run; ``consume_unrun`` only makes the verdict single-use for competing resubmitters.
"""
import json
import uuid

VERDICT_VERSION = 1

UNRUN = 'unrun'          # proven never claimed, every copy settled without a claim
CLAIMED = 'claimed'      # this admission or a copy of its wake was claimed at least once
PENDING = 'pending'      # a copy is still queued and may yet run
CONSUMED = 'consumed'    # a resubmitter already took this unrun verdict
UNKNOWN = 'unknown'      # no proof either way (missing, mismatched, unversioned or retired evidence)

_MARKER_TRIGGERS = ('session_admissions_claim_marker', 'session_admissions_claim_marker_copies',
                    'session_admissions_claim_marker_guard')
# The two lanes' identity prefixes, as the copy trigger matches them.
_LANE_SQL = "substr(request_id, 1, 15) IN ('[\"relay-topic\",', '[\"plugin\",\"sess')"


def _result(verdict, reason=None, *, admission_id=None):
    return {'version': VERDICT_VERSION, 'verdict': verdict, 'reason': reason, 'admission_id': admission_id}


def _wake(request_id):
    """``(correlation_id)`` of a session-relay wake identity on either lane, suffixed or not, else None."""
    if not isinstance(request_id, str):
        return None
    base = request_id.split(']~', 1)[0] + ']' if ']~' in request_id else request_id
    try:
        identity = json.loads(base)
    except ValueError:
        return None
    if not isinstance(identity, list) or not identity:
        return None
    if len(identity) == 3 and identity[0] == 'relay-topic':
        return identity[2]
    if len(identity) == 4 and identity[:2] == ['plugin', 'session-relay']:
        return identity[3]
    return None


def _versioned(conn):
    names = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND name IN (?,?,?)", _MARKER_TRIGGERS)}
    return names == set(_MARKER_TRIGGERS)


def _copies(conn, principal_id, correlation_id):
    """Every copy of the wake, live and retired: ``(admission_id, status, outcome, claim_state, is_tombstone)``.
    A retired copy without a ``claim_state`` key predates the marker and reads as None."""
    from hermes_state_terminal import ADMISSION_PREFIX
    copies = []
    for admission_id, request_id, status, outcome, claim_state in conn.execute(
            f"SELECT admission_id, request_id, status, outcome, claim_state FROM session_admissions "
            f"WHERE principal_id=? AND {_LANE_SQL}", (principal_id,)):
        if _wake(request_id) == correlation_id:
            copies.append((admission_id, status, outcome, claim_state, False))
    for key, value in conn.execute(
            "SELECT key, value FROM state_meta WHERE key GLOB ? AND json_valid(value) "
            "AND json_extract(value, '$.principal_id')=?", (ADMISSION_PREFIX + '*', principal_id)):
        row = json.loads(value)
        if _wake(row.get('request_id')) == correlation_id:
            copies.append((row.get('admission_id'), row.get('status'), row.get('outcome'),
                           row.get('claim_state'), key))
    return copies


def _judge(conn, *, admission_id, session_key, correlation_id, content, expected_session_id=None):
    """The verdict and the copies it was read from (only for ``unrun``)."""
    from hermes_state_terminal import terminal_admission
    if not all(isinstance(v, str) and v for v in (admission_id, session_key, correlation_id)) \
            or not isinstance(content, str):
        return _result(UNKNOWN, 'invalid_params', admission_id=admission_id), ()
    if not _versioned(conn):
        return _result(UNKNOWN, 'unversioned_store', admission_id=admission_id), ()
    principal_id = 'automation:' + session_key
    live = conn.execute("SELECT principal_id, request_id, payload_json, lineage_json, target_session_id, claim_state "
                        "FROM session_admissions WHERE admission_id=?", (admission_id,)).fetchone()
    if live is None:
        retired = terminal_admission(conn, admission_id)
        if retired is None:
            return _result(UNKNOWN, 'not_found', admission_id=admission_id), ()
        # A retired receipt keeps the digest, not the text: the exact content cannot be bound.
        return _result(UNKNOWN, 'retired', admission_id=admission_id), ()
    row_principal, request_id, payload_json, lineage_json, target, claim_state = tuple(live)
    if row_principal != principal_id or _wake(request_id) != correlation_id:
        return _result(UNKNOWN, 'identity_mismatch', admission_id=admission_id), ()
    if json.loads(payload_json).get('text') != content:
        return _result(UNKNOWN, 'content_mismatch', admission_id=admission_id), ()
    if expected_session_id is not None and expected_session_id != target \
            and expected_session_id not in json.loads(lineage_json):
        return _result(UNKNOWN, 'session_mismatch', admission_id=admission_id), ()
    copies = _copies(conn, principal_id, correlation_id)
    states = [copy[3] for copy in copies]
    if claim_state == CLAIMED or CLAIMED in states:
        return _result(CLAIMED, None if claim_state == CLAIMED else 'copy_claimed', admission_id=admission_id), ()
    if any(isinstance(s, str) and s.startswith('consumed:') for s in states):
        return _result(CONSUMED, admission_id=admission_id), ()
    if any(s != 'unclaimed' for s in states):
        return _result(UNKNOWN, 'unmarked_copy', admission_id=admission_id), ()
    if any(copy[1] != 'terminal' for copy in copies):
        return _result(PENDING, admission_id=admission_id), ()
    if any(copy[2] != 'cancelled' for copy in copies):
        return _result(UNKNOWN, 'contradictory', admission_id=admission_id), ()  # the triggers forbid this
    return _result(UNRUN, admission_id=admission_id), copies


def admission_verdict(conn, *, admission_id, session_key, correlation_id, content, expected_session_id=None):
    """Read-only verdict for the exact accepted pin ``admission_id`` (see the module docstring).
    *conn* is any connection to the profile's ``state.db``; nothing is written."""
    return _judge(conn, admission_id=admission_id, session_key=session_key, correlation_id=correlation_id,
                  content=content, expected_session_id=expected_session_id)[0]


def consume_unrun(conn, **kwargs):
    """In one write transaction: take an ``unrun`` verdict for good. Every copy's marker becomes
    ``consumed:<token>``, so a competing resubmitter reads ``consumed`` and only one wins. Any other
    verdict is returned unchanged and nothing is written. The caller owns the transaction."""
    from hermes_state_terminal import ADMISSION_PREFIX
    verdict, copies = _judge(conn, **kwargs)
    if verdict['verdict'] != UNRUN:
        return verdict
    token = 'consumed:' + uuid.uuid4().hex
    for admission_id, _status, _outcome, _state, tombstone in copies:
        if tombstone:
            conn.execute("UPDATE state_meta SET value=json_set(value, '$.claim_state', ?) WHERE key=?",
                         (token, tombstone))
        else:
            changed = conn.execute("UPDATE session_admissions SET claim_state=? WHERE admission_id=? "
                                   "AND claim_state='unclaimed'", (token, admission_id)).rowcount
            if changed != 1:
                raise RuntimeError('claim marker changed inside the consuming transaction')
    return {**verdict, 'verdict': CONSUMED, 'token': token}


def read_verdict(db_path, **kwargs):
    """``admission_verdict`` over a fresh read-only connection to *db_path*."""
    import sqlite3
    from contextlib import closing
    from hermes_state_holders import read_only_db_uri
    with closing(sqlite3.connect(read_only_db_uri(db_path), uri=True, timeout=5.0)) as conn:
        return admission_verdict(conn, **kwargs)


def take_verdict(db_path, **kwargs):
    """``consume_unrun`` in its own ``BEGIN IMMEDIATE`` transaction on *db_path*."""
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            result = consume_unrun(conn, **kwargs)
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        conn.execute('COMMIT')
        return result
