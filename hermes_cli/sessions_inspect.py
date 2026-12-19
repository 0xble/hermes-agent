"""Read-only JSON entry points for the existing session inspection tools."""

import json


def _print_result(result: str) -> int:
    print(result)
    payload = json.loads(result)
    return 0 if payload.get("ok", payload.get("success", False)) else 1


def cmd_session_state(args) -> int:
    from hermes_constants import get_hermes_home, profile_name_for_home
    from tools.session_state_tool import session_state_tool

    selectors = {
        name: getattr(args, name) for name in
        ("chat_id", "thread_id", "session_id", "session_key", "obligation_id", "include_content")
        if getattr(args, name, None) is not None
    }
    profile = profile_name_for_home(get_hermes_home()) or "default"
    return _print_result(session_state_tool({"action": args.state_action, **selectors}, profile=profile))


def cmd_session_search(args) -> int:
    from tools.session_search_tool import session_search

    # With no handle, session_search reads the selected home's store through its own read-only reader (never
    # creating or migrating it) and answers an absent or unreadable store with the shared unavailable error.
    return _print_result(session_search(
        query=args.query, limit=args.limit, after=args.after, before=args.before,
    ))
