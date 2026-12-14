"""Calendar screen: dry-run -> push -> read-back + open-in-Google (Phase 5)."""

from __future__ import annotations

from threading import RLock

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from .. import db
from ..gcal import client as gcal
from ..logging_setup import get
from ..planner import push as push_mod

log = get("cal.ui")
router = APIRouter()
calendar_lock = RLock()


@router.get("/calendar", response_class=HTMLResponse)
def calendar_page(request: Request):
    days = _confirmed_days()
    st = gcal.status()
    return request.app.state.templates.TemplateResponse(
        request, "calendar.html", {"request": request, "days": days, "g": st}
    )


@router.post("/api/calendar/dryrun", response_class=HTMLResponse)
def dryrun(request: Request, plan_day_id: int = Form(...)):
    try:
        s = push_mod.dry_run(plan_day_id)
    except Exception as e:  # noqa: BLE001
        return _msg(request, "error", str(e))
    return request.app.state.templates.TemplateResponse(
        request, "partials/dryrun.html", {"request": request, "s": s, "plan_day_id": plan_day_id}
    )


@router.post("/api/calendar/push", response_class=HTMLResponse)
def push(request: Request, plan_day_id: int = Form(...), token: str = Form("")):
    try:
        with calendar_lock:
            res = push_mod.push_plan_day(plan_day_id, token)
    except gcal.GCalError as e:
        return _msg(request, "error", str(e))
    return request.app.state.templates.TemplateResponse(
        request,
        "partials/push_done.html",
        {
            "request": request,
            "res": res,
            "plan_day_id": plan_day_id,
            "events": push_mod.read_back(plan_day_id, res["calendar_id"]),
        },
    )


@router.post("/api/calendar/replan", response_class=HTMLResponse)
def replan(request: Request, plan_day_id: int = Form(...)):
    """Delete this day's tagged events so a fresh push can re-create them."""
    try:
        with calendar_lock:
            cal = gcal.ensure_calendar()
            n = push_mod.delete_plan_day_events(plan_day_id, cal)
    except gcal.GCalError as e:
        return _msg(request, "error", str(e))
    return _msg(request, "ok", f"Removed {n} tagged event(s). Re-push when ready.")


@router.post("/api/calendar/remove", response_class=HTMLResponse)
def remove(request: Request, plan_day_id: int = Form(...)):
    """Drop a confirmed plan day: its Google events (if pushed), its
    plan_blocks/gcal_events rows, and finally the plan_days row itself.
    Re-plan only clears the calendar; this removes the plan outright."""
    with calendar_lock:
        return _remove(request, plan_day_id)


def _remove(request, plan_day_id):
    deleted = 0
    if _was_pushed(plan_day_id):
        try:
            cal = gcal.ensure_calendar()
            deleted = push_mod.delete_plan_day_events(plan_day_id, cal)
        except gcal.GCalError as e:
            return _msg(request, "error", f"Calendar cleanup is incomplete. Plan retained for retry. {e}")
    with db.connect() as con:
        if con.execute("UPDATE pdf_plans SET active=0 WHERE day_id=?", (plan_day_id,)).rowcount:
            return _msg(request, "ok", "Plan archived. Completion history is retained.")
    _delete_plan_day(plan_day_id)
    log.info("removed plan day %s (%d google events)", plan_day_id, deleted)
    note = f"Plan removed. Deleted {deleted} tagged event(s) from Google." if deleted else "Plan removed."
    return _msg(request, "ok", note)


def _was_pushed(plan_day_id: int) -> bool:
    with db.connect() as con:
        r = con.execute(
            "SELECT (SELECT COUNT(*) FROM gcal_events WHERE plan_day_id=?) + "
            "(SELECT COUNT(*) FROM calendar_blocks c JOIN plan_blocks b ON b.id=c.block_id "
            "WHERE b.plan_day_id=? AND c.attempted=1) AS c",
            (plan_day_id, plan_day_id),
        ).fetchone()
    return r["c"] > 0


def _delete_plan_day(plan_day_id: int) -> None:
    """Remove the day row + its blocks + its gcal_event records. FK constraints
    mean children must go first; everything for this plan_day_id only."""
    db.backup_db()
    with db.connect() as con:
        con.execute("DELETE FROM gcal_events WHERE plan_day_id=?", (plan_day_id,))
        con.execute("DELETE FROM plan_blocks WHERE plan_day_id=?", (plan_day_id,))
        con.execute("DELETE FROM plan_days WHERE id=?", (plan_day_id,))


def _confirmed_days():
    """Each confirmed day with its block count, pushed count, and the study /
    rest minutes it holds — the Calendar table shows these next to the date so
    a pushed day can be checked without opening the Planner."""
    with db.connect() as con:
        rows = con.execute(
            "SELECT d.*,p.week_id,p.active,(SELECT COUNT(*) FROM plan_blocks b WHERE b.plan_day_id=d.id) blocks,"
            " (SELECT COUNT(*) FROM gcal_events e WHERE e.plan_day_id=d.id) pushed,"
            " (SELECT COALESCE(SUM(b.length_min),0) FROM plan_blocks b"
            "   WHERE b.plan_day_id=d.id AND b.block_type!='rest') study_min,"
            " (SELECT COALESCE(SUM(b.length_min),0) FROM plan_blocks b"
            "   WHERE b.plan_day_id=d.id AND b.block_type='rest') rest_min"
            " ,(SELECT COUNT(*) FROM calendar_blocks c JOIN plan_blocks b ON b.id=c.block_id "
            "WHERE b.plan_day_id=d.id AND c.attempted=1) attempts "
            " FROM plan_days d LEFT JOIN pdf_plans p ON d.id=p.day_id ORDER BY d.plan_date DESC,d.id DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def _msg(request, kind, message):
    return request.app.state.templates.TemplateResponse(
        request, "partials/message.html", {"request": request, "kind": kind, "message": message}
    )
