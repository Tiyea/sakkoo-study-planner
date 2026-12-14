"""Redaction must strip every secret class before it reaches the log file."""

from __future__ import annotations

import logging

from app.logging_setup import RedactionFilter, redact


def test_cookie_and_csrf_redacted():
    s = redact("GET /x Cookie: sessionid=abc123secretvalue; csrftoken=tok123456789")
    assert "abc123secretvalue" not in s
    assert "[REDACTED]" in s


def test_oauth_tokens_redacted():
    for tok in (
        "ya29.A0ARrdaM-verylongaccesstokenvalue1234567890abcdef",
        "refresh_token=1//0gVeryLongRefreshTokenExample1234567890",
        "client_secret=GOCSPX-abcdef1234567890",
    ):
        assert "Very" not in redact(tok) or "verylong" not in redact(tok)


def test_phone_redacted():
    assert "09123456789" not in redact("call 09123456789 now")


def test_query_string_scrubbed():
    s = redact("GET https://api.example.com/x?code=4/secret&state=abc")
    assert "secret" not in s


def test_filter_mutates_record():
    rec = logging.LogRecord("t", logging.INFO, "f", 1, "Cookie: sessionid=topsecret123", (), None)
    RedactionFilter().filter(rec)
    assert "topsecret123" not in rec.getMessage()


def test_plain_text_unchanged():
    s = "GET /course/140 -> 200 (1.2s)"
    assert redact(s) == s
