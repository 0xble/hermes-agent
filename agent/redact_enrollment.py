"""Enrollment secrets must never survive the ordinary redaction opt-out."""
import re

_URI = re.compile(r"otpauth://[^\s<>\"'`\\]+", re.I)
_PARAM = re.compile(r"(\bsecret\s*=\s*(?:\\*[\"'])?)[^&\s\"'`<>,;#\\]+", re.I)
_CONTEXT = re.compile(r"setup[\s_-]*key|authenticator|totp|2fa", re.I)
_BASE32 = re.compile(r"(?<![a-z2-7])(?:[a-z2-7]{4}(?:[ -][a-z2-7]{4}){3,}|[a-z2-7]{16,})=*", re.I | re.ASCII)


def redact_enrollment(text: str) -> str:
    text = _URI.sub("[REDACTED]", text)
    text = _PARAM.sub(r"\1[REDACTED]", text)
    if not _CONTEXT.search(text):
        return text

    def mask(match: re.Match) -> str:
        start, end = match.span()
        if _CONTEXT.search(text, max(0, start - 160), end + 160):
            return "[REDACTED]"
        return match.group()

    return _BASE32.sub(mask, text)