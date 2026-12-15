"""Enrollment secrets must never survive the ordinary redaction opt-out.

Every detector runs on the unchanged input and contributes spans. Overlapping spans merge before a
single render, so a URI and the grouped seed it encloses are masked together regardless of order.
"""
import re

_FLAGS = re.I | re.ASCII
_SEED = r"(?:[a-z2-7]{4}(?:[ -][a-z2-7]{4}){3,}|[a-z2-7]{16,})=*"
# Serialized text: a complete escape (\n, \t, \uff1a) is a boundary, and a span never starts inside one,
# so masking keeps every escape intact and the JSON valid.
_IN_ESCAPE = r"(?<!\\)(?<!\\u)(?<!\\u[0-9a-f])(?<!\\u[0-9a-f]{2})(?<!\\u[0-9a-f]{3})"
_AFTER_ESCAPE = r"(?<=\\[nrtbf])|(?<=\\u[0-9a-f]{4})"
_START = r"(?:" + _AFTER_ESCAPE + r"|" + _IN_ESCAPE + r"(?<![a-z0-9_]))"
_URI = re.compile(r"otpauth://[^\s<>\"'`\\]+", _FLAGS)
_NAME = _START + r"secret\s*=(?!=)\s*(?:\\*[\"'])?"
_PARAM_SEED = re.compile(_NAME + r"(" + _SEED + r")(?![a-z0-9_])", _FLAGS)
# Opaque values only in URL query parameters, never source expressions such as secret=secret.
_QUERY = re.compile(r"(?<=[?&])secret=([^&\s\"'`<>,;#\\]+)", _FLAGS)
_CONTEXT = re.compile(r"setup[\s_-]*key|authenticator|totp|2fa", re.I)
_BASE32 = re.compile(r"(?:" + _AFTER_ESCAPE + r"|" + _IN_ESCAPE + r"(?<![a-z2-7]))(" + _SEED + r")", _FLAGS)
_STRONG_CUE = re.compile(r"setup[\s_-]*key|authenticator", re.I)
_FACTOR = re.compile(r"2fa|totp|two[\s_-]*factor", re.I)
_ENROLL = re.compile(r"qr|scan|enroll|seed|setup|secret", re.I)


def _seed_like(value: str) -> bool:
    """Base32 seeds are single-case; camelCase source identifiers such as authenticationToken are not."""
    letters = re.sub(r"[^a-z]", "", value, flags=re.I)
    return letters.isupper() or letters.islower() or not letters


def _seeds(pattern: re.Pattern, text: str, start: int = 0, end: int | None = None):
    return (m for m in pattern.finditer(text, start, len(text) if end is None else end) if _seed_like(m.group(1)))


def enrollment_frame(labels: str) -> bool:
    """Whole-frame cue presence, so separate labels, metadata or Markdown never hide enrollment."""
    return bool(_STRONG_CUE.search(labels) or _URI.search(labels) or _QUERY.search(labels)
                or any(_seeds(_PARAM_SEED, labels))
                or (_FACTOR.search(labels) and _ENROLL.search(labels))
                or (_CONTEXT.search(labels) and any(_seeds(_BASE32, labels))))


def _spans(text: str) -> list[tuple[int, int]]:
    spans = [m.span() for m in _URI.finditer(text)]
    spans += [m.span(1) for m in _seeds(_PARAM_SEED, text)]
    spans += [m.span(1) for m in _QUERY.finditer(text)]
    if _CONTEXT.search(text):
        spans += [m.span(1) for m in _seeds(_BASE32, text)
                  if _CONTEXT.search(text, max(0, m.start() - 160), m.end() + 160)]
    return sorted(spans)


def redact_enrollment(text: str) -> str:
    out, cursor = [], 0
    for start, end in _spans(text):
        if start < cursor:  # Overlap: extend the span already rendered.
            cursor = max(cursor, end)
            continue
        out += [text[cursor:start], "[REDACTED]"]
        cursor = end
    return "".join(out) + text[cursor:]
