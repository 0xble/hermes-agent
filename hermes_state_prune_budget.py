"""Legacy import name for :mod:`persistence.sqlite.admin.prune_budget`.

The retention budget is one ContextVar: a second copy of the module would hold a second budget
that the store's write and read paths never see. This name resolves to the same module object.
"""
import sys

from persistence.sqlite.admin import prune_budget as _prune_budget

sys.modules[__name__] = _prune_budget
