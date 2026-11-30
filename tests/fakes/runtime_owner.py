"""Real temporary-home reservations for epoch-writing test fixtures.

Outside pytest's isolation context these helpers never acquire ownership. An ad
hoc importer must satisfy the writer's normal ownership contract itself.
"""
import os
from pathlib import Path

from gateway.runtime_ownership import exclusive_maintenance, process_ownership
from hermes_state import _ensure_test_isolation
from hermes_state_runtime import begin_runtime_epoch as _begin


def __getattr__(name):
    """``admission_row``, re-exported for authority fixtures, imported on first use: importing
    ``gateway.session_authority`` at collection would load the gateway (``gateway.platforms.base`` reads the
    Hermes root once at import) under the launch home instead of the test's."""
    if name == 'admission_row':
        from gateway.session_authority import admission_row
        return admission_row
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _handle(db):
    """*db* itself, or the storage interface handle of an object that carries one (a persistence-backed authority or
    session store, which has no ``db``)."""
    if getattr(db, 'scope', None) is None and getattr(db, 'persistence', None) is not None:
        return db.persistence
    return db


def _home(db):
    """The profile home of *db*: a storage interface handle (its store's folder) or a legacy store object."""
    db = _handle(db)
    if db is None:
        raise TypeError("no store: pass a storage interface handle (a session store's ``persistence``), not its ``_db``")
    scope = getattr(db, 'scope', None)
    if scope is not None and getattr(db, 'store_path', None) is not None:
        # The file this handle opened: a backend may map a symbolic scope (the contract homes) onto another file.
        path = Path(db.store_path)
    elif scope is not None:
        from persistence_assembly import store_location
        location = store_location(scope)
        path = Path(location if location is not None else Path(scope.profile_dir) / 'state.db')
    else:
        path = Path(db.db_path)
    path = path.expanduser().resolve()
    _ensure_test_isolation(path)
    return path.parent


def _begin_epoch(db, instance_id):
    runtime = getattr(db, 'runtime', None) if getattr(db, 'scope', None) is not None else None
    if runtime is not None:
        return runtime.begin_epoch(instance_id=instance_id)
    return _begin(db, instance_id=instance_id)


def begin_runtime_epoch(db, *, instance_id):
    db = _handle(db)
    if not os.environ.get('HERMES_TEST_ISOLATION'):
        return _begin_epoch(db, instance_id)
    home = _home(db)
    if not home.is_dir():
        return _begin_epoch(db, instance_id)  # no profile directory (the in-memory reference): no home to own
    if process_ownership.owns(home):
        return _begin_epoch(db, instance_id)
    with exclusive_maintenance([home]):
        return _begin_epoch(db, instance_id)


async def initialize_session_authority(runner, *, profile_id, instance_id, persistence=None, db=None, register=True,
                                       claim=True):
    selected = _handle(persistence if persistence is not None else db)
    if selected is None:
        selected = runner.session_store._scoped_persistence()
    home = _home(selected) if os.environ.get('HERMES_TEST_ISOLATION') and selected is not None else None
    acquired = home is not None and not process_ownership.owns(home)
    if acquired:
        # The production initializer writes in asyncio.to_thread: maintenance's
        # thread-local reservation cannot authorize that worker thread.
        process_ownership.reserve([home])
    try:
        from gateway.session_authority import initialize_session_authority as _initialize
        return await _initialize(runner, profile_id=profile_id, instance_id=instance_id,
                                 persistence=selected, register=register, claim=claim)
    finally:
        if acquired and home is not None:
            process_ownership.release(home)
