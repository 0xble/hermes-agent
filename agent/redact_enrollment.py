"""Enrollment secrets must never survive the ordinary redaction opt-out."""
import re

_URI = re.compile(r"otpauth://[^\s<>\"'`\\]+", re.I)
_SEED = r"(?:[a-z2-7]{4}(?:[ -][a-z2-7]{4}){3,}|[a-z2-7]{16,})=*"
_PARAM = re.compile(r"(\bsecret\s*=\s*(?:\\*[\"'])?)(?:" + _SEED + r"|(?<==)[^&\s\"'`<>,;#\\]+)", re.I | re.ASCII)
_CONTEXT = re.compile(r"setup[\s_-]*key|authenticator|totp|2fa", re.I)
_BASE32 = re.compile(r"(?:\\[nrt]|(?<![a-z2-7]))(" + _SEED + r")", re.I | re.ASCII)
_FRAME = re.compile(r"setup[\s_-]*key|authenticator|(?:2fa|totp).{0,40}(?:setup|enroll|qr|seed|key)", re.I)


def enrollment_frame(labels: str) -> bool:
    return bool(_FRAME.search(labels) or _URI.search(labels) or _PARAM.search(labels) or
                (_CONTEXT.search(labels) and _BASE32.search(labels)))


def redact_enrollment(text: str) -> str:
    text = _URI.sub("[REDACTED]", text)
    text = _PARAM.sub(r"\1[REDACTED]", text)
    if not _CONTEXT.search(text):
        return text

    def mask(match: re.Match) -> str:
        start, end = match.span()
        if _CONTEXT.search(text, max(0, start - 160), end + 160):
            return text[start:match.start(1)] + "[REDACTED]"
        return match.group()

    return _BASE32.sub(mask, text)
