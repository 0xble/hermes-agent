"""Never drive a vault window, even by an indirect desktop selector."""
import re

from tools.computer_use.cua_backend_parse import _is_placeholder_id

REFUSAL = ("1Password desktop automation is blocked. Use onepass or browser_vault. "
           "Hand unsupported edits to the user. Use only the browser route for passkey selection.")


class VaultWindowError(Exception):
    pass


def vault_app(name: object) -> bool:
    return "1password" in re.sub("[^a-z0-9]", "", str(name).casefold())


def guard_desktop(backend, args: dict, *, sticky: bool) -> None:
    if vault_app(args.get("app")) or (sticky and vault_app(getattr(backend, "_last_app", None))):
        raise VaultWindowError(REFUSAL)
    windows = backend.list_windows()  # on the target node, frontmost first
    pid = getattr(backend, "_active_pid", args.get("pid")) if sticky else args.get("pid")
    wid = getattr(backend, "_active_window_id", args.get("window_id")) if sticky else args.get("window_id")
    pid, wid = (None if _is_placeholder_id(x) else x for x in (pid, wid))
    full = str(args.get("app", "")).strip().lower() in {"screen", "fullscreen", "full screen", "all"}
    if full and not windows:
        raise VaultWindowError(REFUSAL)
    if pid is not None and wid is not None and not any(
            str(row.get("pid")) == str(pid) and str(row.get("window_id")) == str(wid)
            and row.get("app_name") for row in windows):
        raise VaultWindowError(REFUSAL)
    for row in windows:
        if row.get("z_index") == windows[0].get("z_index") or full or (pid is not None and str(row.get("pid")) == str(pid)) or (
                wid is not None and str(row.get("window_id")) == str(wid)):
            owner = row.get("app_name") or row.get("app") or row.get("owner")
            if not str(owner or "").strip() or vault_app(owner):
                raise VaultWindowError(REFUSAL)
