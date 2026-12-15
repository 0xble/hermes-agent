"""Enrollment secrets must never survive the ordinary redaction opt-out.

Every detector runs on the unchanged input and contributes spans. Overlapping spans merge before a
single render, so a URI and the grouped seed it encloses are masked together regardless of order.
"""
import re

_FLAGS = re.I | re.ASCII
_SEED = r"(?:[a-z2-7]{4}(?:[ -][a-z2-7]{4}){3,}|[a-z2-7]{16,})=*"
# Literal escapes (\n, \t, \r) in serialized text count as whitespace boundaries.
_START = r"(?:(?<=\\[nrt])|(?<![a-z0-9_\\]))"
_URI = re.compile(r"otpauth://[^\s<>\"'`\\]+", _FLAGS)
_NAME = _START + r"secret\s*=(?!=)\s*(?:\\*[\"'])?"
_PARAM_SEED = re.compile(_NAME + r"(" + _SEED + r")(?![a-z0-9_])", _FLAGS)
# Opaque values only in URL query parameters, never source expressions such as secret=secret.
_QUERY = re.compile(r"(?<=[?&])secret=([^&\s\"'`<>,;#\\]+)", _FLAGS)
_CONTEXT = re.compile(r"setup[\s_-]*key|authenticator|totp|2fa", re.I)
_BASE32 = re.compile(r"(?:(?<=\\[nrt])|(?<![a-z2-7\\]))(" + _SEED + r")", _FLAGS)
_STRONG_CUE = re.compile(r"setup[\s_-]*key|authenticator", re.I)
_FACTOR = re.compile(r"2fa|totp|two[\s_-]*factor", re.I)
_ENROLL = re.compile(r"qr|scan|enroll|seed|setup|secret", re.I)


def enrollment_frame(labels: str) -> bool:
    """Whole-frame cue presence, so separate labels, metadata or Markdown never hide enrollment."""
    return bool(_STRONG_CUE.search(labels) or _URI.search(labels) or _PARAM_SEED.search(labels)
                or (_FACTOR.search(labels) and _ENROLL.search(labels))
                or (_CONTEXT.search(labels) and _BASE32.search(labels)))


def _spans(text: str) -> list[tuple[int, int]]:
    spans = [m.span() for m in _URI.finditer(text)]
    spans += [m.span(1) for pattern in (_PARAM_SEED, _QUERY) for m in pattern.finditer(text)]
    if _CONTEXT.search(text):
        spans += [m.span(1) for m in _BASE32.finditer(text)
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
