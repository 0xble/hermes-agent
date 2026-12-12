"""Secret-safe public replies for vault fills."""

import json


def _missing_tokens(parsed, fills):
    """Tokens of targeted controls the page did not confirm, from the fill script's own readback."""
    results = parsed.get("fieldResults") if isinstance(parsed, dict) else None
    if not isinstance(results, list):
        return []  # an older fill script reports only the count
    status = {r.get("token"): r.get("status") for r in results if isinstance(r, dict)}
    return sorted({f["token"] for f in fills if status.get(f["token"], "missing") != "filled"})


def fill_result_reply(meta, backend_name, parsed, fills, page_origin, unmatched=(), identifier_required=False):
    """Expose only counts and targeted controls, never filled values.

    ``unmatched`` names identifier controls left empty beside the password. When the caller asked
    for the identifier too (``identifier_required``) a gap fails the fill with the field names. A
    password-only fill still succeeds, and lists them as ``empty_fields`` so the agent knows to type
    the username itself instead of finding the box empty after a "success"."""
    filled = parsed.get("filled", 0) if isinstance(parsed, dict) else 0
    if meta.kind == "protected_field" and filled and int(filled) != len(fills):
        # A partial date is a wrong date: report failure rather than a half-filled success.
        return json.dumps({"success": False, "error_type": "partial_fill", "filled_fields": int(filled),
                           "error": "Could not fill every birth-date part unambiguously; check the form "
                                    "or use browser_handoff for the user to finish it."})

    if meta.kind == "login":
        missing = sorted(set(_missing_tokens(parsed, fills)) | (set(unmatched) if identifier_required else set()))
        if missing and filled:
            return json.dumps({"success": False, "error_type": "partial_fill", "filled_fields": int(filled),
                               "fields": sorted(f["token"] for f in fills), "missing_fields": missing,
                               "error": "Not every login field was filled (missing: " + ", ".join(missing)
                                        + "). Type the missing field with the browser input tool before submitting."})

    out = {"success": bool(filled), "filled_fields": int(filled), "backend": backend_name,
           "kind": meta.kind, "origin": page_origin}
    if meta.kind == "login":
        out["remembered"] = bool(parsed.get("remembered")) if isinstance(parsed, dict) else False
        out["next"] = ("Submit. If the site then asks for a verification code, "
                       + ("call browser_vault_enter_code with this handle (a code will be generated automatically)."
                          if meta.has_otp else
                          "fetch the newest matching code from the intended 1Password item, mailbox, or phone and "
                          "type it with the browser input tool; call browser_vault_enter_code only when no such source "
                          "exists."))
    if meta.kind != "login":
        out["fields"] = sorted(f["token"] for f in fills)  # which controls were targeted, never the values
    if meta.kind == "login":
        if not filled:
            out["missing_fields"] = sorted(set(_missing_tokens(parsed, fills)) | set(unmatched))
        elif unmatched:
            out["empty_fields"] = sorted(unmatched)
            out["next"] = ("The " + " / ".join(sorted(unmatched)) + " box is still empty: type the identifier "
                           "from browser_vault_list into it, then " + out["next"][0].lower() + out["next"][1:])
    return json.dumps(out)
