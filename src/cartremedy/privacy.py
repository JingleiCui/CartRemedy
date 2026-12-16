"""Redaction for persisted and exported local traces."""

import re

_SECRET = re.compile(r"(?i)\b(Bearer|api[_ -]?key|password|secret)\s*[:=]?\s+[\w.\-]+")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}\b")
_HIDDEN = {"thinking", "reasoning_content", "authorization", "api_key", "access_token", "images", "image_base64"}


def redact(value):
    if isinstance(value, dict):
        return {key: redact(entry) for key, entry in value.items() if key.lower() not in _HIDDEN}
    if isinstance(value, list):
        return [redact(entry) for entry in value]
    if isinstance(value, str):
        return _EMAIL.sub("[email]", _SECRET.sub(r"\1 [redacted]", value))
    return value

