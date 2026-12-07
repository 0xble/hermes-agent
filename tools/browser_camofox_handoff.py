"""Negotiate Camofox's legacy no-park lifecycle without widening parked actions."""

import json

import requests


def post_lifecycle(path: str, body: dict, *, release: bool, timeout: int) -> dict:
    from tools import browser_camofox as cf

    try:
        return cf._post(path, body, timeout=timeout)
    except requests.HTTPError as exc:
        response = exc.response
        if response is None or response.status_code != 409:
            raise
        try:
            payload = response.json()
        except (ValueError, TypeError):
            raise exc
        code = "context_close_required" if release else "context_restart_required"
        if not isinstance(payload, dict) or payload.get("code") != code:
            raise
    # Preserve pre-parking handoff semantics only when the server explicitly
    # requires a whole-context transition. Never send all=True to a parked release.
    consent = {"all": True} if release else {**body, "allowRestart": True}
    data = cf._post(path, consent, timeout=timeout)
    if data.get("ok") is True and data.get("released" if release else "restarted") is True:
        data["warning"] = ("No parking display: this identity's live tabs and in-memory page state "
                           "were discarded by the legacy browser transition. Logins persist.")
    return data


def release_identity(session: dict, task_id, *, timeout: int) -> str:
    """Release only the caller's bound tab; an unbound caller never sends an account-wide release."""
    from tools import browser_camofox as cf

    tab_id = session.get("tab_id")
    if not tab_id:
        return cf.tool_error("No caller-owned tab is bound; refusing an unscoped account release", success=False)
    data = post_lifecycle(f"/browser/identities/{session['user_id']}/release", {"tabId": tab_id},
                          release=True, timeout=timeout)
    if data.get("ok") is not True or not isinstance(data.get("released"), bool):
        return cf.tool_error("Camofox did not confirm account release; the task's tab was not changed", success=False)
    cf.keep_task_tabs(task_id, keep=False)
    return json.dumps({"success": True, "account": session["account"], "released": data["released"],
                       **({"warning": data["warning"]} if "warning" in data else {})})


_USER_ACTIONS = {
    "unconfirmed": ("Camofox showed the browser app, but could not confirm this tab's window placement. "
                    "Ask the user to check that the Camoufox window shows the expected page, or retry the handoff."),
    "behind_other_windows": ("The tab's window is on the main display but macOS kept another app in front. "
                             "Ask the user to click the Camoufox Dock icon to bring it forward."),
}


def user_view(data: dict) -> dict:
    """Describe what the user can see, separate from whether the model may use the tab."""
    if data.get("targetUnconfirmed") is True:
        view = "unconfirmed"
    elif data.get("focused") is not True:
        view = "behind_other_windows"
    else:
        return {"userView": "frontmost"}
    return {"userView": view, "userAction": _USER_ACTIONS[view]}


def http_failure_message(status, *, release: bool) -> str:
    """Name the actual cause of a failed handoff or release."""
    action = "release" if release else "handoff"
    if status == 404:
        return ("This account is not configured as a shared visible identity on the Camofox server. "
                "Configure it there before handoff or release.")
    if status == 409:
        return f"Camofox account {action} is currently busy; no task tab binding was changed. Retry the {action} later."
    if status in (401, 403):
        return "Camofox rejected the account handoff/release credentials; check CAMOFOX_API_KEY"
    if status == 503:
        return (f"Camofox timed out showing or hiding the account window; no task tab binding was changed. "
                f"Retry the {action}.")
    return f"Camofox account {action} failed with a server error (HTTP {status}); check the Camofox server log"
