"""Legacy import path for the recall runtime, which lives at
``persistence.sqlite.conversation._store.search_runtime``. This name is that module itself, so a caller
that patches a module global here (``_READER_WAIT_S``, ``_MAX_WAITERS``) patches the running runtime."""

import sys

from persistence.sqlite.conversation._store import search_runtime as _runtime

sys.modules[__name__] = _runtime
