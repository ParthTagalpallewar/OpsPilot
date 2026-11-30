"""Redact common sensitive strings from evidence and model inputs."""

import re

EMAIL = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
CVV = re.compile(r"(?i)(\b(?:cvv|cvc|card_cvv)\b\s*[=:]\s*)\S+")
BEARER = re.compile(r"(?i)\bBearer[ \t]+[a-z0-9._~+/=-]{12,}")
SECRET = re.compile(
    r"(?i)(\b(?:password|token|authorization|api[_-]?key)\b\s*[=:]\s*)\S+"
)


def redact_excerpt(value: str) -> str:
    value = EMAIL.sub("[redacted email]", value)
    value = CARD.sub("[redacted card number]", value)
    value = CVV.sub(r"\1[redacted]", value)
    value = BEARER.sub("Bearer [redacted]", value)
    value = SECRET.sub(r"\1[redacted]", value)
    return " ".join(value.split())[:2000]
