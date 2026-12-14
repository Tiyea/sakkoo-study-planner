"""Planner routes: pick week/date+window -> timeline -> confirm (Phase 4/5)."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import jdatetime
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from .. import db, paths
from ..logging_setup import get
from ..planner import service
from ..planner.engine import DayPlan, build_day, build_day_windows
from ..sakkoo import queue as sakkoo_queue

log = get("planner")
router = APIRouter()

DAY_NAMES = ["شنبه", "یکشنبه", "دوشنبه", "سه‌شنبه", "چهارشنبه", "پنج‌شنبه", "جمعه"]
DAY_EN = ["Saturday", "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]


@router.get("/planner/custom", response_class=HTMLResponse)
def planner_page(request: Request):
    weeks = _weeks()
    return request.app.state.templates.TemplateResponse(
        request,
        "planner.html",
        {
            "request": request,
            "weeks": weeks,
            "day_names": DAY_EN,
            "priorities": _priority_labels(),
            "catchup_cap": db.get_setting("catchup_cap", "0"),
        },
    )


def _priority_labels() -> list[dict]:
    """The saved default priority sections, labeled for the UI."""
    import json

    ids = json.loads(db.get_setting("priority_sections", "[]") or "[]")
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    with db.connect() as con:
        rows = con.execute(
            f"SELECT s.id, s.title, c.title AS course FROM sections s"
            f" JOIN courses c ON c.id=s.course_id WHERE s.id IN ({ph})",
            ids,
        ).fetchall()
    lbl = {r["id"]: f"{r['course']}: {r['title']}" for r in rows}
    return [{"id": i, "label": lbl.get(i, str(i))} for i in ids]


@router.get("/api/sections-list")
def sections_list():
    """course_id -> {name, secs:[{id,title}]} for the priority picker."""
    with db.connect() as con:
        out = {}
        for c in con.execute("SELECT id,title,teacher FROM courses ORDER BY id"):
            secs = con.execute(
                "SELECT id,title FROM sections WHERE course_id=? ORDER BY position", (c["id"],)
            ).fetchall()
            out[c["id"]] = {
                "name": f"{c['title']}" + (f" — {c['teacher']}" if c["teacher"] else ""),
                "secs": [dict(s) for s in secs],
            }
    return out


@router.get("/api/week-subjects/{week_id}")
def week_subjects(week_id: int):
    """Subjects present in a week's schedule — for the subject filter."""
    with db.connect() as con:
        rows = con.execute(
            "SELECT DISTINCT subject FROM schedule_rows WHERE week_id=? AND subject!='' ORDER BY subject",
            (week_id,),
        ).fetchall()
    from ..mapping.resolve import SUBJECT_MAP

    names = []
    for r in rows:
        s = r["subject"]
        app = SUBJECT_MAP.get(s, (s, None))[0] or s
        if app not in names:
            names.append(app)
    # also subjects that could appear via priority/manual — all known
    for _, (s, _) in SUBJECT_MAP.items():
        if s not in names and s:
            names.append(s)
    return names


@router.post("/api/settings/catchup-cap")
def catchup_cap(cap: str = Form("0")):
    """Cap on catch-up videos queued per scheduled video ('0' = unlimited)."""
    db.set_setting("catchup_cap", cap if cap.isdigit() else "0")
    return {"ok": True, "cap": cap}


@router.post("/api/priority/set")
def priority_set(ids: str = Form("")):
    """Save the default priority-section list (SPEC: editable default set)."""
    vids = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    import json

    db.set_setting("priority_sections", json.dumps(vids))
    return {"ok": True, "count": len(vids)}


@router.get("/api/videos/search", response_class=HTMLResponse)
def video_search(request: Request, q: str = ""):
    """Search videos for the manual-pick box — returns a checkbox list."""
    rows = []
    if q.strip():
        with db.connect() as con:
            rows = con.execute(
                "SELECT v.id,v.title,v.minutes,c.title AS course,s.title AS section"
                " FROM videos v JOIN courses c ON c.id=v.course_id"
                " LEFT JOIN sections s ON s.id=v.section_id"
                " WHERE v.removed=0 AND v.title LIKE ? LIMIT 40",
                (f"%{q.strip()}%",),
            ).fetchall()
    return request.app.state.templates.TemplateResponse(
        request,
        "partials/manual_pick.html",
        {"request": request, "rows": [dict(r) for r in rows], "q": q},
    )


@router.post("/api/custom-plan", response_class=HTMLResponse)
def make_plan(
    request: Request,
    week_id: int = Form(...),
    day: int = Form(...),
    window_start: str = Form("13:00"),
    window_end: str = Form("18:45"),
    plan_week: str = Form(""),
    day_from: int | None = Form(None),
    day_to: int | None = Form(None),
    windows: str = Form(""),
    priority_sections: str = Form(""),
    manual_videos: str = Form(""),
    solving: str = Form(""),
    custom_practice: str = Form(""),
    subjects: str = Form(""),
    inserts: str = Form(""),
):
    week = _week(week_id)
    if not week:
        return _msg(request, "error", "Pick an imported week first.")
    # windows override: "13:00-19:00,22:00-24:00" -> [(780,1140),(1320,1440)]
    win_list = _parse_windows(windows) if windows.strip() else []
    if not win_list:
        ws, we = _to_min(window_start), _to_min(window_end)
        win_list = [(ws, we)]
    ws, we = win_list[0]  # calendar base offset = first window start
    for s, e in win_list:
        if e <= s:
            return _msg(request, "error", "Each window's end must be after its start.")

    # priority topics: default set + this plan's override. They slot into the
    # day's own scheduled items' track order (before scheduled catch-up), but
    # the day's own items (with their practice pairs) always place first.
    pri_ids = _priority_ids(priority_sections)
    pri_items = service.priority_items(pri_ids)
    man_items = service.manual_items([x.strip() for x in manual_videos.split(",") if x.strip()])
    solving_min = int(solving) if solving.strip().isdigit() else 0
    subject_filter = {s.strip() for s in subjects.split(",") if s.strip()}
    custom_items = service.custom_practice(custom_practice)
    insert_specs = _parse_inserts(inserts)

    its_map: dict[int, list] = {}

    def _clone(items):
        # each day gets its OWN QueueItem objects — editing one day's list
        # must not bleed into another day's shared priority/manual/custom items
        from dataclasses import replace

        return [replace(it) for it in items]

    def _build(d, items, carry=None):
        # order: carry-over, then scheduled items (video+practice pairs), then
        # manual picks, then priority sections, then custom test blocks.
        # 'solving tests after each video' applies ONLY to the day's own
        # scheduled items — not to the giant catch-up backlog (that's what
        # made whole-day walls of Physics earlier).
        sched = _clone(carry or []) + items
        if solving_min:
            sched = service.with_solving_tests(sched, solving_min)
        its = sched + _clone(man_items) + _clone(pri_items) + _clone(custom_items)
        if subject_filter:
            its = [it for it in its if it.subject in subject_filter]
        its = service.insert_practices(its, insert_specs)
        its_map[d] = its
        if len(win_list) > 1:
            return build_day_windows(_day_date(week, d), its, win_list)
        return build_day(_day_date(week, d), its, ws, we)

    plans = []
    if day_from is not None and day_to is not None and day_to >= day_from:
        # day-range mode: plan day_from..day_to in order, carry overflow
        carry: list = []
        for d in range(day_from, day_to + 1):
            rows = service.day_rows(week_id, d)
            items = service.items_for_rows(rows)
            p = _build(d, items, carry)
            for it in p.overflow:
                it.carry_from = DAY_EN[d]
            carry = p.overflow
            plans.append((d, p))
    elif plan_week:  # whole-week mode: all 7 days, carry overflow
        carry = []
        for d in range(7):
            rows = service.day_rows(week_id, d)
            items = service.items_for_rows(rows)
            p = _build(d, items, carry)
            for it in p.overflow:
                it.carry_from = DAY_EN[d]
            carry = p.overflow
            plans.append((d, p))
    else:
        rows = service.day_rows(week_id, day)
        items = service.items_for_rows(rows)
        plans = [(day, _build(day, items))]

    log.info(
        "plan built week=%s day=%s window %s-%s blocks=%d overflow=%d",
        week_id,
        plan_week or day,
        window_start,
        window_end,
        sum(len(x[1].blocks) for x in plans),
        sum(len(x[1].overflow) for x in plans),
    )
    _stash(plans, week_id, ws, we, win_list, its_map)
    # attach the item lists to each plan so the edit view can show them
    for d, p in plans:
        p.day_items = its_map.get(d, [])
    return request.app.state.templates.TemplateResponse(
        request,
        "plan_result.html",
        {
            "request": request,
            "plans": _plan_ctx(plans, win_list),
            "totals": _plan_totals(plans, win_list),
            "week": week,
            "base_min": ws,  # actual first-window start for clock-time display
            "whole_week": bool(plan_week),
            "day_names": DAY_EN,
        },
    )


# ------------------------------------------------------------- plan editing
_last_plan: dict = {}


def _stash(plans, week_id, ws, we, win_list, its_map):
    """Keep the latest plan in memory for edit + confirm. Stores the rendered
    DayPlans (blocks + overflow), the window list, and the per-day item lists
    so edits can re-run the layout on real QueueItems."""
    import app.api.planner_routes as _m

    _m._last_plan = {
        "plans": plans,
        "week_id": week_id,
        "ws": ws,
        "we": we,
        "win_list": win_list,
        "its": its_map,
    }


@router.post("/api/plan/edit", response_class=HTMLResponse)
def edit_plan(
    request: Request,
    day_index: int = Form(...),
    action: str = Form(...),
    index: int = Form(0),
    subject: str = Form(""),
    minutes: int = Form(60),
):
    """Mutate this day's item list and re-run the layout: insert a 'solving
    tests' item after `index`, remove the item at `index`, or set a video's
    test block on/off with a duration. Edits real QueueItems so the layout
    (Rests, window bounds) is rebuilt correctly."""
    lp = _last_plan
    if not lp or not lp.get("plans"):
        return _msg(request, "error", "Build a plan first.")
    its = lp["its"].get(day_index)
    if its is None:
        return _msg(request, "error", "Day not in this plan.")

    from ..planner.engine import QueueItem

    if action == "insert":
        its.insert(
            min(index + 1, len(its)),
            QueueItem(kind="test", subject=subject or "solving", title="solving tests", minutes=minutes),
        )
    elif action == "remove":
        if 0 <= index < len(its):
            its.pop(index)
    elif action == "set_test" and 0 <= index < len(its) and its[index].kind == "video":
        # set this video item's test duration in minutes (0 = no test block),
        # and persist the choice for future plans
        it = its[index]
        it.test_min = minutes
        if it.video_id:
            db.set_setting(f"video_test_{it.video_id}", "1" if minutes > 0 else "0")
            if minutes > 0:
                db.set_setting(f"video_testmin_{it.video_id}", str(minutes))

    # re-run the layout for just this day
    plans = lp["plans"]
    ws, we, win_list = lp["ws"], lp["we"], lp["win_list"]
    for i, (d, p) in enumerate(plans):
        if d == day_index:
            from ..planner.engine import build_day, build_day_windows

            new_p = (
                build_day_windows(p.date, its, win_list)
                if len(win_list) > 1
                else build_day(p.date, its, ws, we)
            )
            new_p.day_items = its  # keep the editable item list attached
            plans[i] = (d, new_p)
            break

    return request.app.state.templates.TemplateResponse(
        request,
        "plan_result.html",
        {
            "request": request,
            "plans": _plan_ctx(plans, win_list),
            "totals": _plan_totals(plans, win_list),
            "week": _week(lp["week_id"]),
            "base_min": ws,
            "whole_week": len(plans) > 1,
            "day_names": DAY_EN,
        },
    )


def _priority_ids(override_csv: str) -> list[int]:
    """Default priority sections from settings + this plan's override."""
    import json

    default = json.loads(db.get_setting("priority_sections", "[]") or "[]")
    if override_csv.strip():
        return [int(x) for x in override_csv.split(",") if x.strip().isdigit()]
    return default


def _course_of(b) -> int:
    """course_id for a video block (looked up by video_id)."""
    if not getattr(b, "video_id", None):
        return 0
    with db.connect() as con:
        r = con.execute("SELECT course_id FROM videos WHERE id=?", (b.video_id,)).fetchone()
    return r["course_id"] if r else 0


def _day_items_ctx(p) -> list[dict]:
    """day_items + placed start/end: match each item to its placed Block by
    video_id+kind in order (video->video block, test->test block, etc.).

    An item may own SEVERAL blocks: a video over 90m splits into
    'part 1/2'/'part 2/2', and a boundary slice can add one more. The row
    spans ALL of them — `block_end` is the end of the item's LAST block, so
    the item table's clock agrees with the timeline (an item ending the day
    shows the day's real end, not the end of its first part).

    The end comes from the placed blocks, not `start + item.minutes`: a
    boundary-split item ('part ~14m') places only a slice of its full length,
    so item minutes would push the clock past the window end."""
    items = getattr(p, "day_items", [])
    nonrest = [b for b in p.blocks if b.kind != "rest"]
    used = [False] * len(nonrest)
    out = []
    for idx, it in enumerate(items):
        start = None
        end = None
        parts: list[dict] = []
        for j, b in enumerate(nonrest):
            if used[j] or b.kind != it.kind:
                continue
            if it.kind == "video" and it.video_id and b.video_id != it.video_id:
                continue
            # consume every remaining block this item owns (parts, slices)
            used[j] = True
            if start is None:
                start = b.start_min
            end = b.start_min + b.length
            if b.chunk:
                parts.append({"chunk": b.chunk, "length": b.length})
        out.append(
            {
                "si": idx,
                "kind": it.kind,
                "subject": it.subject,
                "title": it.title,
                "minutes": it.minutes,
                "test_min": getattr(it, "test_min", 0),
                "vlabel": service.video_label(_course_of(it), it.video_id)
                if it.kind == "video" and it.video_id
                else "",
                "start": start,
                "block_len": (end - start) if start is not None else None,
                "block_end": end,
                "parts": parts,
                "resume_from": _resume_from(it),
            }
        )
    return out


def _resume_from(it) -> int:
    """Minutes of this video already watched in an earlier plan — the item
    queues only the remainder, so the student must start at that offset."""
    if it.kind != "video" or not it.video_id:
        return 0
    return int(db.get_setting(f"vwatched_{it.video_id}", "0") or 0)


def _plan_ctx(plans, win_list):
    out = []
    win_min = sum(e - s for s, e in win_list)
    for d, p in plans:
        total = _window_len(p)
        out.append(
            {
                "day": d,
                "day_en": DAY_EN[d],
                "day_fa": DAY_NAMES[d],
                "date": p.date,
                "day_items": _day_items_ctx(p),
                "blocks": [
                    dict(
                        kind=b.kind,
                        subject=b.subject,
                        title=b.title,
                        vlabel=service.video_label(_course_of(b), b.video_id)
                        if b.kind == "video" and b.video_id
                        else "",
                        start=b.start_min,
                        length=b.length,
                        chunk=b.chunk,
                        desc=b.description,
                        pct_start=round(b.start_min / total * 100, 1) if total else 0,
                        pct_w=round(b.length / total * 100, 1) if total else 0,
                    )
                    for b in p.blocks
                ],
                "overflow": [
                    {
                        "title": i.title,
                        "subject": i.subject,
                        "minutes": i.minutes,
                        "carry": i.carry_from,
                    }
                    for i in p.overflow
                ],
                "study_min": p.study_min,
                "rest_min": p.rest_min,
                "has_overflow": p.has_overflow,
                "win_min": win_min,  # configured window length, all windows
                "win_label": _win_label(win_list),
                "overflow_minutes": sum(i.minutes for i in p.overflow),
                "overflow_by_subject": _subject_counts(p),
            }
        )
    return out


def _win_label(win_list) -> str:
    """'13:00–18:45' or '13:00–18:45 + 22:30–24:00' for a multi-window day."""
    return " + ".join(f"{_hhmm(s)}–{_hhmm(e)}" for s, e in win_list)


def _plan_totals(plans, win_list) -> dict:
    """Plan-wide study/rest/window totals for the footer under the days."""
    return {
        "days": len(plans),
        "windows": len(win_list) * len(plans),
        "study_min": sum(p.study_min for _, p in plans),
        "rest_min": sum(p.rest_min for _, p in plans),
        "win_min": sum(e - s for s, e in win_list) * len(plans),
    }


def _subject_counts(p: DayPlan) -> list[tuple[str, int]]:
    """Overflow items grouped by subject — 'Physics ×5' pills."""
    counts: dict[str, int] = {}
    for it in p.overflow:
        if it.subject:
            counts[it.subject] = counts.get(it.subject, 0) + 1
    return sorted(counts.items())


def _window_len(p: DayPlan) -> int:
    if not p.blocks:
        return 1
    return max(b.start_min + b.length for b in p.blocks)


def _parse_inserts(text: str) -> list[tuple[int, str, int]]:
    """'2:Chemistry:60,5:Physics:45' -> [(index,subject,minutes), ...] — insert a
    solving block after position `index` in the day's item list."""
    out = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        head, rest = part.split(":", 1)
        if not head.strip().isdigit():
            continue
        subj, mins = (rest.rsplit(":", 1) + ["60"])[:2] if ":" in rest else (rest, "60")
        try:
            out.append((int(head), subj.strip(), int(mins)))
        except ValueError:
            out.append((int(head), subj.strip(), 60))
    return out


def _parse_windows(text: str) -> list[tuple[int, int]]:
    """'13:00-19:00,22:00-24:00' -> [(780,1140),(1320,1440)]."""
    out = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        a, b = (x.strip() for x in part.split("-", 1))
        out.append((_to_min(a), _to_min(b)))
    return sorted(out)


def _to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")[:2]
    return int(h) * 60 + int(m)


def _weeks():
    with db.connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM schedule_weeks ORDER BY id DESC").fetchall()]


def _week(wid):
    with db.connect() as con:
        r = con.execute("SELECT * FROM schedule_weeks WHERE id=?", (wid,)).fetchone()
    return dict(r) if r else None


def _day_date(week, day_index: int) -> str:
    """Jalali week start -> Gregorian date for this day (Sat=index0)."""
    try:
        j = jdatetime.date(*[int(x) for x in week["j_start"].split("/")])
        g = j.togregorian() + timedelta(days=day_index)
        return g.isoformat()
    except Exception:
        return (datetime.now(ZoneInfo(paths.TIMEZONE)) + timedelta(days=day_index)).date().isoformat()


@router.post("/api/plan/confirm", response_class=HTMLResponse)
def confirm_plan(request: Request):
    lp = _last_plan
    if not lp or not lp.get("plans"):
        return _msg(request, "error", "Build a plan first.")
    db.backup_db()
    now = datetime.now(ZoneInfo(paths.TIMEZONE)).isoformat(timespec="seconds")
    pushed_days = []
    with db.connect() as con:
        for d, p in lp["plans"]:
            cur = con.execute(
                "INSERT INTO plan_days(plan_date,window_start,window_end,created_at,status)"
                " VALUES(?,?,?,?,?)",
                (p.date, _hhmm(lp["ws"]), _hhmm(lp["we"]), now, "confirmed"),
            )
            day_id = cur.lastrowid
            for i, b in enumerate(p.blocks):
                # block_type CHECK allows only video|practice|rest. A 'test'
                # (solving-tests) block is stored as 'practice' — push.py maps
                # 'practice' to the "solving tests" description anyway. Only
                # real video blocks keep their video_id: a test/practice block
                # must not enter the per-video part accounting in mark_done.
                is_video = b.kind == "video" and b.video_id is not None
                con.execute(
                    "INSERT INTO plan_blocks(plan_day_id,position,block_type,subject,"
                    "video_id,chunk,start_min,length_min,overflow,description)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        day_id,
                        i,
                        "video" if is_video else ("rest" if b.kind == "rest" else "practice"),
                        b.subject or None,
                        b.video_id if is_video else None,
                        b.chunk or None,
                        b.start_min,
                        b.length,
                        1 if b.overflow else 0,
                        b.description,
                    ),
                )
            pushed_days.append((d, day_id, p))
    log.info("plan confirmed: %d day(s)", len(pushed_days))
    return request.app.state.templates.TemplateResponse(
        request,
        "partials/push_ready.html",
        {"request": request, "days": pushed_days, "week_id": lp["week_id"], "ws": lp["ws"], "we": lp["we"]},
    )


def _hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


# ------------------------------------------------------------- mark day done
@router.post("/api/plan/{plan_day_id}/mark-done", response_class=HTMLResponse)
def mark_done(request: Request, plan_day_id: int, block_ids: str = Form(""), video_ids: str = Form("")):
    """Mark this plan day's videos watched — PART-AWARE. Each plan_block may
    be a part ('part 1/2', 'part ~Nm' boundary split). The student ticks which
    blocks are done; a video flips to 'watched' only once the minutes ticked
    off across every plan day add up to its FULL planned length, so a leftover
    slice still reschedules."""
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM pdf_plans WHERE day_id=?", (plan_day_id,)).fetchone():
            return _msg(request, "warn", "Record PDF-plan completion from the accepted plan in Planner.")
        rows = con.execute(
            "SELECT id, video_id FROM plan_blocks WHERE plan_day_id=? AND video_id IS NOT NULL",
            (plan_day_id,),
        ).fetchall()
        done_blocks = {r["id"] for r in rows}
        if block_ids.strip():
            want = {int(x) for x in block_ids.split(",") if x.strip().isdigit()}
            done_blocks = {b for b in done_blocks if b in want}

        # Legacy custom plans lack recorded playback timing. Never mix old
        # planned-minute history with the PDF planner's actual content time.
        vids = {r["video_id"] for r in rows if r["id"] in done_blocks}
        if any(
            con.execute("SELECT 1 FROM settings WHERE key=?", (f"vwatch_content_{vid}",)).fetchone()
            for vid in vids
        ):
            return _msg(
                request, "warn", "This lesson has a verified video timestamp. Record it in the PDF planner."
            )
        con.executemany(
            "INSERT INTO settings(key,value) VALUES(?,'1') ON CONFLICT(key) DO NOTHING",
            [(f"done_block_{bid}",) for bid in done_blocks],
        )
        done_ids, partial = [], []
        for vid in vids:
            done = con.execute(
                "SELECT COALESCE(SUM(b.length_min),0) FROM plan_blocks b "
                "JOIN settings s ON s.key='done_block_'||b.id "
                "LEFT JOIN pdf_plans p ON p.day_id=b.plan_day_id "
                "WHERE b.video_id=? AND p.day_id IS NULL",
                (vid,),
            ).fetchone()[0]
            if done:
                con.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (f"vwatched_{vid}", str(done)),
                )
            if done >= _full_planned(con, vid):
                done_ids.append(vid)
            else:
                partial.append(vid)
        if done_ids:
            ph = ",".join("?" * len(done_ids))
            con.execute(f"UPDATE videos SET status='watched' WHERE id IN ({ph})", done_ids)
    log.info("plan day %s marked: %d whole, %d partial", plan_day_id, len(done_ids), len(partial))
    return _msg(
        request,
        "ok",
        f"Marked {len(done_ids)} video(s) watched"
        + (f" · {len(partial)} still have minutes left to plan" if partial else ""),
    )


def _full_planned(con, vid: int) -> int:
    """The video's full planned length (`queue.block_minutes`) — what its
    blocks add up to when the whole video is planned. 0 when its duration is
    unknown, so such a video still flips to 'watched' on its first tick."""
    r = con.execute("SELECT minutes, course_id FROM videos WHERE id=?", (vid,)).fetchone()
    return int(sakkoo_queue.block_minutes((r["minutes"] if r else 0) or 0, r["course_id"] if r else 0))


@router.get("/api/plan/{plan_day_id}/done-pane", response_class=HTMLResponse)
def done_pane(request: Request, plan_day_id: int):
    """The tick-off list for one plan day — one row PER PART (chunk), with
    already-done parts pre-ticked."""
    with db.connect() as con:
        blocks = con.execute(
            "SELECT b.id AS block_id, b.video_id, b.chunk, v.title, v.minutes, v.status"
            " FROM plan_blocks b JOIN videos v ON v.id=b.video_id"
            " WHERE b.plan_day_id=? AND b.video_id IS NOT NULL ORDER BY b.position",
            (plan_day_id,),
        ).fetchall()
    out = []
    for b in blocks:
        d = dict(b)
        d["block_done"] = bool(db.get_setting(f"done_block_{d['block_id']}"))
        out.append(d)
    return request.app.state.templates.TemplateResponse(
        request,
        "partials/done_pane.html",
        {"request": request, "plan_day_id": plan_day_id, "blocks": out},
    )


def _msg(request, kind, message):
    return request.app.state.templates.TemplateResponse(
        request, "partials/message.html", {"request": request, "kind": kind, "message": message}
    )
