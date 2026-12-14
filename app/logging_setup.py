"""Logging setup with secret redaction (CLAUDE.md §3).

Rotating file at logs/app.log + readable console. A filter scrubs
cookies, tokens, CSRF values, client secrets, phone numbers and
query strings before anything reaches disk.
"""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler

from . import paths

# Patterns whose *values* must never be logged.
_SECRET_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)(Cookie\s*[:=]\s*)([^\s;\"']+)"),
    re.compile(r"(?i)(csrftoken|csrfmiddlewaretoken|csrf)[\"'=:\s]+[A-Za-z0-9\-_]{8,}"),
    re.compile(
        r"(?i)(access_token|refresh_token|id_token|client_secret|client_id)"
        r"[\"'=:\s]+[A-Za-z0-9\-_.]{8,}"
    ),
    re.compile(r"ya29\.[A-Za-z0-9\-_.]+"),  # Google access token prefix
    re.compile(r"(?i)(Authorization\s*[:=]\s*Bearer\s+)(\S+)"),
    re.compile(r"(?i)(sessionid|session)[\"'=:\s]+[A-Za-z0-9\-_.]{8,}"),
    re.compile(r"09\d{9}"),  # Iranian phone numbers
    re.compile(r"(?i)(code=[A-Za-z0-9\-_/]{10,})"),  # OAuth auth codes
]

_QUERY_RE = re.compile(r"(\?)[^\s\"']+")
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9\-_.]{60,}")


def redact(text: str) -> str:
    """Best-effort scrubbing of a log string."""
    t = text
    for pat in _SECRET_PATTERNS:
        t = (
            pat.sub(lambda m: m.group(1) + "[REDACTED]", t)  # noqa: SIM108
            if pat.groups >= 2
            else pat.sub("[REDACTED]", t)
        )
    t = _QUERY_RE.sub("?[REDACTED-QS]", t)
    t = _LONG_TOKEN_RE.sub(lambda m: m.group(0) if len(m.group(0)) < 200 else "[REDACTED]", t)
    return t


class RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            clean = redact(msg)
            if clean != msg:
                record.msg = clean
                record.args = ()
            if isinstance(record.exc_text, str):
                record.exc_text = redact(record.exc_text)
        except Exception:
            pass  # never break logging
        return True


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    paths.ensure_dirs()
    root = logging.getLogger()
    root.setLevel(level)
    if any(getattr(h, "_sakkoo", False) for h in root.handlers):
        return root  # already configured (tests)

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    fh = RotatingFileHandler(paths.LOG_PATH, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.addFilter(RedactionFilter())
    fh._sakkoo = True  # type: ignore[attr-defined]

    ch = logging.StreamHandler()
    ch.setFormatter(logging.Formatter("%(levelname)-7s %(name)s: %(message)s"))
    ch.addFilter(RedactionFilter())
    ch._sakkoo = True  # type: ignore[attr-defined]

    root.addHandler(fh)
    root.addHandler(ch)
    return root


def get(name: str) -> logging.Logger:
    return logging.getLogger(name)
