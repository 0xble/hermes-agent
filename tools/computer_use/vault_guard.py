"""Never drive a vault window, even by an indirect desktop selector."""
import re

from tools.computer_use.cua_backend_parse import _is_placeholder_id

REFUSAL = ("1Password desktop automation is blocked. Use onepass or browser_vault. "
           "Hand unsupported edits to the user. Use only the browser route for passkey selection.")


class VaultWindowError(Exception):
    pass


def vault_app(name: object) -> bool:
    return "1password" in re.sub("[^a-z0-9]", "", str(name).casefold())


def _owner(row: dict) -> str:
    return str(row.get("app_name") or row.get("app") or row.get("owner") or "").strip()


def check_inventory(windows: list, *, pid=None, wid=None, full: bool = False) -> None:
    """Refuse unless the frontmost window and any window tied with it, every targeted window and, for a
    full-screen request, every window has a known owner that is not 1Password. Rows are frontmost first.
    Every fresh inventory goes through this check, so a vault window that comes forward between dispatch
    and capture is still refused."""
    if not windows:
        raise VaultWindowError(REFUSAL)
    if pid is not None and wid is not None and not any(
            str(row.get("pid")) == str(pid) and str(row.get("window_id")) == str(wid) and _owner(row)
            for row in windows):
        raise VaultWindowError(REFUSAL)
    front = windows[0].get("z_index")
    for row in windows:
        if (row is windows[0] or row.get("z_index") == front or full
                or (pid is not None and str(row.get("pid")) == str(pid))
                or (wid is not None and str(row.get("window_id")) == str(wid))):
            if not _owner(row) or vault_app(_owner(row)):
                raise VaultWindowError(REFUSAL)


# Window and application rows name a window; they are not evidence that its content was read.
WINDOW_ROLES = {"axwindow", "window", "frame", "axapplication", "application"}


def check_rows(rows: list, *, full: bool = False) -> None:
    """Every visible row, targetable or not (X11 null-PID popups included), frontmost first. A row explicitly owned
    by 1Password refuses when it is frontmost or tied with it, or anywhere for a full-screen composite. Ownerless
    untargetable rows are tolerated: they cannot be targeted, and their titles are still classified."""
    if not rows:
        return
    front = rows[0].get("z_index")
    for row in rows:
        if (full or row is rows[0] or row.get("z_index") == front) and vault_app(_owner(row)):
            raise VaultWindowError(REFUSAL)


def guard_desktop(backend, args: dict, *, sticky: bool) -> None:
    if vault_app(args.get("app")) or (sticky and vault_app(getattr(backend, "_last_app", None))):
        raise VaultWindowError(REFUSAL)
    windows = backend.list_windows()  # on the target node, frontmost first
    pid, wid = args.get("pid"), args.get("window_id")
    if sticky:
        # The sticky pair is the active one, else the backend's recorded exact target, else the caller's.
        last = getattr(backend, "_last_target", None) or {}
        for pair in ((getattr(backend, "_active_pid", None), getattr(backend, "_active_window_id", None)),
                     (last.get("pid"), last.get("window_id"))):
            if any(x is not None and not _is_placeholder_id(x) for x in pair):
                pid, wid = pair
                break
    pid, wid = (None if _is_placeholder_id(x) else x for x in (pid, wid))
    full = str(args.get("app", "")).strip().lower() in {"screen", "fullscreen", "full screen", "all"}
    check_inventory(windows, pid=pid, wid=wid, full=full)
