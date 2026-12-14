"""Google connection endpoints: secret upload, OAuth start/finish, proxy,
test-event smoke test. All retryable, none lock out (SPEC §8)."""

from __future__ import annotations

from fastapi import APIRouter, File, Form, Request, UploadFile

from .. import db
from ..gcal import client as gcal
from ..gcal.client import GCalError
from ..gcal.oauth_server import listen_once
from ..paths import CLIENT_SECRET_FILE, write_secret

router = APIRouter()


@router.post("/api/google/secret")
async def upload_secret(request: Request, file: UploadFile = File(...)):
    data = await file.read()
    try:
        import json

        cfg = json.loads(data)
        if "installed" not in cfg or "client_id" not in cfg["installed"]:
            raise ValueError("not an 'installed' (desktop) client secret")
    except Exception:
        return _msg(
            request,
            "error",
            "That file isn't a desktop-app client_secret.json. "
            "In Google Cloud Console create an OAuth client of type 'Desktop app'.",
        )
    write_secret(CLIENT_SECRET_FILE, data.decode())
    return _msg(request, "ok", "client_secret.json saved. Click Connect to sign in.")


@router.post("/api/google/proxy")
def set_proxy(request: Request, proxy: str = Form("")):
    proxy = proxy.strip()
    if proxy and not proxy.startswith(("http://", "https://", "socks5://", "socks5h://")):
        return _msg(request, "error", "Proxy must look like http://127.0.0.1:7897 or socks5://127.0.0.1:1080")
    db.set_setting("gcal_proxy", proxy)
    msg = f"Google proxy set to {proxy}" if proxy else "Google proxy cleared — using system/VPN."
    return _msg(request, "ok", msg)


@router.post("/api/google/connect")
def connect(request: Request):
    """Start (or restart) the OAuth flow and open the consent URL."""
    try:
        url = gcal.build_auth_url()
        listen_once()
    except GCalError as e:
        return _msg(request, "error", str(e))
    except OSError as e:
        return _msg(request, "error", f"Could not start local redirect server: {e}")
    return request.app.state.templates.TemplateResponse(
        request, "partials/oauth_wait.html", {"request": request, "auth_url": url}
    )


@router.get("/api/google/connect-status")
def connect_status(request: Request):
    st = gcal.oauth_state
    if st.done.is_set():
        if st.code == "ok":
            try:
                gcal.ensure_calendar()
                return _done(request, "ok", "Signed in — “Sakkoo Study” calendar ready.")
            except GCalError as e:
                return _done(request, "error", str(e))
        return _done(request, "error", f"Sign-in failed: {st.error or 'unknown'}. Click Connect to retry.")
    return request.app.state.templates.TemplateResponse(
        request, "partials/oauth_wait.html", {"request": request}
    )


@router.post("/api/google/smoke")
def smoke(request: Request):
    """Phase 0(b): create calendar + test event + delete it."""
    try:
        cid = gcal.run_smoke_test()
    except GCalError as e:
        return _msg(request, "error", str(e))
    return _msg(
        request,
        "ok",
        f"Smoke test passed — calendar '{cid}' reachable, a test event was created and deleted.",
    )


def _msg(request: Request, kind: str, message: str):
    return request.app.state.templates.TemplateResponse(
        request, "partials/message.html", {"request": request, "kind": kind, "message": message}
    )


def _done(request: Request, kind: str, message: str):
    return request.app.state.templates.TemplateResponse(
        request, "partials/oauth_done.html", {"request": request, "kind": kind, "message": message}
    )
