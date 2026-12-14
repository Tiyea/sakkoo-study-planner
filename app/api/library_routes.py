"""Library screen + sync/status endpoints (Phase 1)."""

from __future__ import annotations

import json
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .. import db
from ..logging_setup import get, redact
from ..paths import TIMEZONE
from ..sakkoo import sync as sync_mod
from ..sakkoo.client import SakkooError, SessionExpired

log = get("api.library")
router = APIRouter()
PER_PAGE = 60

# one sync at a time; the UI polls /api/sync/status
_sync_thread: threading.Thread | None = None
_sync_result: sync_mod.SyncResult | None = None
_sync_running = False
_sync_lock = threading.Lock()


@router.get("/library", response_class=HTMLResponse)
def library(request: Request, q: str = "", course: str = "", status: str = "", page: int = Query(1, ge=1)):
    ctx = _library_ctx(request, q, course, status, page)
    ctx.update(
        q=q, course=course, status=status, stats=sync_mod.library_stats(), last_sync=_last_sync_label()
    )
    return request.app.state.templates.TemplateResponse(request, "library.html", ctx)


@router.get("/library/videos", response_class=HTMLResponse)
def videos_table(
    request: Request, q: str = "", course: str = "", status: str = "", page: int = Query(1, ge=1)
):
    ctx = _library_ctx(request, q, course, status, page)
    return request.app.state.templates.TemplateResponse(request, "partials/videos_table.html", ctx)


def _library_ctx(request, q, course, status, page):
    clauses, params = ["v.removed = 0"], []
    if q:
        clauses.append("v.title LIKE ?")
        params.append(f"%{q}%")
    if course and course.isdigit():
        clauses.append("v.course_id = ?")
        params.append(int(course))
    if status in ("unwatched", "watched", "skipped"):
        clauses.append("v.status = ?")
        params.append(status)
    where = " AND ".join(clauses)

    with db.connect() as con:
        total = con.execute(f"SELECT COUNT(*) n FROM videos v WHERE {where}", params).fetchone()["n"]
        rows = con.execute(
            f"SELECT v.*, s.title AS section_title FROM videos v"
            f" LEFT JOIN sections s ON s.id = v.section_id"
            f" WHERE {where} ORDER BY v.course_id, s.position, v.position"
            f" LIMIT ? OFFSET ?",
            (*params, PER_PAGE, (page - 1) * PER_PAGE),
        ).fetchall()
        courses = con.execute("SELECT id,title,teacher FROM courses ORDER BY id").fetchall()
    import math

    pages = max(1, math.ceil(total / PER_PAGE))
    qs = _qs(q, course, status)
    return {
        "request": request,
        "rows": rows,
        "courses": courses,
        "page": page,
        "pages": pages,
        "total": total,
        "qs": qs,
    }


def _qs(q, course, status) -> str:
    from urllib.parse import urlencode

    return urlencode({k: v for k, v in [("q", q), ("course", course), ("status", status)] if v})


def _last_sync_label() -> str | None:
    try:
        d = json.loads(db.get_setting("last_sync") or "{}")
        # Older builds saved even empty package results as a successful sync.
        if not isinstance(d, dict) or not isinstance(d.get("courses"), int) or d["courses"] <= 0:
            return None
        if d.get("error") or d.get("session_expired") or d.get("successful") is False:
            return None
        # last_sync is library-wide; never promote a legacy scoped record.
        if d.get("course_ids") is not None:
            return None
        label = d.get("finished_at", "").replace("T", " ")[:16]
        return label or None
    except (TypeError, ValueError, AttributeError):
        return None


def _now() -> str:
    return datetime.now(ZoneInfo(TIMEZONE)).isoformat(timespec="seconds")


# ------------------------------------------------------------- sync
@router.post("/api/sync", response_class=HTMLResponse)
def start_sync(request: Request, course_id: int | None = Query(None, gt=0)):
    global _sync_thread, _sync_result, _sync_running
    course_ids = [course_id] if course_id is not None else None
    with _sync_lock:
        if not _sync_running:
            client = SakkooClient_for_sync()
            if not client.has_cookie:
                return _msg(request, "error", "No Sakkoo cookie saved — set it in Setup first.")
            _sync_running = True
            _sync_result = None
            started_at = _now()

            def _run():
                global _sync_result, _sync_running
                result = sync_mod.SyncResult(started_at=started_at, course_ids=course_ids)
                try:
                    result = sync_mod.sync_all(client=client, course_ids=course_ids)
                except SessionExpired:
                    result.session_expired = True
                    result.error = "Sakkoo session expired. Paste a fresh cookie in Setup, then retry."
                    log.warning("Sakkoo session expired before library sync completed")
                except SakkooError as exc:
                    result.error = redact(str(exc))
                    log.warning("Library sync failed: %s", result.error)
                except Exception:
                    result.error = (
                        "An unexpected error stopped the sync. Retry, or export a diagnostics "
                        "bundle from Diagnostics if it happens again."
                    )
                    log.exception("Unexpected library sync failure")
                finally:
                    if not result.finished_at:
                        result.finished_at = _now()
                    with _sync_lock:
                        _sync_result = result
                        _sync_running = False

            _sync_thread = threading.Thread(target=_run, daemon=True)
            try:
                _sync_thread.start()
            except Exception:
                _sync_running = False
                log.exception("Could not start library sync worker")
                return _msg(request, "error", "Could not start sync. Retry, or check Diagnostics.")
    return request.app.state.templates.TemplateResponse(
        request, "partials/sync_status.html", {"request": request, "running": True}
    )


@router.get("/api/sync/status", response_class=HTMLResponse)
def sync_status(request: Request):
    with _sync_lock:
        running, result = _sync_running, _sync_result
    if running or result is None:
        return request.app.state.templates.TemplateResponse(
            request, "partials/sync_status.html", {"request": request, "running": running}
        )
    return request.app.state.templates.TemplateResponse(
        request,
        "partials/sync_done.html",
        {"request": request, "res": result, "stats": sync_mod.library_stats()},
    )


def SakkooClient_for_sync():
    from ..sakkoo.client import SakkooClient

    return SakkooClient()


# ------------------------------------------------------------- video status
@router.post("/api/videos/{vid}/status")
def set_status(vid: int, status: str = Form(...)):
    if status not in ("unwatched", "watched", "skipped"):
        return JSONResponse({"ok": False, "error": "bad status"}, status_code=400)
    with db.connect() as con:
        con.execute("UPDATE videos SET status=? WHERE id=?", (status, vid))
        db.clear_watch_credit(vid, con)  # a manual set resets any part-watch credit
    return {"ok": True, "status": status}


@router.post("/api/videos/batch-status")
def batch_status(ids: str = Form(...), status: str = Form(...)):
    """Mark several videos at once. `ids` is a comma list of video ids."""
    if status not in ("unwatched", "watched", "skipped"):
        return JSONResponse({"ok": False, "error": "bad status"}, status_code=400)
    vids = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    if not vids:
        return {"ok": False, "error": "no ids"}
    ph = ",".join("?" * len(vids))
    with db.connect() as con:
        con.execute(f"UPDATE videos SET status=? WHERE id IN ({ph})", (status, *vids))
        for vid in vids:
            db.clear_watch_credit(vid, con)
    return {"ok": True, "count": len(vids), "status": status}


@router.post("/api/videos/mark-up-to/{vid}")
def mark_up_to(vid: int, status: str = Form("watched")):
    """Mark every video in this video's course+section at or before its
    position (SPEC §6 'mark everything up to here as watched')."""
    with db.connect() as con:
        target = con.execute(
            "SELECT course_id, section_id, position FROM videos WHERE id=?", (vid,)
        ).fetchone()
        if not target:
            return JSONResponse({"ok": False, "error": "video not found"}, status_code=404)
        affected = [
            r["id"]
            for r in con.execute(
                "SELECT id FROM videos WHERE course_id=? AND section_id=?"
                " AND position<=? AND status='unwatched'",
                (target["course_id"], target["section_id"], target["position"]),
            ).fetchall()
        ]
        cur = con.execute(
            "UPDATE videos SET status=? WHERE course_id=? AND section_id=?"
            " AND position<=? AND status='unwatched'",
            (status, target["course_id"], target["section_id"], target["position"]),
        )
        for vid in affected:
            db.clear_watch_credit(vid, con)
    return {"ok": True, "count": cur.rowcount, "status": status}


# ------------------------------------------------------------- queue / behind
@router.get("/library/queue", response_class=HTMLResponse)
def queue_view(request: Request):
    from ..sakkoo import queue as q_mod

    return request.app.state.templates.TemplateResponse(
        request,
        "partials/queue.html",
        {
            "request": request,
            "queue": q_mod.queue_by_subject(),
            "speed": q_mod.get_speed(),
            "extra": q_mod.get_extra(),
        },
    )


@router.get("/library/behind", response_class=HTMLResponse)
def behind_view(request: Request):
    from ..planner.catchup import course_tracks
    from ..sakkoo import queue as q_mod

    return request.app.state.templates.TemplateResponse(
        request,
        "partials/behind.html",
        {
            "request": request,
            "behind": course_tracks(),
            "speed": q_mod.get_speed(),
            "extra": q_mod.get_extra(),
        },
    )


# ------------------------------------------------------------- speed settings
@router.post("/api/settings/speed")
def set_speed(speed: float = Form(1.0)):
    db.set_setting("speed_default", str(max(0.25, min(4.0, speed))))
    return {"ok": True, "speed": get_speed_safe()}


def get_speed_safe():
    from ..sakkoo.queue import get_speed

    return get_speed()


def _msg(request, kind, message):
    return request.app.state.templates.TemplateResponse(
        request, "partials/message.html", {"request": request, "kind": kind, "message": message}
    )
