"""Trusted dispatcher claims enter the ordinary owner's durable admission queue."""
import asyncio
import contextlib
from contextlib import closing
from dataclasses import asdict, replace
import threading
import json
from pathlib import Path
import sqlite3

from persistence.core.errors import AuthorityRefusal


def build_kanban_policy(connection, params, config):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli.profiles import resolve_profile_env
    authority, actor = connection.authority, connection.actor
    if not connection.native_owner or 'session:create' not in actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    if actor.profile_id != authority.profile_id:
        raise AuthorityRefusal('profile_mismatch')
    if (set(params) not in ({'board', 'task_id', 'run_id', 'claim_lock'}, {'board', 'task_id', 'run_id', 'claim_lock', 'db'})
            or any(not isinstance(params[k], str) or not params[k] for k in ('board', 'task_id', 'claim_lock'))
            or type(params['run_id']) is not int):
        raise AuthorityRefusal('invalid_params')
    try:
        board = kb._require_slug(params['board'])
        path = Path(params['db']).resolve(strict=True) if 'db' in params else kb.kanban_db_path(board=board).resolve()
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            task = kb.get_task(conn, params['task_id'])
            run = conn.execute('SELECT * FROM task_runs WHERE id=?', (params['run_id'],)).fetchone()
            if (task is None or run is None or task.status != 'running' or run['status'] != 'running'
                    or task.current_run_id != params['run_id'] or run['task_id'] != task.id
                    or task.claim_lock != params['claim_lock'] or run['claim_lock'] != task.claim_lock):
                raise AuthorityRefusal('stale_kanban_claim')
            if not task.assignee or Path(resolve_profile_env(task.assignee)).resolve() != Path(authority.profile_id).resolve():
                raise AuthorityRefusal('profile_mismatch')
            bound = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='owner_admitted' ORDER BY id DESC LIMIT 1",
                                 (task.id, task.current_run_id)).fetchone()
            if bound and json.loads(bound[0])['request_id'] != 'kanban:' + json.dumps([board, task.id, task.current_run_id], separators=(',', ':')):
                raise AuthorityRefusal('stale_kanban_claim')
            context = kb.build_worker_context(conn, task.id)
            from hermes_cli import kanban_launch_check as klc
            # Only with the launch check on does a P0 or P1 card spend the proxy's reserve.
            card_level = (klc.level_for(klc.effective_priority(conn, task.id, task.priority))
                          if klc.enabled(config) else None)
            checkpoint = _prior_checkpoint(conn, task)
            skills = list(task.skills or ())
            if kb._retry_status_for_run(conn, task.id, task.current_run_id) == 'review':
                # Same rule as the dispatcher's review lane: the reviewer always loads kanban.review_skill.
                skills = list(dict.fromkeys([*skills, kbd.review_skill(config)]))
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise AuthorityRefusal('invalid_kanban_claim') from exc
    cwd = task.workspace_path
    from hermes_cli.kanban_mapping import MappingError, dispatch_mapping
    try:
        mapped, defaulted = dispatch_mapping(task.mapping, task.model_override, config)
    except MappingError as exc:
        _block_unresolved_alias(path, task, str(exc))
        raise AuthorityRefusal('invalid_kanban_claim', field='mapping', detail=str(exc)) from exc
    if defaulted:
        _log_default_mapping(path, task, mapped.name)
    # A raw model_override is the explicit escape hatch: it replaces the mapping's model (and drops its
    # chain, as any pin does); the mapping still supplies the effort unless the card sets its own.
    pin_model, pin_provider = task.model_override, task.provider_override
    if mapped is not None and not pin_model:
        pin_model, pin_provider = mapped.model, mapped.provider
    effort = task.reasoning_effort or (mapped.reasoning_effort if mapped is not None else None)
    mapping_chain = None
    if mapped is not None and not task.model_override and mapped.fallback_providers is not None:
        from hermes_cli.fallback_config import get_fallback_chain
        mapping_chain = get_fallback_chain({**config, 'fallback_providers': mapped.fallback_providers,
                                            'fallback_model': None})
    private = {}
    policy = kanban_launch_policy(task, cwd, config, private, path=path, pin=(pin_model, pin_provider, effort))
    if checkpoint is not None and checkpoint.get('uncertain'):
        # Never resume a tool whose external effect cannot be proved. Park for reconciliation.
        from hermes_cli.kanban_db_connect import connect_closing
        with connect_closing(path) as conn:
            kb.block_task(conn, task.id, kind='needs_input', expected_run_id=task.current_run_id,
                          reason=f"quota defer left an uncertain tool effect in session {checkpoint.get('session_id')}: "
                                 'reconcile it, then unblock')
        raise AuthorityRefusal('stale_kanban_claim', detail='uncertain_checkpoint_parked')
    quota = (checkpoint['quota_admission'] if checkpoint is not None
             and checkpoint.get('quota_admission') is not None
             else _admit_kanban(connection, params, board, task, policy, config, mapped=mapped))
    paced = quota['route'] if quota is not None else None
    if paced is not None and (paced['provider'], paced['model']) != (policy.provider, policy.model):
        # A replay can outlive config edits. Do not carry the old alias's endpoint, key or effort
        # onto the admitted provider when adopting the stored route.
        paced_fields = _paced_launch_fields(cwd, paced, task.reasoning_effort)
        private = {}
        policy = kanban_launch_policy(task, cwd, config, private, path=path, pin=(None, None, None),
                                      route={k: v for k, v in paced_fields.items() if k not in ('source', 'cwd')})
        if mapped is not None and not task.model_override:
            # The paced entry leads; the rest of the mapping's chain, first entry included, is its fallback.
            from agent import quota_routing as qr
            mapping_chain = qr.chain_for_route(mapped, config, str(policy.provider or '')).fallbacks(
                qr.route_for(paced['provider'], paced['model'], config) or qr.Route('', paced['provider'], paced['model'], qr.Lane.UNKNOWN))
    context = dict(params, workspace=cwd, branch=task.branch_name, tenant=task.tenant,
        profile=task.assignee, workspaces_root=str(kb.workspaces_root(board=board).resolve()),
        skills=skills, goal_mode=task.goal_mode, goal_max_turns=task.goal_max_turns,
        goal_text='\n\n'.join(p for p in (task.title, task.body) if p), context=context,
        max_runtime_seconds=task.max_runtime_seconds, accept_hooks=True,
        background_request_class=(isinstance(config.get('kanban'), dict)
                                  and config['kanban'].get('background_request_class') is True), card_level=card_level,
        **({'quota_admission': quota} if quota is not None else {}),
        **({'mapping': mapped.name} if mapped is not None else {}),
        **({'fallback_chain': mapping_chain} if mapping_chain is not None else {}),
        **({'resume_session_id': checkpoint['session_id'], 'quota_first_defer_at': checkpoint.get('first_defer_at')}
           if checkpoint is not None else {}))
    context['db'] = str(path)
    request = json.loads(policy.request_json)
    request.update(source='kanban', board=board, task_id=task.id, run_id=task.current_run_id)
    return replace(policy, source='kanban', platform='cli', toolsets=tuple(sorted(set(policy.toolsets) | {'kanban'})),
                   request_json=json.dumps(request, sort_keys=True), kanban_json=json.dumps(context)), private


def kanban_launch_policy(task, cwd, config, private=None, *, path=None, route=None, pin=None):
    """The launch policy a claimed card runs, its model resolved by ``task_model`` (shared with the
    dispatcher's pre-spawn refusal). Refuses ``invalid_params`` (field ``model``) only when nothing
    can name one, before a receipt or a worker exists. A card pinned to ``@<alias>`` runs the alias's
    live route; an alias the owner no longer defines blocks the card on its board ``path`` (when
    given) and refuses ``invalid_kanban_claim``. ``route`` (provider and model) is the quota
    admission's pick for an unpinned card and replaces the profile default. ``pin`` is the
    ``(model, provider, reasoning_effort)`` the card's mapping resolved to; absent, the card's own pin."""
    from gateway.session_policy import build_policy
    from hermes_cli.kanban_worker_preflight import missing_model_detail, task_model
    from hermes_cli.model_alias_runtime import ModelAliasError, card_launch_route
    private = {} if private is None else private
    try:
        launch, alias = card_launch_route(*(pin or (task.model_override, task.provider_override, task.reasoning_effort)), config)
    except ModelAliasError as exc:
        if path is not None:
            _block_unresolved_alias(path, task, str(exc))
        raise AuthorityRefusal('invalid_kanban_claim', field='model_override', detail=str(exc)) from exc
    policy = build_policy({'source': 'cli', 'cwd': cwd, **launch, **(route or {})}, config, private_secrets=private)
    if alias is not None and (alias.base_url or alias.api_key):
        policy = _pin_alias_credential(policy, private, (pin[0] if pin else task.model_override)[1:], config)
    if policy.model is None:
        model, unresolved = task_model(task, config)
        if unresolved:
            from hermes_constants import get_hermes_home
            raise AuthorityRefusal('invalid_params', field='model', detail=missing_model_detail(task.assignee, get_hermes_home()))
        policy = replace(policy, model=model)
    return policy


def _seed_from_checkpoint(store, source, target):
    """Copy the deferred run's live transcript, including completed tool results, into a new
    session exactly once. Existing restored content wins."""
    sqlite_store = store._bound_store()
    holder = sqlite_store.holder()
    from persistence.sqlite.conversation._store.messages import _clone_message_rows, _tail_rows_after_watermark

    def seed(conn):
        if conn.execute('SELECT 1 FROM messages WHERE session_id=? LIMIT 1', (target,)).fetchone():
            return
        ids, tools = _tail_rows_after_watermark(holder, conn,
            'SELECT id,tool_calls FROM messages WHERE session_id=? AND active=1 ORDER BY id', (source,))
        if ids:
            _clone_message_rows(holder, conn, ids, session_id=target)
            conn.execute('UPDATE sessions SET message_count=?,tool_call_count=? WHERE id=?',
                         (len(ids), tools, target))

    holder._execute_write(seed, session_ids=(target,), skip_result=None)


def _prior_checkpoint(conn, task):
    """Return the checkpoint from the immediately preceding card run, if any."""
    from agent.kanban_defer import CHECKPOINT_EVENT
    previous = conn.execute(
        'SELECT MAX(id) FROM task_runs WHERE task_id=? AND id<?', (task.id, task.current_run_id)).fetchone()[0]
    if previous is None:
        return None
    row = conn.execute(
        'SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind=? ORDER BY id DESC LIMIT 1',
        (task.id, previous, CHECKPOINT_EVENT)).fetchone()
    return json.loads(row[0]) if row else None


def _admit_kanban(connection, params, board, task, policy, config, *, mapped=None):
    """Session-start pace pick for this claim (agent/quota_pacing.py), keyed by ``(board, task_id, run_id)``:
    each dispatcher attempt is one logical execution and a retry of the same attempt replays its record.
    A card's model or provider override is an explicit pin. The pick runs among the card mapping's band."""
    from agent import quota_routing as qr
    if not qr.enabled(config) or task.model_override or task.provider_override:
        return None
    from persistence.authority.bindings import local_session_id
    request_id = 'kanban:' + json.dumps([board, task.id, params['run_id']], separators=(',', ':'))
    session_id = local_session_id(connection.authority.profile_id, connection.actor.subject, request_id)
    key = (board, task.id, str(params['run_id']))
    provider = str(policy.provider or '')
    chain = (qr.chain_for_route(mapped, config, provider) if mapped is not None
             else qr.single_chain(provider, str(policy.model or ''), config))
    work = qr.Work(qr.Surface.KANBAN, key, chain.name or 'kanban_worker', session_id, False, chain.routes, chain.band)
    admitted = qr.admit(work, config, getattr(connection.authority, 'persistence', None))
    try:
        qr.require_route(admitted)
    except qr.RouteRefused as exc:
        raise AuthorityRefusal('quota_route_refused', detail=str(exc)) from exc
    return qr.pin_payload(qr.agent_pin(admitted, config, key))


def _block_unresolved_alias(path, task, reason):
    """A card pinned to an alias its owner no longer defines cannot run as intended: block it for the
    operator instead of running another model or burning its retries."""
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli import kanban_db as kb
    with connect_closing(path) as conn:
        kb.block_task(conn, task.id, reason=f'model pin cannot run: {reason}', kind='needs_input',
                      expected_run_id=task.current_run_id)


def _log_default_mapping(path, task, name):
    """A card from before mappings were required runs on ``kanban.default_mapping``: record it on the
    card, once per card rather than once per attempt, so legacy dispatches stay visible without
    editing the card."""
    import logging
    from hermes_cli.kanban_db_connect import connect_closing, write_txn
    from hermes_cli import kanban_db as kb
    logging.getLogger(__name__).info('kanban %s has no mapping; dispatching on default mapping %s', task.id, name)
    with connect_closing(path) as conn, write_txn(conn):
        if conn.execute("SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'mapping_defaulted' LIMIT 1",
                        (task.id,)).fetchone() is None:
            kb._append_event(conn, task.id, 'mapping_defaulted', {'mapping': name}, run_id=task.current_run_id)


def _paced_launch_fields(cwd, route, card_effort):
    fields = {'source': 'cli', 'cwd': cwd, 'provider': route['provider'], 'model': route['model']}
    if effort := card_effort or route.get('reasoning_effort'):
        fields['reasoning'] = effort
    return fields


def _pin_alias_credential(policy, private, name, config):
    """An alias with its own endpoint or key owns the route's credential: the profile's key, key
    pointers and endpoint pins never pair with the alias's host. The alias's literal key rides the
    private config secrets at its own path (``api_key_from``, as a committed ``/model`` pick does);
    a ``key_env`` pointer is re-read each turn."""
    from gateway.session_route_identity import ROUTE_BOUND_KEYS
    frozen = json.loads(policy.config_json)
    model = frozen.setdefault('model', {})
    for key in set(ROUTE_BOUND_KEYS) - {'provider', 'base_url'}:
        model.pop(key, None)
        private.pop(('model', key), None)
    model_section = config.get('model')
    sections = ((('model_aliases',), config.get('model_aliases')),
                (('model', 'aliases'), model_section.get('aliases') if isinstance(model_section, dict) else None))
    # model_aliases wins over model.aliases, as in the alias loader.
    entry = next(((path, written, value) for path, entries in sections if isinstance(entries, dict)
                  for written, value in entries.items()
                  if str(written).strip().lower() == name and isinstance(value, dict)), None)
    if entry and entry[2].get('api_key'):
        source = (*entry[0], entry[1], 'api_key')
        private[source] = entry[2]['api_key']
        model.update(api_key=None, api_key_from=list(source))
    elif entry and entry[2].get('key_env'):
        model['key_env'] = str(entry[2]['key_env']).strip()
    return replace(policy, config_json=json.dumps(frozen))


def bind_run_worker_session(conn, run_id, session_id):
    """Record the admitted worker session on its run row, first writer wins.

    ``task_runs`` rows are created at claim time, before the owner has a session, so
    this is the only point the run can name the session that executed it. A retry of the
    same attempt re-enters with the same session id (the ``owner_admitted`` marker pins
    it), so an already-recorded session is left untouched.
    """
    conn.execute("UPDATE task_runs SET worker_session_id=? WHERE id=? "
                 "AND (worker_session_id IS NULL OR worker_session_id='')",
                 (session_id, run_id))


async def run_task(connection, params):
    if not connection.native_owner or 'session:create' not in connection.actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    from gateway.run import _load_gateway_config
    from gateway.session_local import create_local_session_async
    from gateway.session_contract import Submission
    from persistence.authority.bindings import local_session_id
    from gateway.session_persistence import authority_persistence
    from gateway.session_policy import restore_policy
    from gateway.session_runtime_workers import tracked_write
    from persistence_assembly import store_location
    authority = connection.authority
    store = authority_persistence(authority)
    # The dispatcher attempt is the durable request identity, including after the
    # task closes. Retry checks the saved claim, never reinterprets updated cards.
    request_id = 'kanban:' + json.dumps([params.get('board'), params.get('task_id'), params.get('run_id')], separators=(',', ':'))
    sid = local_session_id(authority.profile_id, connection.actor.subject, request_id)

    def saved_claim():
        return store.bindings.receipt(sid) if store.sessions.get(sid) is not None else None

    def lookup():
        return str((store_location(store.scope) or store.scope.profile_dir).resolve()), saved_claim()

    owner_db, saved = await tracked_write(authority, lookup)
    if saved is None:
        # Building context reads board history and can persist a quota decision. Keep that work
        # tracked off the loop. A retry may have committed a frozen policy while we waited.
        try:
            policy, private = await tracked_write(
                authority, lambda: build_kanban_policy(connection, params, _load_gateway_config()))
        except AuthorityRefusal:
            # The winner may already have closed the card. Only its validated receipt can
            # supersede the board refusal, exactly as for a retry after completion.
            saved = saved_claim()
            if saved is None:
                raise
        else:
            saved = saved_claim()
    if saved is not None:
        policy = restore_policy(saved.policy)
        context = json.loads(policy.kanban_json or '{}')
        if (not connection.native_owner or set(params) not in ({'board', 'task_id', 'run_id', 'claim_lock'}, {'board', 'task_id', 'run_id', 'claim_lock', 'db'})
                or any(params[k] != context.get(k) for k in params)):
            raise AuthorityRefusal('permission_denied')
        from gateway.session_local_recovery import restore_local_session_settled
        ref = await restore_local_session_settled(authority, sid)  # store lock: off the loop
    else:
        # The creation commit (state.db writer) and the store restore run off the loop.
        ref = await create_local_session_async(authority, connection.actor, {'request_id': request_id},
                                               trusted_policy=policy, trusted_secrets=private)
        resume_from = json.loads(policy.kanban_json or '{}').get('resume_session_id')
        if resume_from:
            await asyncio.to_thread(_seed_from_checkpoint, store, resume_from, ref.session_id)
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli import kanban_db as kb
    import os
    import psutil
    from hermes_cli.process_identity import worker_birth
    context = json.loads(policy.kanban_json)

    def admit_claim() -> bool:
        """Return whether the claim has closed and only an exact replay is permitted."""
        # The Kanban DB is the cross-profile dispatch bus (busy_timeout up to 120 s): the claim
        # check and its marker share one write transaction, off the owner loop.
        with connect_closing(Path(context['db'])) as conn, kb.write_txn(conn):
            # A disconnect can leave a marker without a submission. Only a committed
            # admission can replay after the card closes.
            marker = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='owner_admitted' ORDER BY id DESC LIMIT 1",
                                  (params['task_id'], params['run_id'])).fetchone()
            if marker and json.loads(marker[0])['session_id'] != ref.session_id:
                raise AuthorityRefusal('stale_kanban_claim')
            task = kb.get_task(conn, params['task_id'])
            if not (task and task.status == 'running' and task.current_run_id == params['run_id'] and task.claim_lock == params['claim_lock']):
                if marker:
                    return True
                raise AuthorityRefusal('stale_kanban_claim')
            if not marker:
                kb._append_event(conn, params['task_id'], 'owner_admitted',
                    {'db': owner_db, 'session_id': ref.session_id,
                     'request_id': request_id, 'pid': os.getpid(), 'birth': worker_birth(psutil.Process())},
                    run_id=params['run_id'])
            # The run row exists from claim time, before any session does; the admitted
            # session is the one the worker executes under, so the run names it from here.
            bind_run_worker_session(conn, params['run_id'], ref.session_id)
            return False
    replay_only = await tracked_write(authority, admit_claim)
    # Look up the submission after the board check. A concurrent retry may have completed
    # the card while we waited for the writer. Never hold the board lock across stores.
    committed = None
    if saved is not None or replay_only:
        committed = await tracked_write(authority, lambda: store.admissions.find(
            principal_id=connection.actor.subject, session_id=ref.session_id, request_id=request_id))
    if replay_only and committed is None:
        raise AuthorityRefusal('stale_kanban_claim')
    await connection.resume(ref, {})
    # Finite like the `chat -q` worker it replaced: nobody can answer an approval or clarify in a
    # card (approvals.single_query_mode applies). Never unattended: that is `-z`'s auto-approval.
    # A retry of an attempt admitted before cards were finite resubmits its committed payload,
    # so the store returns the original receipt instead of admission_conflict.
    payload: dict = {'text': f'work kanban task {params["task_id"]}'}
    if committed is None or 'finite' in committed.payload:
        payload['finite'] = True
    # The dispatcher's trusted producer marker (#134889 KB-8): nobody waits on a card attempt, so one
    # lost across an owner restart settles interrupted instead of pausing the card session. An
    # attempt main committed without it resubmits unmarked (same digest, original receipt).
    card = None
    if committed is None or 'kanban_card_v1' in committed.payload:
        card = {'board': context.get('board'), 'task_id': params['task_id'], 'run_id': params['run_id']}
    receipt = await authority.submit(connection.actor, Submission(request_id, ref, payload, 'queue'),
                                     _kanban_card=card)
    return {'session_id': ref.session_id, 'receipt': asdict(receipt)}


def bind_worker_context(frame):
    """Only the adopted private exec calls this, before tool discovery imports."""
    import os
    context = json.loads(frame['policy'].get('kanban_json') or 'null')
    if context is None:
        return
    if frame['policy']['source'] != 'kanban':
        raise ValueError('invalid_kanban_policy')
    env = {'HERMES_KANBAN_TASK': context['task_id'], 'HERMES_KANBAN_BOARD': context['board'],
        'HERMES_KANBAN_DB': context['db'], 'HERMES_KANBAN_RUN_ID': str(context['run_id']),
        'HERMES_KANBAN_CLAIM_LOCK': context['claim_lock'], 'HERMES_KANBAN_WORKSPACE': context['workspace'],
        'HERMES_KANBAN_WORKSPACES_ROOT': context['workspaces_root'], 'HERMES_PROFILE': context['profile'],
        'HERMES_SESSION_SOURCE': 'kanban'}
    for key, value in (('HERMES_KANBAN_BRANCH', context['branch']), ('HERMES_TENANT', context['tenant'])):
        if value:
            env[key] = value
    if context['goal_mode']:
        env['HERMES_KANBAN_GOAL_MODE'] = '1'
    from hermes_cli.kanban_db_dispatch import _worker_terminal_timeout_env
    for key in ('TERMINAL_TIMEOUT', 'TERMINAL_MAX_FOREGROUND_TIMEOUT'):
        value = _worker_terminal_timeout_env(context['max_runtime_seconds'], os.environ.get(key))
        if value:
            env[key] = value
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli import kanban_db as kb
    with connect_closing(Path(context['db'])) as conn:
        with kb.write_txn(conn):
            task = kb.get_task(conn, context['task_id'])
            if (task is None or task.status != 'running' or task.current_run_id != context['run_id']
                    or task.claim_lock != context['claim_lock']):
                raise AuthorityRefusal('stale_kanban_claim')
            # The dispatcher's spawned worker stays the run's pid (reclaim, timeout and operator
            # kills target it; ``_watch_submitter`` ties this interpreter's life to it). The bound
            # interpreter is recorded beside it so a sweep can tell when the attempt is truly gone.
            from hermes_cli.kanban_db_dispatch import UNVERIFIED_WORKER_FINGERPRINT, _process_fingerprint
            fingerprint = _process_fingerprint(os.getpid()) or UNVERIFIED_WORKER_FINGERPRINT
            kb._append_event(conn, task.id, 'worker_bound', {'pid': os.getpid(), 'claim_lock': context['claim_lock'],
                             'started_at': fingerprint}, run_id=context['run_id'])
            claimed = conn.execute("SELECT payload, created_at FROM task_events WHERE task_id=? AND run_id=? AND kind='claimed' ORDER BY id DESC LIMIT 1",
                                   (task.id, context['run_id'])).fetchone()
    # Heartbeats extend the claim by the TTL the dispatcher claimed it with (a spawned worker
    # inherited it from the dispatcher's environment); this daemon's own default is not that.
    expires = json.loads(claimed[0]).get('expires') if claimed else None
    if isinstance(expires, int) and claimed[1]:
        env['HERMES_KANBAN_CLAIM_TTL_SECONDS'] = str(max(1, expires - int(claimed[1])))
    _watch_submitter(Path(context['db']), context['run_id'])
    os.environ.update(env)
    os.chdir(context['workspace'])


_TURNS_DONE = threading.Event()
# Held while the watcher decides to exit and while the turn enters its result phase, so a watcher
# already past its wait cannot end the interpreter once the result is being written.
_RESULT_PHASE = threading.Lock()


def _watch_submitter(db, run_id):
    """The dispatcher's spawned worker is this attempt's handle: killing it (an operator, a
    timeout, an OOM kill) must end the attempt, as it did when the worker ran the agent itself.
    Exiting hard leaves no ``worker_result``, so the dead-worker sweep books this run's crash.
    The run row is re-read each tick: the dispatcher records the pid only after its spawn returns."""
    import os
    from hermes_cli.kanban_db_dispatch import _worker_alive

    def watch():
        with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            while not _TURNS_DONE.wait(1.0):
                try:
                    row = conn.execute('SELECT worker_pid, worker_started_at FROM task_runs WHERE id=?', (run_id,)).fetchone()
                except sqlite3.Error:
                    continue
                if row and row[0] and row[0] != os.getpid() and not _worker_alive(row[0], row[1]):
                    with _RESULT_PHASE:
                        if not _TURNS_DONE.is_set():
                            os._exit(1)
                    return
    threading.Thread(target=watch, name='kanban-submitter-watch', daemon=True).start()


def run_worker_turns(agent, frame, history, owner_stopped=lambda: False):
    """``owner_stopped``: whether the owner's own Stop control (its restart, shutdown or profile
    retirement) ended the turn, so a card's interrupted attempt is not charged to the card."""
    from gateway.session_managed_worker import worker_turn_scope
    from gateway.session_surface import arm_surface_turn
    with worker_turn_scope(frame):
        # The agent consumes explicit one-turn attributes, not the ContextVar: arm them exactly as
        # the in-process runner does (voice route marker + surface note on the user message).
        arm_surface_turn(agent)
        return _run_worker_turns(agent, frame, history, owner_stopped)


@contextlib.contextmanager
def _worker_workspace(frame):
    """A managed worker's chat turn in its session's workspace, as the in-process turn runner binds it
    (#140665): the session id as the terminal task id, the route as the session key (persistent Docker
    keys the workspace container from it) and the frozen cwd as the session's mount. Yields the task
    id, or None for a frame with no session scope (nothing is bound then)."""
    session_id = (frame.get('scope') or {}).get('session_id')
    if not session_id:
        yield None
        return
    from gateway.session_authorities import served_profile_name
    from gateway.session_context import clear_session_vars, set_session_vars
    from gateway.session_policy import bind_turn_workspace, restore_policy
    from session_keys import profile_from_session_key
    policy = restore_policy(frame['policy'])
    route = frame.get('route') or session_id
    # The profile its in-process turns bind, so persistent Docker keys the container they and the
    # session's side agents use (#140665): a served secondary's name, which its routes carry
    # (``agent:<name>:``); none for the launch home, whatever its name (``hermes -p beta gateway``
    # keys ``agent:main:``, and only the default profile runs the multiplexer).
    profile = served_profile_name(frame.get('home'))
    tokens = set_session_vars(session_key=route, session_id=session_id,
                              profile=profile if profile_from_session_key(route) == profile else '')
    try:
        bind_turn_workspace(policy, session_id)
        yield session_id
    finally:
        clear_session_vars(tokens)


def _run_worker_turns(agent, frame, history, owner_stopped=lambda: False):
    context = json.loads(frame['policy'].get('kanban_json') or 'null')
    if context is None:
        from gateway.session_display import worker_display_kwargs
        author = frame.get('turn_author')
        with _worker_workspace(frame) as task_id:
            return agent.run_conversation(frame['text'], conversation_history=history, **worker_display_kwargs(),
                                          **({'task_id': task_id} if task_id else {}),
                                          **({'turn_author': author} if author is not None else {}))
    from gateway.session_context import turn_origin_scope
    from hermes_cli.turn_exit import credential_failure_flags, turn_exit_code
    code, last_output, steer = 1, '', None
    storage_failure = False
    try:
        # Do not change proxy pacing until the operator opts in. Only a dispatcher admission is
        # the card's work; it supplies the origin for the whole run, including continuations.
        request = json.loads(frame['policy'].get('request_json') or '{}')
        enabled = context.get('background_request_class') is True and request.get('kanban_card_v1') is True
        # P0 and P1 cards may spend the proxy's reserve: their requests go out interactive.
        agent._kanban_card_level = context.get('card_level')
        with turn_origin_scope('kanban') if enabled else contextlib.nullcontext():
            result = _run_task_turns(agent, frame, history, context)
        code = turn_exit_code(result, kanban_worker=True)
        if code == 130 and owner_stopped():
            from hermes_cli.turn_exit import KANBAN_OWNER_STOP_EXIT_CODE
            code = KANBAN_OWNER_STOP_EXIT_CODE
        if isinstance(result, dict):
            # Redact before the tail cut: a cut through a PEM header or a token prefix
            # leaves a body the redactor no longer recognises.
            from hermes_cli import kanban_db as kb
            last_output = kb.redact_review_value(str(result.get('final_response') or ''))[-500:]
            if context.get('quota_admission') is not None:
                _record_checkpoint(context, agent, result, code)
            # A steer the closed claim kept from running (``_run_card_turn``) is named on the attempt's
            # own record as well as returned on the result; nothing runs it.
            steer = kb.redact_review_value(str(result.get('pending_steer') or '').strip()) or None
        return result
    except Exception as exc:
        # Capture the turn's exception before store.close() can mask a card failure.
        storage_failure = _is_terminal_storage_failure(exc)
        code = turn_exit_code(None, kanban_worker=True, **credential_failure_flags(exc))
        raise
    finally:
        _record_worker_result(context, code, last_output, steer, storage_failure=storage_failure)


def _is_terminal_storage_failure(exc):
    from agent.runtime_session_store import WorkerPersistenceError
    return type(exc) is WorkerPersistenceError and exc.args == ('storage_unavailable',)


def _record_checkpoint(context, agent, result, code):
    """Record the durable transcript checkpoint for a quota requeue.

    The next claim resumes completed tool results. An uncertain external effect parks the card
    instead of replaying it, while the first defer timestamp and admission remain stable."""
    import time
    from agent.kanban_defer import CHECKPOINT_EVENT, run_effects
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli import kanban_db as kb
    if code != kb.KANBAN_RATE_LIMIT_EXIT_CODE:
        return
    deferred = result.get('failure_reason') == 'quota_deferred'
    effects, uncertain = run_effects(result.get('messages'))
    if not deferred and effects == 0 and not uncertain:
        return
    with connect_closing(Path(context['db'])) as conn, kb.write_txn(conn):
        if not _bound_worker_matches(conn, context):
            return
        first = context.get('quota_first_defer_at') or (time.time() if deferred else None)
        kb._append_event(conn, context['task_id'], CHECKPOINT_EVENT,
                         {'session_id': agent.session_id, 'quota_admission': context['quota_admission'],
                          'first_defer_at': first, 'tool_effects': effects, 'uncertain': uncertain,
                          'reason': result.get('failure_reason'), 'defer': result.get('quota_defer')},
                         run_id=context['run_id'])


def record_start_failure(frame, exc):
    """The worker died before any turn ran (agent construction resolves credentials): book the
    one-shot CLI's credential exit (75 quota wall / 78 re-login / 1) instead of a bare crash."""
    context = json.loads(frame['policy'].get('kanban_json') or 'null')
    if context is None:
        return
    from hermes_cli.turn_exit import credential_failure_flags, turn_exit_code
    _record_worker_result(context, turn_exit_code(None, kanban_worker=True, **credential_failure_flags(exc)), '')


def _record_worker_result(context, code, last_output, pending_steer=None, *, storage_failure=False):
    with _RESULT_PHASE:
        _TURNS_DONE.set()
    import os
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli import kanban_db as kb
    with connect_closing(Path(context['db'])) as conn, kb.write_txn(conn):
        if _bound_worker_matches(conn, context):
            # Closing a run clears its claim/PID and replaces metadata; keep the
            # result in the immutable attempt event stream instead.
            kb._append_event(conn, context['task_id'], 'worker_result',
                {'pid': os.getpid(), 'claim_lock': context['claim_lock'], 'exit_code': code,
                 'last_output': last_output, **({'pending_steer': pending_steer} if pending_steer else {}),
                 **({'terminal_storage_failure': True} if storage_failure else {})},
                run_id=context['run_id'])


def record_worker_loss(policy, reason, *, pid=None, bound=False, restart=False, drain_stop=False):
    """Append a run-scoped ``worker_lost`` event for this attempt to the card's board.

    Dropped when the card has moved past the run (it says nothing about the current attempt).
    ``restart``: the owner lost the attempt by stopping or restarting, so the dispatcher re-queues
    it without charging the card (``kanban_owner_recovery.owner_restart_lost``); a loss already
    recorded for the run keeps its verdict. Never raises: the caller's own loss handling must not
    depend on the board write.
    """
    try:
        context = json.loads(policy.kanban_json or 'null')
        if not context:
            return
        from hermes_cli.kanban_db_connect import connect_closing
        from hermes_cli import kanban_db as kb
        run_id = int(context['run_id'])
        with connect_closing(Path(context['db'])) as conn, kb.write_txn(conn):
            row = conn.execute('SELECT status, current_run_id, claim_lock FROM tasks WHERE id=?',
                               (context['task_id'],)).fetchone()
            if row is None or tuple(row) != ('running', run_id, context['claim_lock']):
                return
            if restart and conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind='worker_lost'",
                                        (context['task_id'], run_id)).fetchone():
                return
            kb._append_event(conn, context['task_id'], 'worker_lost',
                             {'reason': str(reason)[:200], 'claim_lock': context['claim_lock'],
                              'run_id': run_id, 'pid': pid, 'bound': bool(bound),
                              **({'restart': True} if restart else {}),
                              **({'drain_stop': True} if drain_stop else {})},
                             run_id=run_id)
    except Exception:
        import logging
        logging.getLogger(__name__).exception('kanban worker_lost record failed')


def record_card_restart(store, session_id):
    """Boot recovery settled a card attempt this owner lost by restarting (its turn was still in
    flight): mark the run so the dispatcher re-queues it without charging the card. *store* is the
    profile's storage interface handle."""
    try:
        from gateway.session_policy import restore_policy
        policy = store.bindings.receipt(session_id).policy
    except Exception:
        import logging
        logging.getLogger(__name__).exception('kanban restart record failed')
        return
    record_worker_loss(restore_policy(dict(policy)), 'owner restarted', restart=True)


def _bound_worker_matches(conn, context, *, pid=None):
    import os
    row = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind='worker_bound' ORDER BY id DESC LIMIT 1",
        (context['task_id'], context['run_id'])).fetchone()
    bound = json.loads(row[0]) if row else {}
    return isinstance(bound, dict) and (bound.get('pid'), bound.get('claim_lock')) == (
        os.getpid() if pid is None else pid, context['claim_lock'])


def _bound_claim_is_live(context):
    """Retry proof for a managed worker: the frame's exact run/claim lease is live and unexpired,
    and THIS interpreter is the one ``bind_worker_context`` bound to it. The run's worker_pid is
    the dispatcher's spawned submitter here, so pid identity comes from ``worker_bound`` instead."""
    from agent.kanban_turn_recovery import worker_claim_is_live
    if not worker_claim_is_live(task_id=context['task_id'], db_path=context['db'], run_id=str(context['run_id']),
                                claim_lock=context['claim_lock'], verify_pid=False):
        return False
    try:
        with closing(sqlite3.connect(Path(context['db']).resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            return _bound_worker_matches(conn, context)
    except sqlite3.Error:
        return False


def worker_result(path, params, *, require_bound=False):
    """Read only the dispatcher's exact attempt; never infer success from admission settlement."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        row = conn.execute("SELECT payload FROM task_events WHERE run_id=? AND task_id=? AND kind='worker_result' ORDER BY id DESC LIMIT 1",
            (params['run_id'], params['task_id'])).fetchone()
        result = json.loads(row[0]) if row else {}
        if not isinstance(result, dict) or result.get('claim_lock') != params['claim_lock']:
            return {}
        if require_bound and (type(result.get('pid')) is not int or result['pid'] <= 0
                              or not _bound_worker_matches(conn, params, pid=result['pid'])):
            return {}
        return result


def worker_exit_code(path, params):
    return worker_result(path, params).get('exit_code', 1)


# Who wrote a card attempt's prompts: the dispatcher, never the operator, so memory providers do not
# file "work kanban task t_..." and the worker's progress notes as the human's own turns (#137406).
# Not a ``bot:<profile>`` id: a Bot Mode profile named ``kanban`` would share its memory key.
KANBAN_TURN_AUTHOR = {'id': 'kanban:dispatcher', 'name': 'Kanban dispatcher', 'is_bot': True}


def _stored_conversation(agent):
    """The agent's stored conversation: read through its storage interface handle when it holds one on
    its own store, else from its store (a managed worker's client store)."""
    from agent.agent_init_session import agent_interface
    store = agent_interface(agent)
    if store is None:
        return agent._session_db.get_messages_as_conversation(agent.session_id)
    return [message.as_openai_message() for message in store.messages.read_conversation(agent.session_id)]


def _admit_goal_loop(agent, context):
    """Goal-loop start under the card's mapping. The card is the loop's owner and was admitted at claim, so
    this replays that stored route and execution id instead of picking again, and resolving the mapping
    re-runs its lint (a mapping edited into a failing state blocks the loop)."""
    from agent import quota_routing as qr
    fence = getattr(agent, '_quota_fence', None)
    mapping = context.get('mapping')
    if fence is None or not mapping:
        return
    from hermes_cli.kanban_mapping import delegation_route, mapping_names
    owner = qr.GoalOwner(qr.Surface.KANBAN, (context['board'], context['task_id'], str(context['run_id'])),
                         agent.session_id, mapping, True)
    # An unmapped card on a profile without roles runs on the subagent route, which is not a mapping.
    subagent = delegation_route(fence.config) if not mapping_names(fence.config) else None
    chain = (qr.chain_for_route(subagent, fence.config) if subagent is not None and mapping == subagent.name
             else qr.chain_for_mapping(mapping, fence.config))
    qr.admit_goal_loop(owner, chain, fence.config, agent._session_db)


def _holds_steer(result):
    """True when *result* hands back a /steer; after ``_run_card_turn`` the claim closed under it."""
    return isinstance(result, dict) and bool(str(result.get('pending_steer') or '').strip())


def _run_card_turn(agent, context, prompt, history, **author):
    """One card turn, then each /steer it handed back (``pending_steer``) as the next turn on this
    task, as the person's literal text, while this frame's bound claim is live. Taken off the result
    before its turn runs, so a turn that raises never delivers it twice. With the claim gone the
    steer stays on the returned result: never run under an unprovable claim, never overwritten."""
    result = agent.run_conversation(prompt, conversation_history=history, **author)
    while _holds_steer(result):
        if not _bound_claim_is_live(context):
            return result
        steer = str(result.pop('pending_steer')).strip()
        result = agent.run_conversation(steer, conversation_history=result.get('messages') or _stored_conversation(agent))
    return result


def _run_task_turns(agent, frame, history, context):
    from agent.skill_commands import build_preloaded_skills_prompt
    skills, loaded, missing = build_preloaded_skills_prompt(context['skills'], task_id=agent.session_id)
    if missing and not loaded:
        raise ValueError('kanban_skills_unavailable')
    prompt = '\n\n'.join(p for p in (skills, context['context'], frame['text']) if p)
    if context.get('resume_session_id') and history:
        from agent.kanban_defer import RESUME_NOTE
        prompt = RESUME_NOTE
    result = _run_card_turn(agent, context, prompt, history, turn_author=KANBAN_TURN_AUTHOR)

    def recover(nudge):
        nonlocal result
        prior = result.get('messages') if isinstance(result, dict) else None
        result = _run_card_turn(agent, context, nudge, prior or _stored_conversation(agent),
                                turn_author=KANBAN_TURN_AUTHOR)
    # Same in-place retry as the one-shot CLI worker (agent/kanban_turn_recovery.py), but the
    # carrier is this frame's bound claim, never the owner process's environment.
    from agent.kanban_turn_recovery import recover_failed_kanban_turns
    # A held steer means the claim was not live: no recovery or goal turn may run under it, and
    # none may replace the result that carries the steer to the receipt and the worker record.
    recover_failed_kanban_turns(recover, lambda: None if _holds_steer(result) else result,
                                task_id=context['task_id'], claim_check=lambda: _bound_claim_is_live(context))
    from hermes_cli.turn_exit import turn_exit_code
    # Only a settled turn may continue the goal loop: an exhausted or denied recovery reaches
    # the honest exit path without re-entering the model under an unprovable claim.
    if _holds_steer(result) or not context['goal_mode'] or turn_exit_code(result, kanban_worker=True) != 0:
        return result
    from hermes_cli.goals import DEFAULT_MAX_TURNS, run_kanban_goal_loop
    _admit_goal_loop(agent, context)
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    def status():
        if _holds_steer(result):  # a goal turn's claim closed under its steer: stop before another turn
            return 'claim_closed'
        with connect_closing() as conn:
            return kb.goal_run_status(conn, context['task_id'], context['run_id'])
    def block(reason):
        with connect_closing() as conn:
            kb.block_task(conn, context['task_id'], reason=reason, expected_run_id=context['run_id'])
    storage_failures = []

    def turn(prompt):
        nonlocal result
        try:
            result = _run_card_turn(agent, context, prompt, _stored_conversation(agent), turn_author=KANBAN_TURN_AUTHOR)
        except Exception as exc:
            if _is_terminal_storage_failure(exc):
                storage_failures.append(exc)
            raise
        return result.get('final_response', '')
    run_kanban_goal_loop(task_id=context['task_id'], goal_text=context['goal_text'], run_turn=turn,
        task_status_fn=status, block_fn=block, max_turns=context['goal_max_turns'] or DEFAULT_MAX_TURNS,
        first_response=result.get('final_response', ''))
    if storage_failures:
        # The goal loop stops on continuation errors. Report a failed save after tool effects
        # instead of the earlier turn's clean exit.
        raise storage_failures[0]
    return result
