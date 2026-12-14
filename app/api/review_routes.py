"""Review-screen row actions on the pending week (fix/ignore/watched/practice).
The student edits each row in the review table BEFORE confirming (SPEC §5):
  fix — re-pick the section and tick its videos, in order;
  ignore — drop the row (not needed any more);
  watched — mark the row's video(s) watched (scheduled but already done);
  practice — convert to a 'solving tests' block.
Pending rows are indexed (rid) into _pending_resolutions."""

from __future__ import annotations

from threading import RLock

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from .. import db
from ..mapping.hints import COURSE_SUBJECTS, previous_sections
from ..mapping.resolve import _section_videos, _sections

router = APIRouter()

# {rid: {"kind":…, "videos":[{id,title,minutes}], "reason":…, "subject":…}}
# rid = (day_index, slot) tuple rendered as "d.s"
_pending_resolutions: dict[str, dict] = {}
_pending_subjects: dict[str, int] = {}  # rid -> course_id for the picker
lock = RLock()


def stash(rid, row_type, subject, videos, course_id, reason, description="", *, hint_key=None):
    with lock:
        _pending_resolutions[rid] = {
            "kind": row_type,
            "hint_key": hint_key,
            "videos": videos,
            "reason": reason,
            "subject": subject,
            "description": description,
        }
        _pending_subjects[rid] = course_id


def take(rid: str) -> dict | None:
    return _pending_resolutions.get(rid)


def discard(token):
    with lock:
        rids = [key for key in _pending_resolutions if key.startswith(token + "-")]
        for rid in rids:
            _pending_resolutions.pop(rid, None)
            _pending_subjects.pop(rid, None)


# ---------------------------------------------------------------- pickers
@router.get("/api/review/pick/{rid}", response_class=HTMLResponse)
def pick_pane(request: Request, rid: str, course_id: int | None = None, previous: int | None = None):
    """Section list for the row's course. If the row had no resolvable
    subject (unresolved), let the student pick the course first."""
    with lock:
        if rid not in _pending_resolutions:
            return _expired(request)
        course_id = course_id or _pending_subjects.get(rid, 0)
        st = _pending_resolutions[rid]
        key = st.get("hint_key") if st["kind"] == "unresolved" else None
    videos = []
    if previous is not None:
        # Re-check the saved reviews and library, not the browser's section ID.
        hint = previous_sections([key]).get(key)
        if hint and hint.section_id == previous:
            course_id = hint.course_id
            videos = _section_videos(course_id, hint.section_id)
    with db.connect() as con:
        courses = con.execute("SELECT id,title,teacher FROM courses ORDER BY id").fetchall()
    secs = _sections(course_id) if course_id else []
    return request.app.state.templates.TemplateResponse(
        request,
        "partials/pick.html",
        {
            "request": request,
            "rid": rid,
            "sections": secs,
            "courses": courses,
            "course_id": course_id,
            "previous": previous,
            "videos": videos,
        },
    )


@router.get("/api/review/pick/videos/{section_id}", response_class=HTMLResponse)
def pick_videos(request: Request, section_id: int, rid: str):
    with lock:
        if rid not in _pending_resolutions:
            return _expired(request)
    with db.connect() as con:
        s = con.execute("SELECT course_id FROM sections WHERE id=?", (section_id,)).fetchone()
    vids = _section_videos(s["course_id"], section_id) if s else []
    return request.app.state.templates.TemplateResponse(
        request, "partials/pick_videos.html", {"request": request, "rid": rid, "videos": vids}
    )


# ---------------------------------------------------------------- actions
@router.post("/api/review/{rid}/fix", response_class=HTMLResponse)
def fix_row(request: Request, rid: str, video_ids: str = Form(...)):
    parts = [x.strip() for x in video_ids.split(",")]
    with lock:
        st = _pending_resolutions.get(rid)
        if st is None:
            return _expired(request)
        if not all(x.isdecimal() and len(x) <= 18 for x in parts):
            return _state(request, "Choose lessons from the current review.", "err", 422)
        vids = list(dict.fromkeys(map(int, parts)))
        details = _video_details(vids)
        if len(details) != len(vids) or len({v["section_id"] for v in details}) != 1:
            return _state(request, "Choose active lessons in one section.", "err", 422)
        course_id = details[0]["course_id"]
        mapped = COURSE_SUBJECTS.get(course_id, "")
        known_subject = st.get("subject", "")
        if known_subject and mapped and known_subject != mapped:
            return _state(request, "The selected course does not match this PDF subject.", "err", 422)
        if known_subject and not mapped and _pending_subjects.get(rid) != course_id:
            with db.connect() as con:
                alias = con.execute(
                    "SELECT 1 FROM subject_course_map WHERE subject=? AND course_id=?",
                    (known_subject, course_id),
                ).fetchone()
            if not alias:
                return _state(
                    request, "Map this alternative course to the PDF subject before selecting it.", "err", 422
                )
        st["subject"] = known_subject or mapped or details[0]["course"]
        st.update({"kind": "video", "videos": details, "reason": "manual fix"})
        st.pop("watched", None)
        _pending_subjects[rid] = course_id
        return _state(request, f"{len(vids)} picked", "ok")


@router.post("/api/review/{rid}/ignore", response_class=HTMLResponse)
def ignore_row(request: Request, rid: str):
    return _change(request, rid, "skip", "ignored", "")


@router.post("/api/review/{rid}/watched", response_class=HTMLResponse)
def watched_row(request: Request, rid: str):
    with lock:
        st = _pending_resolutions.get(rid)
        if st is None:
            return _expired(request)
        vids = [v["id"] for v in st.get("videos", [])]
        if not vids or st.get("kind") != "video":
            return _state(request, "Resolve the video mapping first.", "warn")
        if st.pop("watched", None):
            return _state(request, "Watched mark removed from draft.", "")
        st["watched"] = vids
        return _state(request, "Watched pending confirmation · click again to undo", "ok")


@router.post("/api/review/{rid}/practice", response_class=HTMLResponse)
def practice_row(request: Request, rid: str):
    return _change(request, rid, "practice", "practice", "warn", "solving tests")


def _change(request, rid, kind, label, status, description=""):
    with lock:
        st = _pending_resolutions.get(rid)
        if st is None:
            return _expired(request)
        st.update({"kind": kind, "reason": label, "description": description, "videos": []})
        st.pop("watched", None)
        return _state(request, label, status)


def _expired(request):
    return _state(request, "This review expired. Upload the PDF again.", "err", 410)


def _video_details(ids):
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    with db.connect() as con:
        return [
            dict(r)
            for r in con.execute(
                f"SELECT v.id,v.title,v.minutes,v.position,v.course_id,v.section_id,c.title AS course, "
                f"s.title AS section,s.year FROM videos v JOIN courses c ON c.id=v.course_id "
                f"JOIN sections s ON s.id=v.section_id AND s.course_id=v.course_id "
                f"WHERE v.id IN ({ph}) AND v.removed=0 ORDER BY v.position",
                ids,
            )
        ]


def _state(request, text, kind, status=200):
    return request.app.state.templates.TemplateResponse(
        request,
        "partials/row_state.html",
        {"request": request, "text": text, "kind": kind},
        status_code=status,
    )
