"""Snapshot post-processing for the browser tools: truncate-and-store of oversized
accessibility trees, model-boundary secret redaction, screenshot-path recovery.

Facade-owned state is read through ``_bt`` (``tools.browser_tool``, resolved per call) — no import cycle.
"""

import re
from typing import Any, Optional
from tools.browser_tool_origin import origin as _bt


_SCREENSHOT_PATH_PATTERNS = (
    r"Screenshot saved to ['\"](?P<path>/[^'\"]+?\.png)['\"]",
    r"Screenshot saved to (?P<path>/\S+?\.png)(?:\s|$)",
    r"(?P<path>/\S+?\.png)(?:\s|$)",
)


def _extract_screenshot_path_from_text(text: str) -> Optional[str]:
    """Extract a screenshot file path from agent-browser human-readable output."""
    if not text:
        return None

    for pattern in _SCREENSHOT_PATH_PATTERNS:
        match = re.search(pattern, text)
        if match:
            path = match.group("path").strip().strip("'\"")
            if path:
                return path
    return None


class SnapshotScopeError(ValueError):
    """The requested snapshot scope matched nothing, or is not a ref or role selector."""


_SCOPE_REF = re.compile(r"@?(?:ref=)?([a-z]*\d+(?:e\d+)?)")
_SCOPE_ROLE = re.compile(r'(\w[\w-]*)(?:\s+"([^"]*)")?')
_ROW_ROLE = re.compile(r'^\s*-?\s*(\w[\w-]*)\b(?:\s+"([^"]*)")?')
_REF_MARK = re.compile(r"\[(?:ref=)?@?[a-z]*\d+(?:e\d+)?\]")


def scope_snapshot(snapshot_text: str, scope: Optional[str]) -> str:
    """Narrow an accessibility tree to one subtree so a dialog's snapshot is not the whole page.

    ``scope`` is a ref (``@e5``) or a role selector (``dialog`` or ``dialog "Payment"``, name
    matched as a case-insensitive substring). Callers redact first, so the scoped text never
    holds anything the full snapshot would have masked. A scope that matches nothing raises
    instead of falling back to the whole page.
    """
    scope = (scope or "").strip()
    if not scope:
        return snapshot_text
    ref_match = _SCOPE_REF.fullmatch(scope)
    role_match = None if ref_match else _SCOPE_ROLE.fullmatch(scope)
    if ref_match is None and role_match is None:
        raise SnapshotScopeError(
            f"Unsupported scope {scope!r}: use a ref such as @e5 or a role such as dialog or "
            'dialog "Payment".')
    ref_pattern = (re.compile(r"\[(?:ref=)?@?" + re.escape(ref_match[1]) + r"\]")
                   if ref_match is not None else None)
    role_name = role_match[1].lower() if role_match is not None else ""
    name_part = (role_match[2] or "").lower() if role_match is not None else ""
    lines = snapshot_text.split("\n")
    blocks: list[str] = []
    end = -1
    for index, line in enumerate(lines):
        if index < end or not line.strip():
            continue
        if ref_pattern is not None:
            hit = ref_pattern.search(line) is not None
        else:
            row = _ROW_ROLE.match(line)
            hit = bool(row and row[1].lower() == role_name
                       and (not name_part or name_part in (row[2] or "").lower()))
        if not hit:
            continue
        base = len(line) - len(line.lstrip())
        end = index + 1
        while end < len(lines) and (not lines[end].strip() or len(lines[end]) - len(lines[end].lstrip()) > base):
            end += 1
        blocks.append("\n".join(lines[index:end]).rstrip())
        if ref_pattern is not None:
            break
    if not blocks:
        raise SnapshotScopeError(
            f"Scope {scope!r} matched nothing in the current snapshot. Take an unscoped snapshot to see the page.")
    return "\n".join(blocks)


def count_refs(snapshot_text: str) -> int:
    return len(_REF_MARK.findall(snapshot_text))


def _store_full_snapshot(snapshot_text: str) -> Optional[str]:
    """Write a full snapshot to cache/web and return its path (None on failure — best-effort).

    Mirrors ``web_tools._store_full_text``: cache/web is mounted read-only into
    remote backends, so read_file can page through the complete tree on any
    backend. The stored copy is force-redacted (page-rendered secrets must not
    hit disk unmasked) and named by content hash so identical snapshots dedupe.
    """
    from agent.incognito import is_incognito
    if is_incognito():
        return None
    try:
        import hashlib
        from hermes_constants import get_hermes_dir
        from agent.redact import redact_sensitive_text

        content = redact_sensitive_text(snapshot_text, force=True)
        if len(content) > _bt.MAX_STORED_SNAPSHOT_CHARS:
            content = (
                content[:_bt.MAX_STORED_SNAPSHOT_CHARS]
                + f"\n\n[... stored copy truncated at {_bt.MAX_STORED_SNAPSHOT_CHARS:,} chars "
                f"of {len(content):,} ...]"
            )
        from tools.spill_safety import ensure_spill_dir, write_text_exclusive

        cache_dir = get_hermes_dir("cache/web", "web_cache")
        ensure_spill_dir(cache_dir, private=False)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:10]
        path = cache_dir / f"browser-snapshot-{digest}.txt"
        # Deterministic filename in a well-known dir: refuse symlinks (lstat-unlink +
        # exclusive create); same-content re-snapshots legitimately overwrite. Not
        # private: cache/web is bind-mounted into remote backends' container UID.
        write_text_exclusive(path, content, private=False, overwrite=True)
        return str(path)
    except Exception as exc:
        _bt.logger.debug("Failed to store full browser snapshot: %s", exc)
        return None


def _truncate_snapshot(snapshot_text: str, max_chars: Optional[int] = None) -> str:
    """Truncate a snapshot at line boundaries (never mid-element) to ``max_chars``.

    Defaults to ``browser.snapshot_threshold``. The full snapshot is stored to
    cache/web and the appended note tells the agent how to page through it
    with read_file — element refs beyond the cut are in the file, not lost.
    """
    if max_chars is None:
        max_chars = _bt.get_browser_snapshot_threshold()
    if len(snapshot_text) <= max_chars:
        return snapshot_text

    stored_path = _store_full_snapshot(snapshot_text)
    if stored_path:
        # Agent-visible path: read_file runs inside the active backend (#72389).
        from terminal_backends.credential_files import to_agent_visible_cache_path
        stored_path = to_agent_visible_cache_path(stored_path, fallback_to_host=False)

    lines = snapshot_text.split('\n')
    result: list[str] = []
    chars = 0
    # Reserve space for the truncation note (the stored-path variant is the
    # longer of the two). Clamp so tiny max_chars values still keep content.
    reserve = min(110 + len(stored_path or ""), max_chars // 2)
    for line in lines:
        if chars + len(line) + 1 > max_chars - reserve:
            break
        result.append(line)
        chars += len(line) + 1
    remaining = len(lines) - len(result)
    if remaining > 0:
        if stored_path:
            next_line = len(result) + 1
            result.append(
                f'\n[... {remaining} more lines truncated — full snapshot: '
                f'read_file path="{stored_path}" offset={next_line} limit=200]'
            )
        else:
            result.append(f'\n[... {remaining} more lines truncated, use browser_snapshot for full content]')
    return '\n'.join(result)


def _redact_browser_output(value: Any, *,
                           vault_tab: str | None = None, vault_origin: str = "", _depth: int = 0) -> Any:
    """Redact browser data under the active tab/origin rule.

    ``_depth`` stops a page-controlled tree from raising RecursionError. The
    unread remainder is replaced, not returned raw.
    """
    from agent.redact import (
        REDACT_WALK_DEPTH_MARKER,
        REDACT_WALK_MAX_DEPTH,
        redact_sensitive_text,
    )

    if _depth >= REDACT_WALK_MAX_DEPTH:
        return REDACT_WALK_DEPTH_MARKER
    if isinstance(value, str):
        return redact_sensitive_text(value, force=True,
                                     vault_tab=vault_tab, vault_origin=vault_origin)
    if isinstance(value, list):
        return [_redact_browser_output(item, vault_tab=vault_tab, vault_origin=vault_origin, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_browser_output(item, vault_tab=vault_tab, vault_origin=vault_origin, _depth=_depth + 1) for item in value)
    if isinstance(value, dict):
        return {
            _redact_browser_output(key, vault_tab=vault_tab, vault_origin=vault_origin, _depth=_depth + 1):
            _redact_browser_output(item, vault_tab=vault_tab, vault_origin=vault_origin, _depth=_depth + 1)
            for key, item in value.items()
        }
    from agent.redact import redact_registered_vault_number
    return redact_registered_vault_number(value, tab=vault_tab, origin=vault_origin)
