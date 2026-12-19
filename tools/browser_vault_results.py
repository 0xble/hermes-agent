"""Secret-safe public replies for vault fills."""

import json
from typing import Any


def partial_login(landed: int, missing: list[str]) -> dict[str, Any]:
    return {"success": False, "error_type": "partial_fill", "filled_fields": landed,
            "missing_fields": missing, "error": "Not every login field was filled (missing: " + ", ".join(missing)
            + "). Check the missing fields before submitting."}


def fill_result_reply(meta, backend_name, parsed, fills, page_origin):
    """The protected-field writer reports counts and control names only."""
    filled = parsed.get("filled", 0) if isinstance(parsed, dict) else 0
    if meta.kind == "protected_field" and filled and int(filled) != len(fills):
        # A partial date is a wrong date: report failure rather than a half-filled success.
        return json.dumps({"success": False, "error_type": "partial_fill", "filled_fields": int(filled),
                           "error": "Could not fill every birth-date part unambiguously; check the form "
                                    "or use browser_handoff for the user to finish it."})

    out = {"success": bool(filled), "filled_fields": int(filled), "backend": backend_name,
           "kind": meta.kind, "origin": page_origin}
    out["fields"] = sorted(f["token"] for f in fills)
    return json.dumps(out)
