"""Bot-token redaction for every log line (message, args, tracebacks)."""
from __future__ import annotations

import logging
import re

# 123456789:AAH... (digits, colon, 20+ url-safe chars): also what appears in api.telegram.org/bot<token>/ URLs
TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{20,}")
MASK = "<token>"
_extra: set[str] = set()


def add_secret(value: str | None) -> None:
    if value and len(value) >= 8:
        _extra.add(value)


def redact(text: str) -> str:
    for s in _extra:
        if s in text:
            text = text.replace(s, MASK)
    return TOKEN_RE.sub(MASK, text)


class RedactingFormatter(logging.Formatter):
    """Redacts the finished line, so tracebacks are covered too."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def install(token: str | None = None) -> None:
    """Redact at record creation for every logger (also covers handlers we do not own, e.g. caplog)."""
    add_secret(token)
    old = logging.getLogRecordFactory()
    if getattr(old, "_stickerbot_redacting", False):
        return

    def factory(*a, **k):
        rec = old(*a, **k)
        try:
            msg = rec.getMessage()
            red = redact(msg)
            if red != msg:
                rec.msg, rec.args = red, None
            if rec.exc_info and rec.exc_info[0] is not None and not rec.exc_text:
                # pre-render the traceback (formatters reuse exc_text), masked, so every handler is covered
                rec.exc_text = redact(logging.Formatter().formatException(rec.exc_info))
        except Exception:  # noqa: BLE001 - never break logging
            pass
        return rec

    factory._stickerbot_redacting = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)
