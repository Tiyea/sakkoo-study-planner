"""Google OAuth + Calendar service wrapper (SPEC §8).

Hard rules:
- Scope: calendar.app.created (least privilege) with fallback noted in UI.
- Tokens in secrets/token.json (0600), client_secret.json in secrets/.
- Only calendars this app created are touched; events are tagged and their
  ids stored in gcal_events before we ever update/delete them.
"""

from __future__ import annotations

import contextlib
import json
import threading
from dataclasses import dataclass

import requests

from .. import db
from ..logging_setup import get
from ..paths import CLIENT_SECRET_FILE, TIMEZONE, TOKEN_FILE

log = get("gcal")

SCOPES = ["https://www.googleapis.com/auth/calendar.app.created", "https://www.googleapis.com/auth/calendar"]
PREFERRED_SCOPE = SCOPES[0]

TOKEN_URI = "https://oauth2.googleapis.com/token"
REVOKE_URI = "https://oauth2.googleapis.com/revoke"
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
CAL_API = "https://www.googleapis.com/calendar/v3"

REDIRECT_HOST = "127.0.0.1"
REDIRECT_PORT = 8577
REDIRECT_URI = f"http://{REDIRECT_HOST}:{REDIRECT_PORT}/oauth2callback"
APP_TAG = {"sakkooPlanner": "1"}
CALENDAR_NAME = "Sakkoo Study"


class GCalError(Exception):
    """User-facing Google error."""


class Missing(GCalError):
    """The addressed event or calendar no longer exists."""


class Conflict(GCalError):
    """An insert with this event ID already reached Google."""


@dataclass
class GCalStatus:
    has_client_secret: bool
    has_token: bool
    calendar_id: str | None
    scope: str | None


# ------------------------------------------------------------------- state
def status() -> GCalStatus:
    creds = _load_creds_dict()
    return GCalStatus(
        has_client_secret=CLIENT_SECRET_FILE.exists(),
        has_token=bool(creds and creds.get("refresh_token")),
        calendar_id=db.get_setting("gcal_calendar_id"),
        scope=creds.get("scope") if creds else None,
    )


def _load_creds_dict() -> dict | None:
    try:
        return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def _save_creds_dict(d: dict) -> None:
    from ..paths import write_secret

    write_secret(TOKEN_FILE, json.dumps(d, indent=1))


def _client_cfg() -> dict:
    try:
        return json.loads(CLIENT_SECRET_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise GCalError("No client_secret.json. Follow the Setup guide to create one.") from e
    except json.JSONDecodeError as e:
        raise GCalError("client_secret.json is not valid JSON. Re-download it.") from e


def _proxies() -> dict | None:
    p = db.get_setting("gcal_proxy")
    return {"http": p, "https": p} if p else None


# ------------------------------------------------------------------- OAuth
class _OAuthState:
    """In-flight OAuth flow state so a new click always restarts cleanly."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.state: str | None = None
        self.error: str | None = None
        self.done = threading.Event()
        self.code: str | None = None

    def reset(self) -> None:
        with self.lock:
            self.state = None
            self.error = None
            self.code = None
            self.done.clear()


oauth_state = _OAuthState()


def build_auth_url(proxy: str | None = None) -> str:
    """Create the consent URL and arm the local redirect listener."""
    import secrets as _secrets
    import urllib.parse

    cfg = _client_cfg()["installed"]
    oauth_state.reset()
    oauth_state.state = _secrets.token_urlsafe(16)
    q = urllib.parse.urlencode(
        {
            "client_id": cfg["client_id"],
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": PREFERRED_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": oauth_state.state,
        }
    )
    return f"{AUTH_URI}?{q}"


def finish_oauth(code: str, state: str) -> None:
    """Exchange the auth code for tokens and store them (0600)."""
    if not oauth_state.state or state != oauth_state.state:
        raise GCalError("OAuth state mismatch — click Connect again.")
    cfg = _client_cfg()["installed"]
    try:
        r = requests.post(
            TOKEN_URI,
            data={
                "code": code,
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "redirect_uri": REDIRECT_URI,
                "grant_type": "authorization_code",
            },
            timeout=30,
            proxies=_proxies(),
        )
    except requests.RequestException as e:
        raise GCalError(f"Could not reach Google to finish sign-in: {e}") from e
    if r.status_code != 200:
        log.warning("token exchange failed: HTTP %s", r.status_code)
        raise GCalError("Google rejected the sign-in code. Click Connect to retry.")
    tok = r.json()
    if "refresh_token" not in tok:
        raise GCalError(
            "Google did not return a refresh token — revoke app access "
            "in your Google account and Connect again."
        )
    _save_creds_dict(
        {
            "refresh_token": tok["refresh_token"],
            "client_id": cfg["client_id"],
            "client_secret": cfg["client_secret"],
            "scope": tok.get("scope", PREFERRED_SCOPE),
        }
    )
    oauth_state.code = "ok"
    oauth_state.done.set()
    log.info("google sign-in complete; scope=%s", tok.get("scope"))


def _access_token() -> str:
    """Refresh and return a valid access token."""
    creds = _load_creds_dict()
    if not creds or not creds.get("refresh_token"):
        raise GCalError("Not signed in. Click Connect in Setup.")
    try:
        r = requests.post(
            TOKEN_URI,
            data={
                "refresh_token": creds["refresh_token"],
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
                "grant_type": "refresh_token",
            },
            timeout=30,
            proxies=_proxies(),
        )
    except requests.RequestException as e:
        raise GCalError(f"Could not reach Google (token refresh): {e}") from e
    if r.status_code != 200:
        log.warning("token refresh failed HTTP %s", r.status_code)
        raise GCalError("Google sign-in expired. Click Connect again.")
    return r.json()["access_token"]


def api(
    method: str, path: str, *, body: dict | None = None, params: dict | None = None, _retry: bool = True
) -> dict:
    """One authorized Calendar API call. Never logs tokens."""
    token = _access_token()
    url = CAL_API + path
    try:
        r = requests.request(
            method,
            url,
            json=body,
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            proxies=_proxies(),
        )
    except requests.RequestException as e:
        log.warning("gcal %s %s network error: %s", method, path, type(e).__name__)
        raise GCalError("Network error talking to Google Calendar — check VPN.") from e
    log.info("gcal %s %s -> %s", method, path, r.status_code)
    if r.status_code == 401 and _retry:
        return api(method, path, body=body, params=params, _retry=False)
    if r.status_code == 401:
        raise GCalError("Google rejected the token. Click Connect again.")
    if r.status_code in (404, 410):
        raise Missing("Calendar/event not found on Google.")
    if r.status_code == 409:
        raise Conflict("Event ID already exists.")
    if r.status_code >= 400:
        detail = ""
        with contextlib.suppress(Exception):
            detail = r.json()["error"]["message"]
        raise GCalError(f"Google API error {r.status_code}: {detail or path}")
    return r.json() if r.content else {}


# ------------------------------------------------------------------- calendar
def ensure_calendar() -> str:
    """Find-or-create 'Sakkoo Study'. Returns its id. Never touches others."""
    existing = db.get_setting("gcal_calendar_id")
    if existing:
        if existing == "primary":
            raise GCalError("Reconnect the dedicated Sakkoo Study calendar.")
        cal = api("GET", f"/calendars/{existing}")
        if cal.get("id") != existing or cal.get("summary") != CALENDAR_NAME:
            raise GCalError("Stored calendar does not match Sakkoo Study. Check the calendar in Setup.")
        return existing
    cal = api("POST", "/calendars", body={"summary": CALENDAR_NAME, "timeZone": TIMEZONE})
    cid = cal["id"]
    db.set_setting("gcal_calendar_id", cid)
    log.info("created calendar %s", cid)
    return cid


def create_event(
    calendar_id: str,
    summary: str,
    description: str,
    start_iso: str,
    end_iso: str,
    *,
    reminder: bool = True,
    color_id: str | None = None,
    block_id: str | None = None,
    event_id: str | None = None,
) -> dict:
    body: dict = {
        "summary": summary,
        "description": description,
        "start": {"dateTime": start_iso, "timeZone": TIMEZONE},
        "end": {"dateTime": end_iso, "timeZone": TIMEZONE},
        "extendedProperties": {"private": dict(APP_TAG, block=block_id or "")},
    }
    if event_id:
        body["id"] = event_id
    if reminder:
        body["reminders"] = {"useDefault": False, "overrides": [{"method": "popup", "minutes": 0}]}
    else:
        body["reminders"] = {"useDefault": False, "overrides": []}
    if color_id:
        body["colorId"] = color_id
    return api("POST", f"/calendars/{calendar_id}/events", body=body)


def delete_event(calendar_id: str, event_id: str) -> None:
    api("DELETE", f"/calendars/{calendar_id}/events/{event_id}")


def run_smoke_test() -> str:
    """Phase 0(b): ensure calendar, create one test event, delete it."""
    cid = ensure_calendar()
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    start = datetime.now(ZoneInfo(TIMEZONE)) + timedelta(hours=1)
    ev = create_event(
        cid,
        "Planner test -s",
        "connection smoke test",
        start.isoformat(),
        (start + timedelta(minutes=15)).isoformat(),
    )
    eid = ev["id"]
    got = api("GET", f"/calendars/{cid}/events/{eid}")
    if got.get("id") != eid:
        raise GCalError("Created event could not be read back.")
    delete_event(cid, eid)
    log.info("google smoke test passed (event %s created+deleted)", eid)
    return cid
