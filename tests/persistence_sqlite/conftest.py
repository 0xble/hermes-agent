"""Fixtures for the SQLite backend's tests: a backend over two profile stores under the test's HERMES_HOME, with
the contract suites' two scopes, and a registry left empty after every test."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_constants import get_hermes_home
from persistence import ProfileScope
from persistence.sqlite import SQLiteBackend
from persistence.sqlite import _registry
from tests.contracts._scopes import profile_scope


@pytest.fixture
def scope_a() -> ProfileScope:
    return profile_scope("profile-a")


@pytest.fixture
def scope_b() -> ProfileScope:
    return profile_scope("profile-b")


def store_for(scope: ProfileScope) -> Path:
    """Where a test scope's store lives: a profile home under the test's HERMES_HOME."""
    return get_hermes_home() / "profiles" / scope.name / "state.db"


def profile_home(name: str) -> Path:
    """A created profile home under the test's HERMES_HOME (a writable open never creates a missing one)."""
    home = get_hermes_home() / "profiles" / name
    home.mkdir(parents=True, exist_ok=True)
    return home


@pytest.fixture
def backend(scope_a, scope_b):
    for scope in (scope_a, scope_b):
        profile_home(scope.name)
    instance = SQLiteBackend({scope.hermes_home_key: store_for(scope) for scope in (scope_a, scope_b)})
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture(autouse=True)
def _empty_registry():
    yield
    _registry.close_all()

# Fork cases relocated from tests/hermes_state/conftest.py.
@pytest.fixture
def _open_auto_maintenance_window(monkeypatch):
    """Keep state.db auto-maintenance tests deterministic regardless of the wall clock (requested by name)."""
    import hermes_cli.maintenance_window

    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: True)
    # Match the admission stub in the SQL deadline calculation too. Deadline tests
    # install their own real window and clock rather than depending on the host hour.
    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_spec", lambda: None)


@pytest.fixture
def worker(tmp_path):
    """A registered compute worker execution on session ``owned`` of the store under ``tmp_path``:
    ``(holder, RuntimeSessionStore)``, the holder being that store's raw holder."""
    from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
    from persistence.sqlite.conversation._store.sessions import create_session
    from persistence.sqlite.workers._executions import register_worker_execution
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_holder import raw_holder
    from tests.persistence_sqlite.workers._runtime_worker import worker_store

    handle = open_persistence(profile_scope(home=tmp_path))
    holder = raw_holder(handle)
    create_session(holder, 'owned', 'cli', system_prompt='prefix')
    create_session(holder, 'foreign', 'cli', system_prompt='secret')
    epoch = begin_runtime_epoch(holder, instance_id='fixture')
    scope = dict(epoch=epoch, execution_id='worker', session_id='owned', generation=0)
    register_worker_execution(holder, **scope, kind='compute', adoption_secret='secret')
    store = worker_store(holder, scope, tmp_path / 'outbox')
    yield holder, store
    store.failure = None
    store.journal['pending'] = []
    store.close()
    handle.close()
