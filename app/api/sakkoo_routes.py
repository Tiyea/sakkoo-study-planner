"""Setup page + Sakkoo endpoints: cookie save/test, package fetch."""

from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .. import db
from ..gcal import client as gcal
from ..gcal.test_conn import test_connection
from ..sakkoo.client import SakkooClient, SakkooError

router = APIRouter()


def _ctx(request: Request, **kw) -> dict:
    return {"request": request, **kw}


@router.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    client = SakkooClient()
    return request.app.state.templates.TemplateResponse(
        request,
        "setup.html",
        _ctx(
            request,
            has_cookie=client.has_cookie,
            google=gcal.status(),
            proxy=db.get_setting("gcal_proxy") or "",
        ),
    )


@router.post("/api/sakkoo/cookie")
def save_cookie(cookie: str = Form(...)):
    client = SakkooClient()
    try:
        client.set_cookie(cookie)
    except SakkooError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    ok, msg = client.check_cookie()
    return {"ok": ok, "message": msg}


@router.post("/api/sakkoo/test-cookie")
def test_cookie():
    ok, msg = SakkooClient().check_cookie()
    return {"ok": ok, "message": msg}


@router.get("/api/sakkoo/package", response_class=HTMLResponse)
def fetch_package(request: Request):
    """Phase 0(a): list the courses on the package page."""
    client = SakkooClient()
    try:
        courses = client.fetch_package()
    except SakkooError as e:
        return request.app.state.templates.TemplateResponse(
            request, "partials/message.html", _ctx(request, kind="error", message=str(e))
        )
    return request.app.state.templates.TemplateResponse(
        request, "partials/course_list.html", _ctx(request, courses=courses, count=len(courses))
    )


@router.post("/api/google/test")
def google_test(request: Request):
    res = test_connection(db.get_setting("gcal_proxy"))
    return request.app.state.templates.TemplateResponse(
        request, "partials/conn_test.html", _ctx(request, res=res)
    )
