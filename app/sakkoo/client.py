"""Sakkoo HTTP client. HARD SAFETY RULES (CLAUDE.md §4):

- GET only, >= ~1.5 s between requests, browser User-Agent.
- Cookie is sent ONLY to sakkoo.ir — never stream.sakkoo.ir or elsewhere.
- Never call /api/video-watched/... — there is no code path for it.
- Never download video files/streams — we fetch only the 3 HTML page types.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import requests

from ..logging_setup import get
from ..paths import COOKIE_FILE, SAKKOO_BASE, read_secret, write_secret
from . import parsers
from .parsers import PackageCourse, ParsedSection, SidebarEntry

log = get("sakkoo")

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
MIN_DELAY = 1.5
TIMEOUT = 30


class SakkooError(Exception):
    """User-facing error — message says what happened and what to do."""


def package_url() -> str:
    """Build the package URL from the account holder's local configuration."""
    package_id = os.environ.get("SAKKOO_PACKAGE_ID", "").strip()
    if not re.fullmatch(r"[0-9]{1,18}", package_id) or int(package_id) < 1:
        raise SakkooError(
            "Set SAKKOO_PACKAGE_ID to the numeric ID in your Sakkoo package URL, then restart the app."
        )
    return f"{SAKKOO_BASE}/student/order-package/{package_id}/"


def video_player_url(video_id: int) -> str:
    """Canonical portal player, never a stream or a credential-bearing URL."""
    if type(video_id) is not int or video_id < 1:
        raise ValueError("This lesson does not have a Sakkoo video ID.")
    return f"{SAKKOO_BASE}/video-player/{video_id}/"


class SessionExpired(SakkooError):
    def __init__(self) -> None:
        super().__init__("Sakkoo session expired. Paste a fresh cookie in Setup.")


@dataclass
class FetchResult:
    url_path: str
    status: int
    html: str
    logged_in: bool
    final_url: str = ""  # where redirects landed — logged-out pages bounce to /login or /course


class SakkooClient:
    def __init__(
        self, cookie: str | None = None, delay: float = MIN_DELAY, session: requests.Session | None = None
    ) -> None:
        self._cookie = cookie if cookie is not None else read_secret(COOKIE_FILE)
        self.delay = delay
        self._last_req = 0.0
        self.s = session or requests.Session()
        self.s.headers.update(
            {
                "User-Agent": UA,
                "Accept-Language": "fa,en;q=0.8",
            }
        )

    # ------------------------------------------------------------ cookie mgmt
    @property
    def has_cookie(self) -> bool:
        return bool(self._cookie)

    def set_cookie(self, cookie: str) -> None:
        """Persist a new cookie (0600) and use it for this session."""
        cookie = cookie.strip()
        if cookie.lower().startswith("cookie:"):
            cookie = cookie.split(":", 1)[1].strip()
        if not cookie:
            raise SakkooError("Empty cookie. Paste the full Cookie header value.")
        write_secret(COOKIE_FILE, cookie)
        self._cookie = cookie
        log.info("sakkoo cookie updated")

    # ------------------------------------------------------------ requests
    def _throttle(self) -> None:
        wait = MIN_DELAY - (time.monotonic() - self._last_req)
        if wait > 0:
            time.sleep(wait)

    @staticmethod
    def _validate_url(url: str) -> None:
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc != "sakkoo.ir":
            raise SakkooError("Refused an unexpected Sakkoo destination. Check access in Setup.")
        if not re.fullmatch(
            r"/(?:student/order-package/\d+|course/\d+|video-player/\d+|login|student/login)/?",
            parsed.path,
        ):
            raise SakkooError("Refused a non-metadata Sakkoo page. Check access in Setup.")

    def get(self, url: str) -> FetchResult:
        """GET metadata only; validate and throttle every redirect and retry."""
        self._validate_url(url)
        if not self._cookie:
            raise SakkooError("No cookie saved. Paste your Cookie header in Setup.")
        original_path = urlparse(url).path
        for _hop in range(6):
            self._validate_url(url)
            path = urlparse(url).path  # no query strings or authenticated HTML in logs
            for attempt in range(3):
                self._throttle()
                t0 = time.monotonic()
                try:
                    r = self.s.get(
                        url, headers={"Cookie": self._cookie}, timeout=TIMEOUT, allow_redirects=False
                    )
                except requests.RequestException as e:
                    self._last_req = time.monotonic()
                    log.warning("GET %s network error (%s) attempt %d/3", path, type(e).__name__, attempt + 1)
                    if attempt == 2:
                        raise SakkooError(
                            "Could not reach sakkoo.ir. Check your connection and retry."
                        ) from e
                    time.sleep(2.0)
                    continue
                self._last_req = time.monotonic()
                break
            r.encoding = "utf-8"
            logged = parsers.is_logged_in(r.text)
            log.info("GET %s -> %s (%.1fs, logged_in=%s)", path, r.status_code, time.monotonic() - t0, logged)
            if r.status_code in (301, 302, 303, 307, 308):
                location = r.headers.get("Location")
                if not location:
                    raise SakkooError("Sakkoo returned an invalid redirect. Retry from Setup.")
                url = urljoin(url, location)
                continue
            if r.status_code != 200:
                raise SakkooError(f"sakkoo.ir returned {r.status_code} for {path}. Retry the sync.")
            return FetchResult(original_path, r.status_code, r.text, logged, url)
        raise SakkooError("Too many Sakkoo redirects. Check your session in Setup.")

    # ------------------------------------------------------------ page APIs
    def fetch_package(self) -> list[PackageCourse]:
        res = self.get(package_url())
        if not res.logged_in:
            raise SessionExpired()
        try:
            courses = parsers.parse_package(res.html)
        except ValueError as e:
            raise SakkooError(
                "Could not read the package courses. Library unchanged. "
                "Check package access in Sakkoo; if courses are visible, the parser needs updating."
            ) from e
        if not courses:
            raise SakkooError(
                "No courses could be read from the package page. Library unchanged. "
                "Check package access in Sakkoo; if courses are visible, the parser needs updating."
            )
        return courses

    def fetch_course(self, course_id: int) -> tuple[str, list[ParsedSection]]:
        res = self.get(f"{SAKKOO_BASE}/course/{course_id}/")
        if not res.logged_in:
            raise SessionExpired()
        try:
            title, sections = parsers.parse_course_page(res.html)
        except ValueError as e:
            raise SakkooError(
                "Could not read complete course contents. This course was not changed. "
                "Check its contents in Sakkoo and retry; the parser may need updating."
            ) from e
        if not sections or not any(s.videos for s in sections):
            raise SakkooError(
                "No videos could be read from the course page. This course was not changed. "
                "Check access in Sakkoo and retry."
            )
        return title, sections

    def fetch_player_sidebar(self, video_id: int) -> tuple[int | None, dict[int, SidebarEntry]]:
        """One player-page GET gives minutes for every video of that course.

        Player pages don't carry the `student/logout` marker even when logged
        in — the expired-session signal is a redirect AWAY from /video-player/
        (to /login or the course page). So we check the final URL, and as a
        belt-and-braces confirm the page actually has a sidebar."""
        res = self.get(video_player_url(video_id))
        if "/video-player/" not in urlparse(res.final_url).path:
            raise SessionExpired()
        return parsers.parse_player_page(res.html)

    def check_cookie(self) -> tuple[bool, str]:
        """Verify the saved cookie against the package page."""
        if not self._cookie:
            return False, "No cookie saved."
        try:
            res = self.get(package_url())
        except SakkooError as e:
            return False, str(e)
        if res.logged_in:
            return True, "Connected to Sakkoo."
        return False, "Cookie rejected — paste a fresh one."
