"""Tiny localhost listener that catches the OAuth redirect (SPEC §8).

Runs on http://127.0.0.1:8577 for the duration of one sign-in attempt, then
shuts down. It must keep serving through the browser's incidental requests
(favicon, keep-alive probes, preflight) until the real /oauth2callback GET
lands — that's why it's serve_forever with a shutdown-on-callback, not
handle_request (which returns after the FIRST connection of any kind).
A fresh sign-in attempt starts a fresh server; pending state never gets stuck.
"""

from __future__ import annotations

import contextlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from ..logging_setup import get
from .client import REDIRECT_PORT, finish_oauth, oauth_state

log = get("gcal.oauth")

_OK = b"""<!doctype html><title>Connected</title><body style="font-family:sans-serif;text-align:center;padding-top:4em">
<h2>Google connected &#10003;</h2><p>You can close this tab and return to the planner.</p></body>"""
_FAIL = b"""<!doctype html><title>Sign-in failed</title><body style="font-family:sans-serif;text-align:center;padding-top:4em">
<h2>Sign-in failed</h2><p>Go back to the planner and press Connect again.</p></body>"""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive so the browser can reuse the socket

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path != "/oauth2callback":
            self._respond(404, b"not found")
            return
        q = parse_qs(urlparse(self.path).query)
        try:
            if "error" in q:
                raise ValueError(q["error"][0])
            finish_oauth(q["code"][0], q["state"][0])
            body = _OK
        except Exception as e:  # noqa: BLE001
            log.warning("oauth callback failed: %s", e)
            oauth_state.error = str(e)
            oauth_state.done.set()
            body = _FAIL
        self._respond(200, body)
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def _respond(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        with contextlib.suppress(BrokenPipeError):
            self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:  # quiet
        pass


def listen_once(timeout: int = 300) -> threading.Thread:
    """Serve until the callback arrives (or timeout). Returns the thread."""
    server = ThreadingHTTPServer(("127.0.0.1", REDIRECT_PORT), _Handler)
    server.daemon_threads = True

    def _expire() -> None:
        if oauth_state.done.wait(timeout):
            return  # callback finished — shutdown already triggered
        oauth_state.error = "sign-in timed out — press Connect to retry"
        oauth_state.done.set()
        server.shutdown()

    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    t.start()
    threading.Thread(target=_expire, daemon=True).start()
    log.info("oauth listener up on 127.0.0.1:%s", REDIRECT_PORT)
    return t
