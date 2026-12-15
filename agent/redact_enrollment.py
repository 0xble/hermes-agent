"""Enrollment secrets must never survive the ordinary redaction opt-out.

Every detector runs on the unchanged input and contributes spans. Overlapping spans merge before a
single render, so a URI and the grouped seed it encloses are masked together regardless of order.
"""
import re

_FLAGS = re.I | re.ASCII


# A seed is any case. The complete grouped value is taken first, so no tail group is left exposed; an adjoining
# 4-letter prose word may be masked with it, which only over-masks. _literal decides whether a match in source
# text is a value or an identifier.
# Whitespace, raw (including Unicode spaces) or JSON-escaped. A seed may be wrapped or grouped by any of it.
_SPACE = r"\s\u0085\u00a0\u1680\u2000-\u200b\u2028\u2029\u202f\u205f\u3000"
_UWS = (r"(?:[" + _SPACE + r"]|\\[nrt]|\\u(?:0009|000a|000d|0020|0085|00a0|1680|200[0-9ab]|202[89f]|205f|3000))")
# Any run of whitespace, so an indented or re-wrapped continuation still joins its groups.
_GSEP = r"(?:" + _UWS + r"|-)+"
_MIXED = r"[a-z2-7]{16,}=*"
# A 4-letter cue word before the first group stays visible, so the redaction keeps its context.
_ANY = r"(?:(?!(?:totp|seed)" + _GSEP + r")[a-z2-7]{4}(?:" + _GSEP + r"[a-z2-7]{4}){3,}|[a-z2-7]{16,})=*"
# A seed ends at a non-identifier character. Only in source text does a directly following call, index or
# attribute access mark an expression instead; prose and frame labels keep punctuation as a boundary.
# A trailing underscore closes Markdown emphasis in prose (_SEED_) unless an identifier character follows it.
_END_PROSE = r"(?![a-z0-9]|_[a-z0-9])"
_END_SOURCE = r"(?![a-z0-9_(\[]|\.[a-z_])"
# Serialized text: a complete escape (\n, \t, \uff1a) is a boundary, and a span never starts inside one,
# so masking keeps every escape intact and the JSON valid.
_IN_ESCAPE = r"(?<!\\)(?<!\\u)(?<!\\u[0-9a-f])(?<!\\u[0-9a-f]{2})(?<!\\u[0-9a-f]{3})"
_AFTER_ESCAPE = r"(?<=\\[nrtbf])|(?<=\\u[0-9a-f]{4})"
_START = r"(?:" + _AFTER_ESCAPE + r"|" + _IN_ESCAPE + r"(?<![a-z0-9_]))"
# Between or after cue words.
_WS = r"(?:[" + _SPACE + r"_-]|\\[nrt]|\\u[0-9a-f]{4})*"
_SEP = r"(?:[" + _SPACE + r":=]|\\[nrt]|\\u[0-9a-f]{4})*"
_URI = re.compile(r"otpauth://[^\s<>\"'`\\]+", _FLAGS)
_NAME = _START + r"secret" + _UWS + r"*=(?!=)" + _UWS + r"*"
# A quoted literal is a value, whatever its case; the closing quote bounds it.
_PARAM_QUOTED = re.compile(_NAME + r"\\*[\"']((?:[a-z2-7]{4}" + _GSEP + r"){3,}[a-z2-7]{4}=*|" + _MIXED + r")(?=\\*[\"'])",
                           _FLAGS)
_PARAM_BARE = {end: re.compile(_NAME + r"(?!\\*[\"'])(" + _ANY + r")" + end, _FLAGS) for end in (_END_PROSE, _END_SOURCE)}
# Opaque values only in URL query parameters, never source expressions such as secret=secret.
_QUERY = re.compile(r"(?<=[?&])secret=([^&\s\"'`<>,;#\\]+)", _FLAGS)
_CONTEXT = re.compile(r"setup" + _WS + r"key|authenticator|totp|2fa", re.I)
_BASE32 = {end: re.compile(r"(?:" + _AFTER_ESCAPE + r"|" + _IN_ESCAPE + r"(?<![a-z2-7]))(" + _ANY + r")" + end, _FLAGS)
           for end in (_END_PROSE, _END_SOURCE)}
# Directly labelled keys accept mixed case.
_LABELLED = {end: re.compile(r"(?:setup|secret|totp|authenticator)" + _WS + r"(?:key|secret|seed)" + _SEP + r"\\*[\"']?("
                             + _ANY + r")" + end, _FLAGS) for end in (_END_PROSE, _END_SOURCE)}
_STRONG_CUE = re.compile(r"setup" + _WS + r"key|authenticator", re.I)
_FACTOR = re.compile(r"2fa|totp|two" + _WS + r"factor", re.I)
_ENROLL = re.compile(r"qr|scan|enroll|seed|setup|secret", re.I)


def _literal(text: str, start: int, end: int, source: bool) -> bool:
    """Outside source text every match is a value. In source text a quoted value is a literal, and an unquoted value
    of any case is an identifier unless it carries a Base32 digit, since identifiers rarely carry 2-7."""
    if not source or (start and text[start - 1] in "\"'"):
        return True
    return re.search(r"[2-7]", text[start:end]) is not None


def _value_spans(pattern: re.Pattern, text: str, source: bool, near_context: bool = False) -> list[tuple[int, int]]:
    return [m.span(1) for m in pattern.finditer(text) if _literal(text, *m.span(1), source)
            and (not near_context or _CONTEXT.search(text, max(0, m.start() - 160), m.end() + 160))]


def enrollment_frame(labels: str) -> bool:
    """Whole-frame cue presence, so separate labels, metadata or Markdown never hide enrollment."""
    return bool(_STRONG_CUE.search(labels) or _URI.search(labels) or _QUERY.search(labels)
                or _PARAM_QUOTED.search(labels) or _PARAM_BARE[_END_PROSE].search(labels)
                or (_FACTOR.search(labels) and _ENROLL.search(labels))
                or bool(_value_spans(_LABELLED[_END_PROSE], labels, False))
                or (_CONTEXT.search(labels) is not None and bool(_value_spans(_BASE32[_END_PROSE], labels, False))))


def _spans(text: str, source: bool) -> list[tuple[int, int]]:
    spans = [m.span() for m in _URI.finditer(text)]
    for pattern in (_PARAM_QUOTED, _QUERY):
        spans += [m.span(1) for m in pattern.finditer(text)]
    end = _END_SOURCE if source else _END_PROSE
    spans += _value_spans(_PARAM_BARE[end], text, source) + _value_spans(_LABELLED[end], text, source)
    if _CONTEXT.search(text):
        spans += _value_spans(_BASE32[end], text, source, near_context=True)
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