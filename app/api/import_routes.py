"""Week Import routes: upload PDF -> review table -> confirm (Phase 2)."""

from __future__ import annotations

import hashlib
import json
import tempfile
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime
from threading import RLock
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse

from .. import db, paths
from ..logging_setup import get
from ..mapping.hints import previous_sections, topic_key
from ..mapping.resolve import SUBJECT_MAP, resolve_row
from ..pdf.extract import WeekParse, parse_pdf
from ..text import normalize

log = get("pdf.import")
router = APIRouter()

# the parsed-but-not-yet-confirmed week lives here between upload & confirm
_pending = OrderedDict()
lock = RLock()
MAX_DRAFTS = 16


@router.get("/import", response_class=HTMLResponse)
def import_page(request: Request):
    weeks = _recent_weeks()
    return request.app.state.templates.TemplateResponse(
        request, "import.html", {"request": request, "weeks": weeks}
    )


@router.post("/api/import/upload", response_class=HTMLResponse)
async def upload(request: Request, file: UploadFile = File(...)):
    data = await file.read()
    if not data.startswith(b"%PDF"):
        return _msg(request, "error", "That file isn't a PDF.")
    token = uuid4().hex
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", dir=paths.DATA_DIR) as tmp:
            tmp.write(data)
            tmp.flush()
            wp = parse_pdf(tmp.name)
    except Exception as e:  # noqa: BLE001
        log.warning("pdf parse failed: %s", e)
        return _msg(
            request, "error", f"Couldn't read this PDF: {e}. Check that the file uses the supported weekly schedule layout."
        )
    rows = _resolve_week(wp, token)
    with lock:
        _pending[token] = (wp, file.filename or "upload.pdf", hashlib.sha256(data).hexdigest())
        while len(_pending) > MAX_DRAFTS:
            expired, _ = _pending.popitem(last=False)
            _discard(expired)
    log.info(
        "pdf parsed: %d rows, %d resolved, %d unresolved",
        wp.total_rows,
        sum(1 for r in rows if r[3].kind == "video"),
        sum(1 for r in rows if r[3].kind == "unresolved"),
    )
    return request.app.state.templates.TemplateResponse(
        request,
        "review.html",
        {"request": request, "wp": wp, "days": _day_ctx(rows), "pdf_name": file.filename, "draft": token},
    )


def _resolve_week(wp: WeekParse, token: str):
    """[(rid, day_index, task, resolved_row, hint_key)] — each row stashed under rid
    'day.slot' so the review actions mutate the pending list before confirm."""
    from . import review_routes as rr

    out = []
    for d in wp.days:
        for t in d.tasks:
            r = resolve_row(t)
            rid = f"{token}-{d.index}_{t.part}"
            vids = [
                {"id": v.video_id, "title": v.title, "minutes": v.minutes, "position": v.position}
                for v in r.videos
            ]
            key = topic_key(t.subject, t.topic) if r.kind == "unresolved" else None
            rr.stash(
                rid, r.kind, r.subject, vids, _course_for(r.subject), r.reason, r.description, hint_key=key
            )
            out.append((rid, d.index, t, r, key))
    return out


def _course_for(subject: str) -> int:
    for _, (s, cid) in SUBJECT_MAP.items():
        if s == subject:
            return cid
    return 0


def _day_ctx(rows):
    days = {}
    hints = previous_sections(key for *_, key in rows)
    for rid, di, t, r, key in rows:
        days.setdefault(di, []).append({"rid": rid, "task": t, "r": r, "hint": hints.get(key)})
    return days


def _discard(token):
    from . import review_routes as rr

    rr.discard(token)


@router.post("/api/import/cancel", response_class=HTMLResponse)
def cancel(request: Request, draft: str = Form(...)):
    with lock:
        _pending.pop(draft, None)
        _discard(draft)
    return _msg(request, "ok", "Import canceled. No progress changed.")


@router.post("/api/import/confirm", response_class=HTMLResponse)
def confirm(request: Request, draft: str = Form("")):
    from ..planner import pdf_schedule
    from . import review_routes as rr

    with lock, rr.lock:
        entry = _pending.get(draft)
        if not entry:
            return _msg(request, "error", "This review expired. Upload the PDF again.")
        wp, filename, digest = entry
        try:
            start, end = pdf_schedule.week_start(wp.j_start), pdf_schedule.week_start(wp.j_end)
            if (end - start).days != 6:
                raise ValueError("The PDF must have seven consecutive days.")
            for d in wp.days:
                if d.date_jalali and (pdf_schedule.week_start(d.date_jalali) - start).days != d.index:
                    raise ValueError("The date on a PDF row does not match its weekday.")
        except ValueError as exc:
            return _msg(request, "error", str(exc))

        rows = []
        marked = set()
        for d in wp.days:
            for t in d.tasks:
                st = deepcopy(rr.take(f"{draft}-{d.index}_{t.part}"))
                if not st:
                    return _msg(request, "error", "This review expired. Upload the PDF again.")
                marked.update(st.get("watched", []))
                rows.append((d, t, st))
        with db.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            for _, _, st in rows:
                if st["reason"] != "manual fix":
                    continue
                for video in st["videos"]:
                    if not con.execute(
                        "SELECT 1 FROM videos WHERE id=? AND removed=0 AND course_id=? AND section_id=?",
                        (video["id"], video["course_id"], video["section_id"]),
                    ).fetchone():
                        return _msg(
                            request, "error", "A picked lesson changed. Upload and review the PDF again."
                        )
            if marked:
                placeholders = ",".join("?" for _ in marked)
                active = {
                    r[0]
                    for r in con.execute(
                        f"SELECT id FROM videos WHERE removed=0 AND id IN ({placeholders})", tuple(marked)
                    )
                }
                if marked != active:
                    return _msg(request, "error", "A lesson changed. Upload and review the PDF again.")
            db.backup_db()
            week_id = con.execute(
                "INSERT INTO schedule_weeks(label,j_start,j_end,imported_at,pdf_name) VALUES(?,?,?,?,?)",
                (
                    f"{wp.j_start} – {wp.j_end}",
                    wp.j_start,
                    wp.j_end,
                    datetime.now(ZoneInfo(paths.TIMEZONE)).isoformat(timespec="seconds"),
                    filename,
                ),
            ).lastrowid
            con.execute("INSERT INTO settings(key,value) VALUES(?,?)", (f"pdf_sha256_{week_id}", digest))
            for d, t, st in rows:
                resolution = {k: st.get(k, "") for k in ("videos", "reason", "subject", "description")}
                if st["reason"] == "manual fix":
                    # Preserve only a recognized subject tag, not a copy of the PDF row.
                    word = normalize(t.subject)
                    resolution["pdf_subject"] = word if word in SUBJECT_MAP else ""
                subject = st["subject"] or t.subject
                con.execute(
                    "INSERT INTO schedule_rows(week_id,day,slot,subject,raw_topic,activity,source,tests,"
                    "slot_minutes,row_type,resolution) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        week_id,
                        d.index,
                        t.part,
                        subject,
                        t.topic,
                        t.activity,
                        t.source,
                        t.tests,
                        t.slot_minutes,
                        st["kind"],
                        json.dumps(resolution, ensure_ascii=False),
                    ),
                )
            con.executemany("UPDATE videos SET status='watched' WHERE id=?", [(vid,) for vid in marked])
            for vid in marked:
                db.clear_watch_credit(vid, con)
        _pending.pop(draft, None)
        _discard(draft)
    log.info("week %s imported: %d rows", week_id, len(rows))
    return _msg(
        request, "ok", f"Week saved — {len(rows)} rows imported. Head to the Planner to build a plan from it."
    )


def _recent_weeks():
    with db.connect() as con:
        return [
            dict(r) for r in con.execute("SELECT * FROM schedule_weeks ORDER BY id DESC LIMIT 5").fetchall()
        ]


def _msg(request, kind, message):
    return request.app.state.templates.TemplateResponse(
        request, "partials/message.html", {"request": request, "kind": kind, "message": message}
    )
