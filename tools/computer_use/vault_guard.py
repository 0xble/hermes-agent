"""Never capture or drive a 1Password desktop window, even by an indirect selector.

Windows are identified by their owning application as the driver reports it, never by window title. A row with no
reported owner is not refused: cua-driver on Linux reports an empty ``app_name`` for ordinary windows, so failing
closed on it would disable computer use there. An empty inventory is refused, since nothing then shows what the
frontmost window is.
"""
import re

from tools.computer_use.cua_backend_parse import _is_placeholder_id

REFUSAL = ("1Password desktop automation is blocked. Use onepass or browser_vault. "
           "Hand unsupported edits to the user. Use only the browser route for passkey selection.")

FULL_SCREEN_APPS = frozenset({"screen", "fullscreen", "full screen", "all"})


# Inventories that cannot show the owner of the window an action would reach.
NO_WINDOWS = ("No windows are listed (the desktop may be locked, or this backend cannot list windows), so the "
              "owner of the frontmost window cannot be checked.")
UNIDENTIFIED = ("The window this action would reach is not in the current window list, so its owner cannot be "
                "checked. Capture without pid/window_id to get current ids.")


class VaultWindowError(Exception):
    def __init__(self, message: str = REFUSAL):
        super().__init__(message)


def vault_app(name: object) -> bool:
    """True for a 1Password owner: app name, bundle id (``com.1password.1password``) or bundle path."""
    return "1password" in re.sub("[^a-z0-9]", "", str(name or "").casefold())


def _owner(row: dict) -> str:
    return str(row.get("app_name") or row.get("app") or row.get("owner") or "").strip()


def _z(row: dict):
    z = row.get("z_index")
    return z if isinstance(z, (int, float)) and not isinstance(z, bool) else None


def _front(rows: list) -> list:
    """The frontmost row and every row tied with it. A backend need not sort its rows, so the highest reported
    z_index wins. Without any z_index, the first row is frontmost."""
    zs = [z for z in map(_z, rows) if z is not None]
    if not zs:
        return rows[:1]
    top = max(zs)
    return [row for row in rows if _z(row) == top]


def check_rows(rows: list, *, full: bool = False) -> None:
    """Refuse when the frontmost window, or any window tied with it, is owned by 1Password. A full-screen composite
    shows every visible window, so there any 1Password row refuses."""
    for row in (rows if full else _front(rows)):
        if vault_app(_owner(row)):
            raise VaultWindowError(REFUSAL)


def check_inventory(windows: list, *, pid=None, wid=None, full: bool = False) -> None:
    """``check_rows`` plus the targeted window: a requested pid/window pair must be in the inventory, and neither
    it nor any window of the requested pid may be owned by 1Password."""
    if not windows:
        raise VaultWindowError(NO_WINDOWS)
    check_rows(windows, full=full)
    if pid is not None and wid is not None and not any(
            str(row.get("pid")) == str(pid) and str(row.get("window_id")) == str(wid) for row in windows):
        raise VaultWindowError(UNIDENTIFIED)
    for row in windows:
        if ((pid is not None and str(row.get("pid")) == str(pid))
                or (wid is not None and str(row.get("window_id")) == str(wid))) and vault_app(_owner(row)):
            raise VaultWindowError(REFUSAL)


def guard_desktop(backend, args: dict, *, sticky: bool) -> None:
    """Checked before every dispatch and follow-up capture, on the inventory of the node that will act."""
    if vault_app(args.get("app")) or (sticky and vault_app(getattr(backend, "_last_app", None))):
        raise VaultWindowError(REFUSAL)
    windows = backend.list_windows()
    # The caller's pair is what a capture requests. A sticky action also checks the pair input would reach:
    # the active one, else the backend's recorded exact target.
    pairs = [(args.get("pid"), args.get("window_id"))]
    if sticky:
        last = getattr(backend, "_last_target", None) or {}
        for pair in ((getattr(backend, "_active_pid", None), getattr(backend, "_active_window_id", None)),
                     (last.get("pid"), last.get("window_id"))):
            if any(x is not None and not _is_placeholder_id(x) for x in pair):
                pairs.append(pair)
                break
    full = str(args.get("app") or "").strip().lower() in FULL_SCREEN_APPS
    for pair in pairs:
        pid, wid = (None if _is_placeholder_id(x) else x for x in pair)
        check_inventory(windows, pid=pid, wid=wid, full=full)
