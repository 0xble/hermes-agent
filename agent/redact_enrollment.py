"""Enrollment secrets must never survive the ordinary redaction opt-out.

Every detector runs on the unchanged input and contributes spans. Overlapping spans merge before a
single render, so a URI and the grouped seed it encloses are masked together regardless of order.
"""
import re

_FLAGS = re.I | re.ASCII


def _cased(chars: str) -> str:
    return rf"{chars}{{4}}(?:[ -]{chars}{{4}}){{3,}}|{chars}{{16,}}"


# Base32 seeds are single-case. Matching each case on its own keeps a grouped seed from absorbing an
# adjoining prose word ("ABCD EFGH 2345 67AB here") and keeps camelCase identifiers out.
_UPPER = _cased("[A-Z2-7]")
_SEED = r"(?-i:" + _UPPER + "|" + _cased("[a-z2-7]") + r")=*"
_MIXED = r"[a-z2-7]{16,}=*"
# Contextual and labelled values may be any case. Single-case alternatives come first so a grouped seed does not
# absorb an adjoining prose word; _literal then decides whether an unquoted match is a value or an identifier.
_ANY = _SEED + r"|" + _cased("[a-z2-7]") + r"=*"
# A seed ends at a non-identifier character. A directly following call, index or attribute access marks
# a source expression instead.
_END = r"(?![a-z0-9_(\[]|\.[a-z_])"
# Serialized text: a complete escape (\n, \t, \uff1a) is a boundary, and a span never starts inside one,
# so masking keeps every escape intact and the JSON valid.
_IN_ESCAPE = r"(?<!\\)(?<!\\u)(?<!\\u[0-9a-f])(?<!\\u[0-9a-f]{2})(?<!\\u[0-9a-f]{3})"
_AFTER_ESCAPE = r"(?<=\\[nrtbf])|(?<=\\u[0-9a-f]{4})"
_START = r"(?:" + _AFTER_ESCAPE + r"|" + _IN_ESCAPE + r"(?<![a-z0-9_]))"
_SEP = r"(?:\s|[:=]|\\[nrt]|\\u[0-9a-f]{4})*"
_URI = re.compile(r"otpauth://[^\s<>\"'`\\]+", _FLAGS)
_NAME = _START + r"secret\s*=(?!=)\s*"
# A quoted literal is a value, whatever its case; the closing quote bounds it.
_PARAM_QUOTED = re.compile(_NAME + r"\\*[\"']((?:[a-z2-7]{4}[ -]){3,}[a-z2-7]{4}=*|" + _MIXED + r")(?=\\*[\"'])",
                           _FLAGS)
_PARAM_BARE = re.compile(_NAME + r"(?!\\*[\"'])(" + _SEED + r")" + _END, _FLAGS)
# Source files: an unquoted lowercase value is an identifier, never a literal seed.
_PARAM_BARE_SOURCE = re.compile(_NAME + r"(?!\\*[\"'])((?-i:" + _UPPER + r")=*)" + _END, _FLAGS)
# Opaque values only in URL query parameters, never source expressions such as secret=secret.
_QUERY = re.compile(r"(?<=[?&])secret=([^&\s\"'`<>,;#\\]+)", _FLAGS)
_CONTEXT = re.compile(r"setup[\s_-]*key|authenticator|totp|2fa", re.I)
_BASE32 = re.compile(r"(?:" + _AFTER_ESCAPE + r"|" + _IN_ESCAPE + r"(?<![a-z2-7]))(" + _ANY + r")" + _END, _FLAGS)
# Directly labelled keys accept mixed case.
_LABELLED = re.compile(r"(?:setup|secret|totp|authenticator)[\s_-]*(?:key|secret|seed)" + _SEP + r"\\*[\"']?("
                       + _ANY + r")" + _END, _FLAGS)
_STRONG_CUE = re.compile(r"setup[\s_-]*key|authenticator", re.I)
_FACTOR = re.compile(r"2fa|totp|two[\s_-]*factor", re.I)
_ENROLL = re.compile(r"qr|scan|enroll|seed|setup|secret", re.I)


def _literal(text: str, start: int, end: int, source: bool) -> bool:
    """A quoted value is a literal. Unquoted, a mixed-case value needs a Base32 digit, since camelCase identifiers
    rarely carry 2-7, and in source text a lowercase value without one is an identifier, as for ``secret=``."""
    if start and text[start - 1] in "\"'":
        return True
    value = text[start:end]
    digit = re.search(r"[2-7]", value) is not None
    if value != value.upper() and value != value.lower():
        return digit
    return digit or not (source and value == value.lower())


def _value_spans(pattern: re.Pattern, text: str, source: bool, near_context: bool = False) -> list[tuple[int, int]]:
    return [m.span(1) for m in pattern.finditer(text) if _literal(text, *m.span(1), source)
            and (not near_context or _CONTEXT.search(text, max(0, m.start() - 160), m.end() + 160))]


def enrollment_frame(labels: str) -> bool:
    """Whole-frame cue presence, so separate labels, metadata or Markdown never hide enrollment."""
    return bool(_STRONG_CUE.search(labels) or _URI.search(labels) or _QUERY.search(labels)
                or _PARAM_QUOTED.search(labels) or _PARAM_BARE.search(labels)
                or (_FACTOR.search(labels) and _ENROLL.search(labels))
                or bool(_value_spans(_LABELLED, labels, False))
                or (_CONTEXT.search(labels) is not None and bool(_value_spans(_BASE32, labels, False))))


def _spans(text: str, source: bool) -> list[tuple[int, int]]:
    spans = [m.span() for m in _URI.finditer(text)]
    for pattern in (_PARAM_QUOTED, _PARAM_BARE_SOURCE if source else _PARAM_BARE, _QUERY):
        spans += [m.span(1) for m in pattern.finditer(text)]
    spans += _value_spans(_LABELLED, text, source)
    if _CONTEXT.search(text):
        spans += _value_spans(_BASE32, text, source, near_context=True)
    return sorted(spans)


def redact_enrollment(text: str, *, source: bool = False) -> str:
    """``source``: the text is known source code, so an unquoted lowercase ``secret=`` value is an identifier."""
    out, cursor = [], 0
    for start, end in _spans(text, source):
        if start < cursor:  # Overlap: extend the span already rendered.
            cursor = max(cursor, end)
            continue
        out += [text[cursor:start], "[REDACTED]"]
        cursor = end
    return "".join(out) + text[cursor:]