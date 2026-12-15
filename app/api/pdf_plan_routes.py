"""Local PDF planner preview, explicit acceptance and actual completion."""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from threading import RLock
from uuid import uuid4

from fastapi import APIRouter, Form, Request

from .. import db
from ..planner import accepted, progress
from ..planner import pdf_schedule as pdf
from .planner_routes import DAY_EN, _msg, _weeks

router = APIRouter()
drafts = OrderedDict()
lock = RLock()


def minute(text):
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d|24:00", text):
        raise ValueError("Use a time from 00:00 through 24:00.")
    h, m = map(int, text.split(":"))
    return 60 * h + m


def windows_for(spec):
    try:
        windows = [list(map(minute, part.strip().split("-"))) for part in spec.split(",")]
        # 22:00–00:00 and 22:00–24:00 both end at the same boundary.
        # This is not permission to extend planning into another day.
        if len(windows[-1]) == 2 and 0 < windows[-1][0] < 1440 and windows[-1][1] == 0:
            windows[-1][1] = 1440
        if (
            not windows
            or any(len(w) != 2 or w[0] >= w[1] for w in windows)
            or any(a[1] > b[0] for a, b in zip(windows, windows[1:], strict=False))
        ):
            raise ValueError
    except ValueError as exc:
        raise ValueError(
            "Enter ordered, non-overlapping windows such as 12:30-18:45,22:00-24:00. End at 24:00 or 00:00 for midnight."
        ) from exc
    return windows


def render(request, name, **ctx):
    return request.app.state.templates.TemplateResponse(request, name, ctx)


@router.get("/planner")
def planner(request: Request, week_id: int | None = None):
    weeks = _weeks()
    week_id = week_id or (weeks[0]["id"] if weeks else None)
    saved, policies, overdue = [], [], []
    if week_id:
        try:
            with db.connect() as con:
                cat = pdf.Catalog(con, week_id)
                for r in con.execute(
                    "SELECT day_id,snapshot FROM pdf_plans WHERE active=1 AND week_id=? ORDER BY day",
                    (week_id,),
                ):
                    saved.append(accepted.view(json.loads(r["snapshot"]), cat, r["day_id"]))
                for s in sorted({r["subject"] for r in cat.rows if r["week_id"] == week_id}):
                    policies.append(
                        dict(subject=s, minutes=cat.practice(s)[0], override=cat.policy(s).get("override"))
                    )
                overdue = accepted.overdue(cat)
        except ValueError as e:
            return _msg(request, "error", str(e))
    return render(
        request,
        "pdf_planner.html",
        weeks=weeks,
        week_id=week_id,
        days=saved,
        policies=policies,
        overdue=overdue,
        day_names=DAY_EN,
    )


def preview(request, options, *, based_on=None):
    with db.connect() as con:
        cat = pdf.Catalog(con, options["week"])
        revisions = accepted.versions(options["week"], options["indices"], con)
    if based_on is not None and not any(day_id == based_on for _, day_id in revisions):
        return _msg(request, "warn", "This plan was replaced. Open its current revision in Planner.")
    days = pdf.generate(**options)
    token = uuid4().hex
    with lock:
        drafts[token] = (options, days, revisions)
        while len(drafts) > 32:
            drafts.popitem(last=False)
    return render(
        request,
        "pdf_preview.html",
        token=token,
        replacing=bool(revisions),
        days=[accepted.view(d, cat) for d in days],
    )


@router.post("/api/plan")
def make(
    request: Request,
    week_id: int = Form(...),
    day: int = Form(0, ge=0, le=6),
    scope: str = Form(""),
    include_review: bool = Form(False),
    plan_week: str = Form(""),
    day_from: int | None = Form(None, ge=0, le=6),
    day_to: int | None = Form(None, ge=0, le=6),
    windows: str = Form(""),
    window_start: str = Form("13:00"),
    window_end: str = Form("18:45"),
):
    try:
        indices = [day]
        if scope == "week" or plan_week:
            indices = list(range(7))
        elif scope == "range" or (day_from is not None and day_to is not None and scope != "day"):
            if day_from is None or day_to is None or day_from > day_to:
                raise ValueError("Choose the first and last days in order.")
            indices = list(range(day_from, day_to + 1))
        wins = windows_for(windows or f"{window_start}-{window_end}")
        return preview(
            request,
            dict(
                week=week_id,
                indices=indices,
                windows=wins,
                approvals=[],
                # The day button uses a bounded plan. Week, range and legacy
                # requests retain their existing projections and recovery.
                focus_day=scope == "day" and not plan_week,
                include_review=include_review,
            ),
        )
    except ValueError as e:
        return _msg(request, "error", str(e))


@router.post("/api/pdf-plan/{day_id}/repreview")
def repreview(request: Request, day_id: int):
    """Refresh progress against this accepted revision, including its legacy cutoff."""
    with db.connect() as con:
        row = con.execute(
            "SELECT snapshot FROM pdf_plans WHERE day_id=? AND active=1",
            (day_id,),
        ).fetchone()
    if not row:
        return _msg(request, "warn", "This plan was replaced. Open its current revision in Planner.")
    saved = json.loads(row["snapshot"])
    try:
        return preview(
            request,
            dict(
                week=saved["week"],
                indices=[saved["index"]],
                windows=saved["windows"],
                sleep=saved.get("sleep"),
                focus_day=saved.get("focus_day", False),
                include_review=saved.get("include_review", True),
                part_choices=saved.get("part_choices", {}),
                approvals=[],
            ),
            based_on=day_id,
        )
    except ValueError as exc:
        return _msg(request, "error", str(exc))


def _fresh(con, draft):
    options, days, revisions = draft
    return (
        accepted.versions(options["week"], options["indices"], con) == revisions
        and pdf.generate(**options) == days
    )


def _stale(request):
    return _msg(request, "warn", "Progress, settings or the saved plan changed. Review a fresh preview.")


def _part_error(request, day, message):
    response = _msg(request, "error", message)
    response.headers["HX-Retarget"] = f"#part-choice-error-{day}"
    return response


@router.post("/api/pdf-plan/change")
def change(
    request: Request,
    token: str = Form(...),
    day: int = Form(...),
    subject: str = Form(""),
    move: int = Form(0),
    approve: int = Form(0),
    decline: int = Form(0),
    practice_key: str = Form(""),
    exercises: str = Form("", max_length=500),
    part_key: str = Form("", max_length=100),
    part_video: int | None = Form(None, ge=0),
):
    with lock:
        draft = drafts.get(token)
    if not draft:
        return _msg(request, "error", "Preview expired. Generate the plan again.")
    options, days, _ = draft
    selected = next((d for d in days if d["index"] == day), None)
    if (
        not selected
        or sum(map(bool, (approve, decline, move, practice_key, part_key))) != 1
        or bool(part_key) != (part_video is not None)
    ):
        return _msg(request, "error", "Choose one change on a day in this preview.")
    setting = None
    if approve or decline:
        vid = approve or decline
        if vid not in [o["video"] for o in selected["offers"]]:
            return _msg(request, "error", "Generate a fresh extra-lesson offer.")
        if approve:
            options = dict(options, approvals=options["approvals"] + [[day, vid]])
        else:
            options = dict(options, declines=options.get("declines", []) + [[day, vid]])
    elif practice_key:
        if not any(t.get("can_adjust") and t["key"] == practice_key for t in selected["tasks"]):
            return _msg(request, "error", "Choose a pending exercise from this preview.")
        setting = pdf.adjustment_key(practice_key), " ".join(exercises.split())
    elif not part_key:
        order = selected["subjects"].copy()
        if subject not in order or move not in (-1, 1):
            return _msg(request, "error", "Choose a subject and direction.")
        i = order.index(subject)
        if 0 <= i + move < len(order):
            order[i], order[i + move] = order[i + move], order[i]
            setting = f"pdf_order_{options['week']}_{day}", json.dumps(order)
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        if not _fresh(con, draft):
            return _stale(request)
        if part_key:
            cat = pdf.Catalog(con, options["week"])
            choices = pdf.part_options(selected, cat).get(part_key)
            if choices is None or (part_video and part_video not in {v["id"] for v in choices}):
                return _part_error(
                    request, day, "Choose an available part of the same lesson in this day preview."
                )
            parts = dict(options.get("part_choices", {}))
            if part_video:
                parts[part_key] = part_video
            else:
                parts.pop(part_key, None)
            changed = dict(options, part_choices=parts)
            (check,) = pdf.generate(**changed)
            if check.get("part_choices", {}) != parts:
                return _part_error(request, day, "These part choices overlap. Choose another available part.")
            options = changed
        if setting:
            con.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                setting,
            )
    result = preview(request, options)
    if part_key:
        with lock:
            drafts.pop(token, None)
    return result


@router.post("/api/pdf-plan/accept")
def accept(request: Request, token: str = Form(...)):
    with lock:
        draft = drafts.get(token)
    if not draft:
        return _msg(request, "error", "Preview expired. Generate the plan again.")
    options, days, _ = draft
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        if not _fresh(con, draft):
            return _stale(request)
        ids = accepted.save(con, days)
    return render(request, "pdf_saved.html", week=options["week"], count=len(ids))


@router.post("/api/pdf-plan/practice")
def policy(
    request: Request,
    subject: str = Form(..., min_length=1, max_length=150),
    minutes: int = Form(..., ge=1, le=1440),
    override: bool = Form(False),
):
    db.set_setting("practice_policy_" + subject, json.dumps(dict(minutes=minutes, override=override)))
    return _msg(request, "ok", f"Saved practice for {subject}. Generate a preview to use it.")


@router.post("/api/pdf-plan/confirm-position")
def confirm_position(
    request: Request,
    video_id: int = Form(...),
    minutes: int = Form(..., ge=0, le=1440),
    seconds: int = Form(0, ge=0, le=59),
):
    try:
        progress.reconcile(video_id, minutes * 60 + seconds)
    except ValueError as exc:
        return _msg(request, "error", str(exc))
    return _msg(request, "ok", "Saved the video timestamp. Generate a fresh preview to use it.")


@router.post("/api/pdf-plan/{day_id}/position")
def save_position(
    request: Request,
    day_id: int,
    video_id: int = Form(...),
    position: str = Form("", max_length=24),
    expected: int = Form(..., ge=0),
):
    try:
        card = accepted.save_position(day_id, video_id, progress.parse_position(position), expected)
    except ValueError as exc:
        return _msg(request, "error", str(exc))
    response = render(request, "partials/bookmark.html", mark=card, just_saved=True)
    response.headers["HX-Retarget"] = f"#bookmark-{day_id}-{video_id}"
    response.headers["HX-Reswap"] = "outerHTML"
    return response


@router.post("/api/pdf-plan/{day_id}/done")
def complete(request: Request, day_id: int, block_ids: list[int] = Form([]), observed: list[str] = Form([])):
    try:
        seen = {}
        for stamp in observed:
            if not re.fullmatch(r"[0-9]{1,19}:[0-9]{1,12}", stamp):
                raise ValueError("Reload the plan before recording progress.")
            vid, seconds = map(int, stamp.split(":"))
            seen[vid] = seconds
        accepted.record(day_id, set(block_ids), seen)
        return _msg(request, "ok", "Completion saved. Reload the plan to review progress.")
    except ValueError as e:
        return _msg(request, "error", str(e))
