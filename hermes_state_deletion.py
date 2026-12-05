"""Legacy import name for :mod:`persistence.sqlite.conversation._store.deletion`.

This name resolves to the same module object, so a patch through either name reaches the one
implementation the store's delete and prune paths call.
"""
import sys

from persistence.sqlite.conversation._store import deletion as _deletion

sys.modules[__name__] = _deletion
