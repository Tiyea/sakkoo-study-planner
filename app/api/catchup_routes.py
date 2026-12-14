"""Only GET: inspecting recovery never accepts a plan or changes saved preferences."""

from fastapi import APIRouter, Query, Request

from ..planner import catchup
from .pdf_plan_routes import windows_for

router = APIRouter()


@router.get("/planner/catch-up")
def backlog(
    request: Request,
    subject: str | None = Query(None, max_length=250),
    day: str | None = Query(None, max_length=10),
    windows: str = Query("13:00-18:45", max_length=240),
):
    error = ""
    try:
        fallback = windows_for(windows)
    except ValueError as exc:
        error = str(exc)
        fallback = [[780, 1125]]
    report = catchup.report(subject, day, fallback)
    if day and day != report["date"] or subject and subject != report["subject"]:
        error = "That date or subject is no longer available. Review the current selection."
    return request.app.state.templates.TemplateResponse(
        request,
        "catchup.html",
        dict(
            r=report,
            windows=windows,
            error=error,
        ),
        headers={"Cache-Control": "no-store"},
    )
