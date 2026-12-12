"""Credential selection for an explicit custom endpoint.

The route that names a URL owns its credential, in this order: the main key when the URL shares the
main endpoint's origin (so it also wins over an entry owning another path on that host), then the key
of the ``providers.<id>`` entry owning the exact URL, then the host-gated ambient ``OPENAI_API_KEY``
(#91308), which therefore never reaches a third-party endpoint that declares its own key (#145452).
"""

from __future__ import annotations

import contextlib
import hashlib
import contextlib
import logging
from typing import Any, Callable, Optional

from agent.credential_pool import custom_provider_pool_key_candidates, load_pool
from agent.credential_pool_plugin import runtime_row
from agent.custom_entry_pool import entry_scoped_pool

logger = logging.getLogger(__name__)


def _normalize_api_key(raw: Any) -> str | Callable[[], str]:
    """A key_cmd/Entra callable passes through uncalled; strings are stripped; anything else is ''."""
    if callable(raw) and not isinstance(raw, str):
        return raw
    return raw.strip() if isinstance(raw, str) else ""


def declared_custom_key_for_base_url(base_url: str, provider: str) -> Any:
    """The credential declared by the ``providers:`` entry owning *base_url*, else ``""``.

    A bare ``custom`` route can name a URL that a config-declared provider owns; that entry's own
    key_env/api_key/key_cmd must beat the ambient ``OPENAI_API_KEY`` fallback. A local server
    entry that declares no credential stays keyless (its placeholder is never a borrowed key).
    """
    try:
        from agent.auxiliary_client import _named_custom_api_key
        from agent.custom_entry_pool import custom_entry_for_endpoint, entry_declares_credential
    except ImportError:
        logger.debug("Declared custom credential imports unavailable", exc_info=True)
        return ""
    try:
        found = custom_entry_for_endpoint(base_url, provider)
        if not found:
            return ""
        name, entry = found
        if not entry_declares_credential(entry):
            return ""
        key = _named_custom_api_key(entry, provider or name, base_url)
        return "" if key == "no-key-required" else key
    except Exception:
        logger.debug("Declared custom credential lookup failed for %s", base_url, exc_info=True)
        return ""


def declared_custom_credential_identity(base_url: str, provider: str) -> str:
    """Client-cache identity of the credential the entry owning *base_url* declares, else ``""``.

    Built from the entry's pointers (inline api_key, the key_env value, ``cmd:<key_cmd>``) and a digest
    of the stored pool rows that could serve it, without minting a key_cmd token, seeding the pool or
    selecting from it, so a cache lookup never runs a helper or advances pool rotation; a rotated
    key_env value or an added/removed pool row (which the build takes first) still changes it.
    """
    from agent.auxiliary_client import _scoped_key_env
    from agent.custom_entry_pool import custom_entry_for_endpoint, entry_declares_credential

    found = custom_entry_for_endpoint(base_url, provider)
    if not found or not entry_declares_credential(found[1]):
        return ""
    entry = found[1]
    key_env = str(entry.get("key_env") or entry.get("api_key_env") or "").strip()
    return "\0".join((str(entry.get("api_key") or "").strip(), _scoped_key_env(key_env) if key_env else "",
                      f"cmd:{str(entry.get('key_cmd') or '').strip()}",
                      _stored_pool_digest(base_url, entry.get("provider_key") or entry.get("name") or found[0])))


def _stored_pool_digest(base_url: str, pool_name: str) -> str:
    """Digest of the persisted pool rows under the entry's pool keys (raw auth.json read), else ``""``."""
    from hermes_cli.auth import read_credential_pool
    rows = sorted((str(row.get("id") or ""), str(row.get("access_token") or ""))
                  for key in custom_provider_pool_key_candidates(base_url, pool_name)
                  for row in read_credential_pool(key) if isinstance(row, dict))
    return hashlib.sha256(repr(rows).encode()).hexdigest()[:16] if rows else ""


def entry_pool_key(entry: dict[str, Any], provider: str, base_url: str, model: Optional[str] = None,
                   main_key: Any = None) -> str:
    """The key a side task takes from the custom entry's credential pool, else ``""``: the main turn's row
    (``main_key``) while it is still in rotation, else the pool's ``select``. Under ``round_robin`` or ``random``
    a fresh ``select`` names another row than the main turn's, so one conversation would bill two keys and the
    side task would move the main turn's rotation."""
    with contextlib.suppress(Exception):
        for pool_key in custom_provider_pool_key_candidates(base_url, entry.get("provider_key") or entry.get("name") or provider):
            try:
                pool = entry_scoped_pool(load_pool(pool_key), pool_key, entry, base_url)
                row = (runtime_row(pool, main_key) or pool.select(model=model)) if pool is not None and pool.has_credentials() else None
            except Exception:  # one unreadable pool must not hide the next candidate's
                logger.debug("Custom pool %s unreadable", pool_key, exc_info=True)
                continue
            if key := str(getattr(row, "runtime_api_key", None) or getattr(row, "access_token", "") or "").strip():
                return key
    return ""


def fast_catalog_provider(runtime: dict[str, Any], main_provider: str) -> str:
    """Provider whose catalog supplies the fast model: a ``custom`` runtime resolved from a
    ``providers.<id>`` entry that owns its URL reads that entry's catalog with its own key (#145452)."""
    requested = str(runtime.get("requested_provider") or "").strip()
    if main_provider != "custom" or not requested or requested == "custom":
        return main_provider
    from agent.custom_entry_pool import custom_entry_for_endpoint, named_custom_entry
    from hermes_cli.auth import is_known_auth_provider
    found = named_custom_entry(requested)
    owns = found is not None and custom_entry_for_endpoint(str(runtime.get("base_url") or ""), requested) == found
    # The entry's ``providers:`` key (``custom:<name>`` spellings included), never a built-in's: a
    # registry name would read that provider's catalog and send its fast model to this entry's URL.
    key = str(found[1].get("provider_key") or "") if owns else ""
    return key if key and not is_known_auth_provider(key) else main_provider


def _main_route_credentials(
    main_provider: str, runtime_base_url: str, runtime_api_key: Any,
) -> tuple[str, Optional[str], Any]:
    """(provider, base_url, api_key) to hand ``resolve_provider_client`` so it rebuilds the main
    runtime's own endpoint instead of re-selecting one from the bare provider name."""
    resolved_provider = main_provider
    explicit_base_url = runtime_base_url or None
    explicit_api_key = None
    if runtime_base_url and main_provider == "custom":
        # Anonymous custom endpoint — pass through explicit base_url + api_key.
        explicit_api_key = runtime_api_key or None
    elif main_provider.startswith("custom:"):
        # Named custom provider (custom_providers / providers dict entry).
        _has_named_entry = False
        with contextlib.suppress(ImportError):
            from hermes_cli.runtime_provider import _get_named_custom_provider
            _has_named_entry = _get_named_custom_provider(main_provider) is not None
        if _has_named_entry:
            # KEEP the full ``custom:<name>`` so the named arm honours the entry's api_mode
            # (collapsing to "custom" strips /anthropic → 404s). base_url/api_key come from the entry.
            explicit_base_url = None
        elif runtime_base_url:
            # Config-less named custom provider (live runtime only): anonymous custom arm + runtime key.
            # See #34777.
            resolved_provider = "custom"
            explicit_api_key = runtime_api_key or None
        elif runtime_api_key:
            explicit_api_key = runtime_api_key
    elif runtime_api_key:
        # Pin aux to the main session's working key, not a re-selected (maybe exhausted) pool key.
        explicit_api_key = runtime_api_key
    return resolved_provider, explicit_base_url, explicit_api_key
