"""Compatibility exports for legacy fork state error imports."""
from persistence.sqlite._state.errors import *  # noqa: F401,F403
from persistence.sqlite._state.errors import _STATE_DB_GENERATION_KEY  # noqa: F401
from persistence.sqlite._state.errors import GatewayOwnerRestartError, is_fts_query_syntax_error  # noqa: F401
from storage_errors import is_malformed_db_error, is_fts_scoped_corruption_error  # noqa: F401
