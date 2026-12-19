"""``persistence.sqlite.admin.publication`` under the name fork callers still import.

One module, not a copy: the compaction's publication metrics live in a ``ContextVar`` the store's writer mutex
reads, so a caller that opened them through this name must reach the same variable the holder checks.
"""

import sys

from persistence.sqlite.admin import publication as _publication

sys.modules[__name__] = _publication
