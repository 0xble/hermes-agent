"""``begin_runtime_epoch`` refuses while another process owns the profile's gateway runtime.

The live gateway holds ``<home>/gateway.lock`` and fences every write with its runtime epoch. A
process outside that lock that begins an epoch (a probe driving ``initialize_session_authority``
against the live store) stales every later settlement and admission of the live owner until a
restart. The child below stands in for the live gateway by holding the lock.
"""

import os
import subprocess
import sys

import pytest

from gateway.runtime_ownership import OwnershipConflict, exclusive_maintenance, process_ownership
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence_assembly import open_persistence, profile_scope
from tests.fakes.runtime_owner import begin_runtime_epoch as begin_fixture_epoch
from tests.fixtures.storage_holder import raw_holder

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX flock stand-in for the live owner")

_HOLDER = r"""
import fcntl, sys
handle = open(sys.argv[1], "a+")
fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print("held", flush=True)
sys.stdin.read()
"""


@pytest.fixture
def store(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    handle = open_persistence(profile_scope(home=home))
    db = raw_holder(handle)
    live_epoch = begin_fixture_epoch(handle, instance_id="live-gateway")
    yield home, db, live_epoch
    handle.close()


@pytest.fixture(params=["gateway.lock", "gateway.b.lock"], ids=["slot-a", "slot-b"])
def live_owner(store, request):
    """A second process holds the current lock or the lock of an older secondary service."""
    home = store[0]
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, str(home / request.param)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "held"
        yield proc
    finally:
        proc.stdin.close()
        proc.wait(timeout=30)


def _store_epoch(db):
    with db._read_ctx() as conn:
        return tuple(conn.execute("SELECT epoch, instance_id FROM runtime_epoch WHERE singleton=1").fetchone())


def test_foreign_begin_is_refused_and_leaves_the_live_epoch(store, live_owner):
    _home, db, live_epoch = store
    with pytest.raises(AuthorityRefusal, match="ownership_conflict") as refused:
        begin_runtime_epoch(db, instance_id="owner")
    assert "another process owns" in refused.value.detail
    assert _store_epoch(db) == (live_epoch, "live-gateway")


def test_begin_succeeds_once_the_owner_is_gone(store):
    _home, db, live_epoch = store
    assert begin_fixture_epoch(db, instance_id="next-gateway") == live_epoch + 1


def test_a_reservation_in_this_process_is_not_foreign(store):
    home, db, live_epoch = store
    owner = process_ownership
    owner.reserve([home])
    try:
        assert begin_runtime_epoch(db, instance_id="gateway") == live_epoch + 1
    finally:
        owner.release(home)


def test_offline_maintenance_reservation_may_begin(store):
    """The dashboard's offline store edit begins its epoch under ``exclusive_maintenance``."""
    home, db, live_epoch = store
    with exclusive_maintenance([home]):
        assert begin_runtime_epoch(db, instance_id="dashboard-offline") == live_epoch + 1


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root opens any lock file")
def test_an_unopenable_lock_counts_as_held(store):
    """Unknown ownership never grants the store: a lock file this user cannot open is foreign."""
    home, db, live_epoch = store
    lock = home / "gateway.lock"
    lock.touch()
    lock.chmod(0)
    try:
        with pytest.raises(AuthorityRefusal, match="ownership_conflict"):
            begin_runtime_epoch(db, instance_id="owner")
    finally:
        lock.chmod(0o600)
    assert _store_epoch(db) == (live_epoch, "live-gateway")


def test_startup_refuses_either_owner_and_leaves_epoch_untouched(store, live_owner):
    home, db, live_epoch = store
    with pytest.raises(OwnershipConflict):
        process_ownership.reserve([home])
    assert not process_ownership.owns(home)
    assert _store_epoch(db) == (live_epoch, "live-gateway")
