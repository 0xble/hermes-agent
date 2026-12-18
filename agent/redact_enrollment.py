"""Authenticator enrollment material is masked even when ordinary secret redaction is off.

Only structured forms are recognised: an ``otpauth://`` or ``otpauth-migration://`` URI (also percent-encoded inside
another URL), masked whole, and the value of a ``secret=`` URL query parameter. A setup key shown as free text has
no shape that separates it from ordinary text, so it is not guessed at here. Desktop capture of the vault app that
shows such keys is refused by window owner instead (``tools/computer_use/vault_guard.py``).

Both patterns stop at whitespace, quotes and backslashes, so masking JSON-serialized text keeps every escape and
the JSON itself intact.
"""
import re

_URI = re.compile(r"otpauth(?:-migration)?(?::|%3a)(?://|%2f%2f)[^\s<>\"'`\\]+", re.IGNORECASE)
# ``&`` may arrive HTML-escaped (``&amp;``) or JSON-escaped (``\u0026``).
_QUERY = re.compile(r"(?:(?<=[?&;])|(?<=\\u0026))secret=[^&\s\"'`<>,;#\\]+", re.IGNORECASE)


def redact_enrollment(text: str) -> str:
    lowered = text.lower()
    if "otpauth" not in lowered and "secret=" not in lowered:
        return text
    text = _URI.sub("[REDACTED]", text)
    return _QUERY.sub("secret=[REDACTED]", text)
