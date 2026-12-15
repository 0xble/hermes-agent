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


def _z(row: dict):
    z = row.get("z_index")
    return z if isinstance(z, (int, float)) and not isinstance(z, bool) else None


def _front(rows: list) -> list:
    """The frontmost row and every row tied with it. A backend need not sort its rows, so the highest reported
    z_index wins. Without any z_index, the first row is frontmost."""
    zs = [z for z in map(_z, rows) if z is not None]
    return [row for row in rows if _z(row) == max(zs)] if zs else rows[:1]


def check_inventory(windows: list, *, pid=None, wid=None, full: bool = False) -> None:
    """Refuse unless the frontmost window and any window tied with it, every targeted window and, for a
    full-screen request, every window has a known owner that is not 1Password.
    Every fresh inventory goes through this check, so a vault window that comes forward between dispatch
    and capture is still refused."""
    if not windows:
        raise VaultWindowError(REFUSAL)
    if pid is not None and wid is not None and not any(
            str(row.get("pid")) == str(pid) and str(row.get("window_id")) == str(wid) and _owner(row)
            for row in windows):
        raise VaultWindowError(REFUSAL)
    front = _front(windows)
    for row in windows:
        if (any(row is f for f in front) or full
                or (pid is not None and str(row.get("pid")) == str(pid))
                or (wid is not None and str(row.get("window_id")) == str(wid))):
            if not _owner(row) or vault_app(_owner(row)):
                raise VaultWindowError(REFUSAL)


# Window and application rows name a window; they are not evidence that its content was read.
WINDOW_ROLES = {"axwindow", "window", "frame", "axapplication", "application"}


def check_rows(rows: list, *, full: bool = False) -> None:
    """Every visible row, targetable or not (X11 null-PID popups included). A frontmost or tied row refuses when it
    is owned by 1Password, or has no known owner while windows sit behind it that filtering would promote. Any
    1Password row refuses for a full-screen composite. Ownerless background rows are tolerated: they cannot be
    targeted, and their titles are still classified."""
    if not rows:
        return
    front = _front(rows)
    behind = len(rows) > len(front)
    for row in rows:
        is_front = any(row is f for f in front)
        if (is_front and behind and not _owner(row)) or ((full or is_front) and vault_app(_owner(row))):
            raise VaultWindowError(REFUSAL)


def guard_desktop(backend, args: dict, *, sticky: bool) -> None:
    if vault_app(args.get("app")) or (sticky and vault_app(getattr(backend, "_last_app", None))):
        raise VaultWindowError(REFUSAL)
    windows = backend.list_windows()  # on the target node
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
    full = str(args.get("app", "")).strip().lower() in {"screen", "fullscreen", "full screen", "all"}
    for pair in pairs:
        pid, wid = (None if _is_placeholder_id(x) else x for x in pair)
        check_inventory(windows, pid=pid, wid=wid, full=full)
