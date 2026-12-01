# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Log and exception hygiene: never let an API key reach a log line.

2GIS takes the key as a `key=` query parameter, so the key is part of the URL
and ends up in access logs, HTTP client traces and exception messages.
Everything that formats a URL for humans goes through `mask_secrets()`.

Masking is applied at the LogRecord factory level, NOT with logger filters.
A filter attached to a logger only sees records emitted by that logger;
records that bubble up from a child logger (httpx, uvicorn, our own
adapters) bypass it entirely and leak the secret. The factory runs for every
record that exists, whatever logger created it.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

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


class MaskingRecordFactory:
    """LogRecord factory that masks secrets in every record.

    Installed once, globally: every logger - ours, httpx, uvicorn, asyncio -
    goes through it. This is the only approach that cannot be bypassed by a
    record propagating up from a child logger.

    Plain callable, not a subclass: `logging.LogRecordFactory` is only a
    type alias in the stubs and does not exist at runtime.
    """

    def __init__(self, factory: Callable[..., logging.LogRecord] | None = None) -> None:
        self._factory = factory or logging.getLogRecordFactory()

    def __call__(self, *args: Any, **kwargs: Any) -> logging.LogRecord:
        record = self._factory(*args, **kwargs)
        record.msg = mask_secrets(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {key: mask_secrets(value) for key, value in record.args.items()}
            else:
                record.args = tuple(mask_secrets(arg) for arg in record.args)
        return record


class MaskingFilter(logging.Filter):
    """Handler-level filter, kept as defence in depth.

    The record factory already masks the message; this also covers records
    mutated after creation (a formatter or a third-party library setting
    record.msg directly before emitting).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = mask_secrets(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {key: mask_secrets(value) for key, value in record.args.items()}
            else:
                record.args = tuple(mask_secrets(arg) for arg in record.args)
        return True


_installed = False


def install_masking_filter() -> None:
    """Install secret masking globally.

    Call this AFTER logging is configured: the handler filter pass needs the
    handlers to exist.
    """
    global _installed

    if not _installed:
        logging.setLogRecordFactory(MaskingRecordFactory(logging.getLogRecordFactory()))
        _installed = True

    root = logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(f, MaskingFilter) for f in handler.filters):
            handler.addFilter(MaskingFilter())

    # Child loggers with their own handlers need it too.
    for logger in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(logger, logging.Logger):
            for handler in logger.handlers:
                if not any(isinstance(f, MaskingFilter) for f in handler.filters):
                    handler.addFilter(MaskingFilter())


def quiet_third_party_loggers() -> None:
    """Silence chatty third-party loggers that log full URLs.

    httpx logs the complete request URL at INFO, and that URL carries the
    2GIS key. The record factory masks it, but the line is still noise: at
    WARNING the key never reaches the log at all.
    """
    for name in ("httpx", "httpcore", "httpx._client"):
        logging.getLogger(name).setLevel(logging.WARNING)


__all__ = ["mask_secrets", "install_masking_filter", "MaskingFilter",
           "MaskingRecordFactory", "quiet_third_party_loggers"]
