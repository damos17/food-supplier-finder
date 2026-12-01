"""Log and exception hygiene: never let an API key reach a log line.

2GIS takes the key as a `key=` query parameter, so the key is part of the URL
and ends up in access logs, HTTP client traces and exception messages.
Everything that formats a URL for humans goes through `mask_secrets()`.
"""

from __future__ import annotations

import re
from typing import Any

# key=<value> in a query string, plus common standalone secret param names.
_SECRET_PATTERNS = [
    (re.compile(r"(?i)\b(key|apikey|api_key|api-key|token|access_token|secret|password)=([^&\s\"'<>]+)"),
     r"\1=***REDACTED***"),
    # Bearer tokens
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}"), "Bearer ***REDACTED***"),
    # JSON-ish secrets
    (re.compile(r"(?i)(\"(?:api_key|apikey|key|token|secret|password)\"\s*:\s*)\"[^\"]*\""),
     r"\1\"***REDACTED***\""),
]


def mask_secrets(value: Any) -> Any:
    """Recursively mask secrets in strings, lists, tuples and dicts."""
    if isinstance(value, str):
        masked = value
        for pattern, replacement in _SECRET_PATTERNS:
            masked = pattern.sub(replacement, masked)
        return masked
    if isinstance(value, list):
        return [mask_secrets(item) for item in value]
    if isinstance(value, tuple):
        return tuple(mask_secrets(item) for item in value)
    if isinstance(value, dict):
        return {key: mask_secrets(item) for key, item in value.items()}
    return value


class MaskingFilter:
    """stdlib logging filter that masks secrets in every log record.

    Applied to the root logger, so it also covers uvicorn and httpx output.
    """

    def filter(self, record) -> bool:
        record.msg = mask_secrets(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: mask_secrets(v) for k, v in record.args.items()}
            else:
                record.args = tuple(mask_secrets(a) for a in record.args)
        return True


def install_masking_filter() -> None:
    """Install the masking filter on the root logger and its handlers."""
    import logging

    root = logging.getLogger()
    if not any(isinstance(f, MaskingFilter) for f in root.filters):
        root.addFilter(MaskingFilter())
    for handler in root.handlers:
        if not any(isinstance(f, MaskingFilter) for f in handler.filters):
            handler.addFilter(MaskingFilter())
