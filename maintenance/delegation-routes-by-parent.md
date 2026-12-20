# Retired parent routing map

Fork patch identity: `delegation-routes-by-parent`.

Retired during the v0.23.1 integration. Migration v58 removes the parent map
and its uncensored-parent exception. It translates an old `delegation.model_preset`
into a model alias unless a model was already chosen. Named custom subagents
require explicit routes. Plain delegation keeps its configured backend and
defaults. The main-chat `uncensored` model alias remains.


Contract tests: none. Retired during the v0.23.1 integration; the record is kept for published trailers.
