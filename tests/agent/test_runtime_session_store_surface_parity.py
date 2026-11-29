"""A managed worker's agent gets a RuntimeSessionStore as its session_db. Every SessionDB method
the agent core calls must exist on the store, accept the same keywords, and answer like the
owner's SessionDB (Adolanium reg-1 was one missing keyword; the sweep found two missing reads:
the failed-turn boundary's tail role and in-place compaction's held-row liveness)."""
import ast
import inspect
from pathlib import Path
import re

import pytest

from hermes_agent.compat.paths import current_path
from agent.runtime_session_store import RuntimeSessionStore
from hermes_state import SessionDB
from persistence.sqlite.workers._executions import register_worker_execution
from persistence.sqlite.workers._receipt import mutate_worker_execution
from persistence_assembly import open_persistence, profile_scope
from tests.fakes.runtime_owner import begin_runtime_epoch
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session

ROOT = Path(__file__).resolve().parents[2]
# The agent core: everything a worker's AIAgent runs (tools open their own handles, or refuse).
CORE = [ROOT / current_path('run_agent.py'), *sorted((ROOT / current_path('agent')).glob('*.py'))]


def _core_session_db_calls():
    """Names called on the agent's store: ``x._session_db`` / ``x.db`` / ``session_db``, and a local
    ``db`` where the module binds it from ``_session_db`` (a module opening its own SessionDB is not)."""
    names = set()
    for path in CORE:
        text = path.read_text(encoding='utf-8')
        local_db = re.search(r'\bdb\b[^=\n]*=\s*getattr\([^)\n]*_session_db', text) is not None
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                owner = node.func.value
                if ((isinstance(owner, ast.Attribute) and owner.attr in ('_session_db', 'db'))
                        or (isinstance(owner, ast.Name) and (owner.id == 'session_db' or (owner.id == 'db' and local_db)))):
                    names.add(node.func.attr)
    return sorted(n for n in names if hasattr(SessionDB, n))


@pytest.mark.parametrize('name', _core_session_db_calls())
def test_store_offers_every_core_session_db_call_with_its_keywords(name):
    assert hasattr(RuntimeSessionStore, name), f'RuntimeSessionStore lacks {name}'
    store = inspect.signature(getattr(RuntimeSessionStore, name)).parameters
    if any(p.kind is p.VAR_KEYWORD for p in store.values()):
        return
    owner = inspect.signature(getattr(SessionDB, name)).parameters
    missing = [k for k, p in owner.items() if k not in store and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    assert missing == [], f'RuntimeSessionStore.{name} rejects {missing}'


def test_tail_reads_answer_like_the_owner(tmp_path):
    handle = open_persistence(profile_scope(home=tmp_path))
    try:
        db = raw_holder(handle)
        seed_session(handle, 's', 'cli')
        seed_messages(handle, 's', {'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': 'a'},
                      {'role': 'user', 'content': 'failed turn'})
        seed_session(handle, 'other', 'cli')
        seed_messages(handle, 'other', {'role': 'assistant', 'content': 'x'})
        handle.sessions.set_title('s', 'Straße')
        handle.sessions.set_title('other', 'Another Subject')
        rows = [r[0] for r in db._read_all('SELECT id FROM messages ORDER BY id')]
        epoch = begin_runtime_epoch(handle, instance_id='fixture')
        scope = dict(epoch=epoch, execution_id='w', session_id='s', generation=0)
        register_worker_execution(db, **scope, kind='compute', adoption_secret='secret')
        store = RuntimeSessionStore(lambda method, **p: mutate_worker_execution(db, **p), scope, tmp_path / 'outbox')
        try:
            from agent.runtime_session_store import WorkerPersistenceError
            for title in ('STRASSE', 'Another Subject', 'No Match', ''):
                for exclude in (None, 's'):
                    assert store.has_auto_title_collision(title, exclude_session_id=exclude) == (
                        handle.sessions.auto_title_collides(title, excluding=exclude))
            with pytest.raises(WorkerPersistenceError, match='permission_denied'):
                store.has_auto_title_collision('Another Subject', exclude_session_id='other')
            assert store.latest_conversation_role('s') == handle.messages.latest_conversation_role('s') == 'user'
            for row_id in [*rows, 10**6]:  # another transcript's row is not this session's
                assert store.get_message_role('s', row_id) == handle.messages.message_role('s', row_id)
        finally:
            store.close()
    finally:
        handle.close()
