"""Legacy import name for :mod:`persistence.sqlite.admin.prune_pacing`.

The one-pass-per-store slots live in that module; a second copy would admit a second pass.
This name resolves to the same module object.
"""
import sys

from persistence.sqlite.admin import prune_pacing as _prune_pacing

sys.modules[__name__] = _prune_pacing
