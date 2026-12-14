"""Retryable Google connection test (SPEC §8).

Checks the OAuth/API hosts in order, returns per-step results so the UI
can show *which* step failed. Unlimited retries; short timeouts.
"""

from __future__ import annotations

import socket
import ssl
import time
from dataclasses import dataclass, field

import requests

from ..logging_setup import get

log = get("gcal.test")

HOSTS = [
    ("accounts.google.com", "Google sign-in"),
    ("oauth2.googleapis.com", "token exchange"),
    ("www.googleapis.com", "Calendar API"),
]
STEP_TIMEOUT = 10  # seconds per step


@dataclass
class StepResult:
    name: str
    host: str
    ok: bool
    detail: str
    ms: int


@dataclass
class ConnTestResult:
    ok: bool
    steps: list[StepResult] = field(default_factory=list)
    failed_at: str | None = None  # human label of first failing step
    used_proxy: bool = False

    def summary(self) -> str:
        if self.ok:
            return "Google reachable — sign-in should work."
        return f"Blocked at {self.failed_at} — try a different VPN/connection."


def _check(host: str, label: str, proxies: dict | None) -> StepResult:
    t0 = time.monotonic()
    # 1) DNS + TCP + TLS
    try:
        ip = socket.gethostbyname(host)
    except OSError:
        return StepResult(label, host, False, "DNS lookup failed", _ms(t0))
    try:
        with socket.create_connection((host, 443), timeout=STEP_TIMEOUT) as raw:
            ctx = ssl.create_default_context()
            with ctx.wrap_socket(raw, server_hostname=host):
                pass
    except TimeoutError:
        return StepResult(label, host, False, f"timeout reaching {ip or host}", _ms(t0))
    except ssl.SSLError as e:
        return StepResult(label, host, False, f"TLS error: {e.reason or e}", _ms(t0))
    except OSError as e:
        return StepResult(label, host, False, f"cannot connect: {e.strerror or e}", _ms(t0))
    # 2) real HTTPS request (through the proxy if set — that's the whole point)
    try:
        r = requests.head(f"https://{host}/", timeout=STEP_TIMEOUT, proxies=proxies)
        return StepResult(label, host, True, f"reachable (HTTP {r.status_code})", _ms(t0))
    except requests.exceptions.ProxyError as e:
        return StepResult(label, host, False, f"proxy error: {_short(e)}", _ms(t0))
    except requests.RequestException as e:
        return StepResult(label, host, False, f"HTTPS error: {_short(e)}", _ms(t0))


def _ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def _short(e: Exception) -> str:
    s = str(e)
    return s[:120] + "…" if len(s) > 120 else s


def test_connection(proxy_url: str | None = None) -> ConnTestResult:
    """Run the 3-step check. proxy_url like 'http://127.0.0.1:7897' or
    'socks5://127.0.0.1:1080', or None for direct/system."""
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    res = ConnTestResult(ok=False, used_proxy=bool(proxy_url))
    for host, label in HOSTS:
        step = _check(host, label, proxies)
        res.steps.append(step)
        log.info("gcal test %s (%s): %s — %s", label, host, "ok" if step.ok else "FAIL", step.detail)
        if not step.ok:
            res.failed_at = f"{label} ({host})"
            return res
    res.ok = True
    return res
