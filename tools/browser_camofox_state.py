"""Hermes-managed Camofox state helpers.

With managed persistence enabled, Hermes sends a deterministic userId derived from the
active profile so Camofox maps it to the same persistent browser profile across restarts.
"""

from __future__ import annotations

import logging
import re
import uuid
from pathlib import Path
from typing import Dict, Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)


def get_camofox_state_dir() -> Path:
    """Return the profile-scoped root directory for Camofox persistence."""
    return get_hermes_home() / "browser_auth" / "camofox"


def get_camofox_identity(task_id: Optional[str] = None) -> dict[str, str]:
    """Stable Hermes-managed Camofox identity: userId is profile-scoped, session key is
    scoped to the logical browser task so new tabs in the same profile reuse it."""
    scope_root = str(get_camofox_state_dir())
    user_digest = uuid.uuid5(uuid.NAMESPACE_URL, f"camofox-user:{scope_root}").hex[:10]
    session_digest = uuid.uuid5(uuid.NAMESPACE_URL, f"camofox-session:{scope_root}:{task_id or 'default'}").hex[:16]
    return {"user_id": f"hermes_{user_digest}", "session_key": f"task_{session_digest}"}


# Default operator aliases for the personal profile. Company profiles (LPG, Meridian) MUST
# narrow this through ``browser.camofox.accounts``: a shared agent that advertises another
# owner's alias invites a cross-company login, which the migration contract forbids.
CAMOFOX_ACCOUNT_ALIASES = ("brianle", "lpg", "meridian")

# ``personal`` was the legacy Chrome-era alias. The replacement is a hard cutover to
# ``brianle`` with no compatibility alias, so config cannot reintroduce it.
_REFUSED_ACCOUNT_ALIASES = frozenset({"personal"})


def get_camofox_account_aliases() -> tuple:
    """Operator-facing Camofox aliases for the ACTIVE profile.

    ``browser.camofox.accounts`` overrides the defaults so each installation advertises only
    the identities it owns. Entries are normalized and deduplicated; a malformed or empty
    list falls back to the defaults rather than leaving a profile with no browser identity.
    """
    try:
        from hermes_cli.config import load_config
        configured = load_config().get("browser", {}).get("camofox", {}).get("accounts")
    except Exception:
        return CAMOFOX_ACCOUNT_ALIASES
    if not isinstance(configured, (list, tuple)):
        return CAMOFOX_ACCOUNT_ALIASES
    aliases: list = []
    for entry in configured:
        if not isinstance(entry, str):
            continue
        alias = entry.strip().lower()
        if not alias or alias in _REFUSED_ACCOUNT_ALIASES or alias in aliases:
            continue
        aliases.append(alias)
    return tuple(aliases) or CAMOFOX_ACCOUNT_ALIASES


def _configured_servers() -> Dict[str, Dict[str, str]]:
    """``browser.camofox.servers``: alias -> {url, account, key_env} for accounts on their own server.

    An alias listed here is served ONLY by that URL, and every other alias ONLY by the default
    ``CAMOFOX_URL``: there is no fallback in either direction. Malformed entries are dropped,
    which makes the alias unreachable (fail closed) rather than silently default-routed.
    """
    try:
        from hermes_cli.config import load_config
        raw = load_config().get("browser", {}).get("camofox", {}).get("servers")
    except Exception:
        logger.debug("Camofox server configuration unreadable; using the default server", exc_info=True)
        return {}
    servers: Dict[str, Dict[str, str]] = {}
    for alias, entry in (raw.items() if isinstance(raw, dict) else ()):
        if not isinstance(alias, str) or not isinstance(entry, dict):
            continue
        name = alias.strip().lower()
        url = str(entry.get("url") or "").strip().rstrip("/")
        if not name:
            continue
        if not re.fullmatch(r"https?://[^/\s]+", url):
            url = ""  # kept so the alias fails closed instead of reaching the default server
        remote = str(entry.get("account") or name).strip().lower()
        key_env = str(entry.get("api_key_env") or "").strip() or "CAMOFOX_API_KEY_" + re.sub(r"[^A-Z0-9]+", "_", name.upper())
        servers[name] = {"url": url, "account": remote, "key_env": key_env}
    return servers


def get_camofox_account_server(account: Optional[str]) -> Optional[Dict[str, str]]:
    """The dedicated server for ``account``, or None when it uses the default Camofox server."""
    entry = _configured_servers().get(account) if account else None
    if entry is not None and not entry["url"]:
        raise ValueError(f"Camofox account {account!r} has an invalid server URL in browser.camofox.servers")
    return entry


def get_camofox_server_key_env(url: str) -> Optional[str]:
    """Secret name holding the bearer key of a configured dedicated server URL, else None."""
    for entry in _configured_servers().values():
        if entry["url"] and entry["url"] == url:
            return entry["key_env"]
    return None


def get_camofox_account_identity(account: str, task_id: Optional[str] = None) -> Dict[str, str]:
    """Return a stable identity for one named operator account.

    The server's alias registry owns persistent userIds. Client-local paths must
    not select browser profiles, but still scope task keys to the active Hermes
    profile. Raw Camofox IDs stay inside the client and are never model-facing.
    """
    allowed = get_camofox_account_aliases()
    if account not in allowed:
        raise ValueError(f"Unknown Camofox account {account!r}; choose one of: {', '.join(allowed)}")
    from tools.browser_camofox import _get, get_camofox_url

    dedicated = get_camofox_account_server(account)
    remote = dedicated["account"] if dedicated else account
    server = dedicated["url"] if dedicated else get_camofox_url()
    try:
        metadata = _get("/browser/identities", server=server)
    except Exception as exc:
        raise ValueError(f"Cannot verify Camofox account {account!r} persistent shared identity on its server"
                         f" ({server or 'no server configured'}); it does not fall back to another server") from exc
    entries = metadata.get("identities") if isinstance(metadata, dict) else None
    matches = [entry.get("userId") for entry in entries
               if isinstance(entry, dict) and entry.get("alias") == remote] if isinstance(entries, list) else []
    # Camofox adds every alias-map target to its persistent shared-identity set.
    # Absence from this endpoint is not permission to create an ephemeral userId.
    if len(matches) != 1 or not isinstance(matches[0], str) or not re.fullmatch(r"hermes_camofox_[0-9a-f]{24}", matches[0]):
        raise ValueError(f"Camofox account {account!r} has no configured persistent shared identity on the server")
    scope_root = str(get_camofox_state_dir())
    session_digest = uuid.uuid5(
        uuid.NAMESPACE_URL, f"camofox-account-session:{scope_root}:{account}:{task_id or 'default'}"
    ).hex[:16]
    return {"user_id": matches[0], "session_key": f"{account}_{session_digest}"}


