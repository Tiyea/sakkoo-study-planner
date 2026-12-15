"""Accepted plans are immutable revisions. Actual completion is recorded separately."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .. import db, paths
from ..sakkoo.client import video_player_url
from . import pdf_schedule as pdf
from . import progress


def now():
    return datetime.now(ZoneInfo(paths.TIMEZONE)).isoformat(timespec="seconds")


def versions(week, indices, con):
    start = pdf.week_start(
        con.execute("SELECT j_start FROM schedule_weeks WHERE id=?", (week,)).fetchone()[0]
    )
    dates = {(start + timedelta(days=i)).isoformat() for i in indices}
    return [
        tuple(r)
        for r in con.execute(
            "SELECT d.plan_date,p.day_id FROM pdf_plans p JOIN plan_days d ON d.id=p.day_id "
            "WHERE p.active=1 ORDER BY p.day_id"
        )
        if r[0] in dates
    ]


def reset_videos(con, day_id, day):
    """Detect old part checks that no longer agree with actual credit.

    A manual status reset clears the local minute credit, not the historical
    done flags. Reaccepting an otherwise identical day must allow a fresh run.
    """
    reset = set()
    rows = con.execute(
        "SELECT b.video_id, SUM(b.length_min), v.status, s.value "
        "FROM plan_blocks b JOIN videos v ON v.id=b.video_id "
        "JOIN settings done ON done.key='done_block_'||b.id "
        "LEFT JOIN settings s ON s.key='vwatched_'||v.id "
        "WHERE b.plan_day_id=? GROUP BY b.video_id,v.status,s.value",
        (day_id,),
    )
    for vid, finished, status, current in rows:
        baseline = day["baseline"].get(str(vid), [None, 0])[1]
        if status != "watched" and int(current or 0) < baseline + finished:
            reset.add(vid)
    return reset


def save(con, days):
    ids = []
    for day in days:
        encoded = json.dumps(day, ensure_ascii=False)
        # Imports can repeat. Only explicit acceptance supersedes another
        # PDF plan for the same date, keeping its history and Google IDs.
        active = con.execute(
            "SELECT p.day_id,p.snapshot FROM pdf_plans p JOIN plan_days d ON d.id=p.day_id "
            "WHERE p.active=1 AND d.plan_date=?",
            (day["date"],),
        ).fetchall()
        if (
            len(active) == 1
            and active[0]["snapshot"] == encoded
            and not reset_videos(con, active[0]["day_id"], day)
        ):
            ids.append(active[0]["day_id"])
            continue
        con.executemany("UPDATE pdf_plans SET active=0 WHERE day_id=?", [(r["day_id"],) for r in active])
        windows = day["windows"]
        day_id = con.execute(
            "INSERT INTO plan_days(plan_date,window_start,window_end,created_at,status) "
            "VALUES(?,?,?,?,'confirmed')",
            (
                day["date"],
                pdf.clock(windows[0][0]),
                f"{windows[-1][1] // 60:02d}:{windows[-1][1] % 60:02d}",
                now(),
            ),
        ).lastrowid
        con.execute(
            "INSERT INTO pdf_plans(day_id,week_id,day,snapshot) VALUES(?,?,?,?)",
            (day_id, day["week"], day["index"], encoded),
        )
        con.executemany(
            "INSERT INTO plan_blocks(plan_day_id,position,block_type,subject,video_id,chunk,"
            "start_min,length_min,overflow,description) VALUES(?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    day_id,
                    i,
                    b["kind"],
                    b["subject"],
                    b["video"],
                    b["chunk"],
                    b["start"],
                    b["minutes"],
                    int(b["overflow"]),
                    " ".join(filter(None, [b["title"], b["chunk"]])),
                )
                for i, b in enumerate(day["blocks"])
            ],
        )
        ids.append(day_id)
    return ids


def save_position(day_id, vid, seconds, expected):
    """Move the playhead forward, without appending planned minutes or ticking practice."""
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT snapshot FROM pdf_plans WHERE day_id=? AND active=1", (day_id,)).fetchone()
        if not row:
            raise ValueError("This plan was replaced. Open its current revision in Planner.")
        day = json.loads(row[0])
        plan = day.get("watch", {}).get(str(vid))
        video = con.execute("SELECT * FROM videos WHERE id=? AND removed=0", (vid,)).fetchone()
        blocks = con.execute(
            "SELECT id, length_min FROM plan_blocks WHERE plan_day_id=? AND video_id=? AND block_type='video'",
            (day_id, vid),
        ).fetchall()
        if (
            not plan
            or not blocks
            or not video
            or video["status"] != "unwatched"
            or video["minutes"] != plan["duration"]
            or vid in reset_videos(con, day_id, day)
        ):
            raise ValueError("Lesson or duration changed. Review a fresh preview before saving.")
        raw = video["minutes"]
        keys = (f"vwatched_{vid}", f"vwatch_content_{vid}")
        settings = dict(con.execute("SELECT key,value FROM settings WHERE key IN (?,?)", keys))
        current = progress.raw_credit(settings, vid, raw)
        if current is None or current < plan["start"] or current >= raw * 60:
            raise ValueError("Review the current lesson in a fresh preview before saving.")
        if current != expected:
            raise ValueError("Progress changed. Reload the plan to see the latest saved position.")
        if not current < seconds <= raw * 60:
            raise ValueError(f"Enter a position after {current // 60}:{current % 60:02d} and up to {raw}:00.")
        card = progress.bookmark(day_id, video, seconds)
        # Custom plans and reset detection count whole checked blocks. A pause is
        # only a source-time cursor: never convert it into guessed block credit.
        checked = int(settings.get(keys[0], 0))
        if seconds == raw * 60:
            checked = max(checked, day["baseline"][str(vid)][1] + sum(b["length_min"] for b in blocks))
            con.execute("UPDATE videos SET status='watched' WHERE id=?", (vid,))
            con.executemany(
                "INSERT OR IGNORE INTO settings(key,value) VALUES(?,'1')",
                [(f"done_block_{b['id']}",) for b in blocks],
            )
        progress.write(con, vid, raw, seconds, checked)
        return card


def record(day_id, selected, observed=None):
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT snapshot FROM pdf_plans WHERE day_id=? AND active=1", (day_id,)).fetchone()
        if not row:
            raise ValueError("This plan was replaced. Open its current revision in Planner.")
        day = json.loads(row[0])
        tasks = {t["key"]: t for t in day["tasks"]}
        reset = reset_videos(con, day_id, day)
        blocks = con.execute(
            "SELECT b.*, s.value AS done FROM plan_blocks b LEFT JOIN settings s "
            "ON s.key='done_block_'||b.id WHERE plan_day_id=? ORDER BY position",
            (day_id,),
        ).fetchall()
        already = {b["id"] for b in blocks if b["done"]}
        for b in blocks:
            if b["id"] in selected and b["video_id"] in reset:
                raise ValueError(
                    "Watch credit was reset. Review a fresh preview before recording this lesson."
                )
            if b["id"] not in selected or b["id"] in already or b["block_type"] == "rest":
                continue
            task = tasks[day["blocks"][b["position"]]["key"]]
            if b["block_type"] == "practice":
                if task.get("review"):
                    raise ValueError("Review this exercise in a fresh preview before recording it.")
                con.execute("INSERT OR IGNORE INTO practice_done VALUES(?,?)", (task["key"], now()))
            else:
                credit_video(con, b, day, blocks, already, observed)
            con.execute("INSERT INTO settings(key,value) VALUES(?,'1')", (f"done_block_{b['id']}",))
            already.add(b["id"])


def credit_video(con, block, day, blocks, already, observed=None):
    """Only award minutes that still match this revision's starting credit.

    In particular, never resurrect old credit after a manual reset or add
    overlapping minutes from a concurrent accepted plan.
    """
    vid = block["video_id"]
    v = con.execute("SELECT status,minutes,course_id FROM videos WHERE id=? AND removed=0", (vid,)).fetchone()
    plan = day.get("watch", {}).get(str(vid))
    if not plan or not v or v["minutes"] != plan["duration"] or v["status"] != "unwatched":
        raise ValueError(
            "Lesson progress or timing changed. Review a fresh preview before adding watch credit."
        )
    raw, start, watch = plan["duration"], plan["start"], plan["watch_min"]
    parts = [p for p in blocks if p["video_id"] == vid]
    previous = [p for p in parts if p["position"] < block["position"]]
    if any(p["id"] not in already for p in previous):
        raise ValueError("Mark earlier parts of this video first.")
    prior_minutes = sum(p["length_min"] for p in previous)

    def position_at(minutes):
        return start + (raw * 60 - start) * min(watch, minutes) // watch

    keys = (f"vwatched_{vid}", f"vwatch_content_{vid}")
    settings = dict(con.execute("SELECT key,value FROM settings WHERE key IN (?,?)", keys))
    actual = progress.raw_credit(settings, vid, raw)
    # Older clients remain on the strict original block-boundary contract.
    # A fresh form can explicitly finish a block after saving a partial cursor.
    boundary = position_at(prior_minutes)
    expected = observed.get(vid, boundary) if observed is not None else boundary
    if actual is None or actual != expected or actual < boundary or actual >= raw * 60:
        raise ValueError(
            "Lesson progress or timing changed. Review a fresh preview before adding watch credit."
        )
    next_minutes = prior_minutes + block["length_min"]
    credit = max(actual, position_at(next_minutes))
    if observed is not None:
        observed[vid] = credit
    # Padding is scheduled, but it cannot increase the original video length.
    previous_planned = day["baseline"][str(vid)][1]
    progress.write(con, vid, raw, credit, max(previous_planned + next_minutes, int(settings.get(keys[0], 0))))
    if credit == raw * 60:
        con.execute("UPDATE videos SET status='watched' WHERE id=?", (vid,))


def view(day, cat, day_id=None):
    """Decorate a copy for display. Keep the original accepted timeline intact."""
    states = {}
    warnings = set()
    asof = pdf.today().isoformat()
    if "settings" in day and day["settings"] != cat.planning_settings(
        day["subjects"], day["week"], day["index"]
    ):
        warnings.add("Study settings or subject order changed.")
    if any(
        due < asof and not cat.practice_is_done(key)
        for key, due in day.get("practice_dependencies", {}).items()
    ):
        warnings.add("Earlier required practice is still unfinished.")
    for vid, due in day["dependencies"].items():
        v = cat.videos.get(int(vid))
        if due < asof and (not v or v["status"] != "watched"):
            warnings.add("An earlier projected lesson is still unfinished.")
    for vid, previous in day["baseline"].items():
        v = cat.videos.get(int(vid))
        if v and vid in day["dependencies"] and v["status"] == "watched":
            continue
        if not v or cat.stamp(int(vid))[: len(previous)] != previous:
            warnings.add("Local lesson progress or duration changed.")
    for t in day["tasks"]:
        state = t["status"]
        v = cat.videos.get(t["video"])
        if t.get("can_adjust") and cat.settings.get(pdf.adjustment_key(t["key"]), "") != t.get(
            "adjustment", ""
        ):
            warnings.add("Exercise choices changed.")
        if t["kind"] == "practice" and cat.practice_is_done(t["key"]):
            if state != "Completed":
                warnings.add("Practice completion changed.")
            state = "Completed"
        elif t["kind"] == "video" and v and v["status"] == "watched" and state != "Fulfilled":
            if state == "Shared" and t["target"] != t["video"]:
                warnings.add("A shared substitute was watched. Review the outstanding PDF target.")
            else:
                state = "Completed"
        elif state == "Fulfilled" and (not v or v["status"] != "watched"):
            state = "Pending"
        elif state == "Pending" and t["due"] < asof and t["role"] == "Required":
            state = "Overdue"
        states[t["key"]] = state
    blocks = []
    reset = set()
    if day_id:
        with db.connect() as con:
            reset = reset_videos(con, day_id, day)
            if reset:
                warnings.add("Watch credit was reset. Accept a fresh preview to record this lesson again.")
            blocks = list(
                con.execute(
                    "SELECT id,position FROM plan_blocks WHERE plan_day_id=? ORDER BY position", (day_id,)
                )
            )

    def clock(value):
        if day.get("focus_day") and value == 1440:
            return "24:00"
        return pdf.clock(value)

    timeline = []
    shown_pick = set()
    reviews = {t["key"] for t in day["tasks"] if t.get("review")}
    for i, b in enumerate(day["blocks"]):
        block_id = blocks[i]["id"] if blocks else None
        start = day["windows"][0][0] + b["start"]
        v = cat.videos.get(b["video"]) if b["kind"] == "video" else None
        play = video_player_url(v["id"]) if v and v["catalog_synced_at"] and v["id"] > 0 else None
        show_pick = b["kind"] == "video" and b["key"] not in shown_pick
        if show_pick:
            shown_pick.add(b["key"])
        timeline.append(
            dict(
                b,
                id=block_id,
                play_url=play,
                show_part_picker=show_pick,
                needs_review=b["key"] in reviews,
                start_time=clock(start),
                end_time=clock(start + b["minutes"]),
                done=(
                    (f"done_block_{block_id}" in cat.settings and b["video"] not in reset)
                    or states.get(b["key"]) in ("Completed", "Fulfilled")
                ),
            )
        )
    bookmarks = {}
    if day_id:
        for b in day["blocks"]:
            vid = b["video"]
            plan = day.get("watch", {}).get(str(vid))
            v = cat.videos.get(vid)
            if (
                not plan
                or not v
                or vid in reset
                or b["key"] in bookmarks
                or v["status"] != "unwatched"
                or v["minutes"] != plan["duration"]
            ):
                continue
            seconds = progress.raw_credit(cat.settings, vid, v["minutes"])
            if seconds is None or not plan["start"] <= seconds < v["minutes"] * 60:
                warnings.add("Review current playback positions in a fresh preview.")
                continue
            try:
                bookmarks[b["key"]] = progress.bookmark(day_id, v, seconds)
            except ValueError as exc:
                warnings.add(str(exc))
    summary = pdf.totals(day)
    deferred = {}
    scheduled = {}
    for b in day.get("deferred", []):
        deferred[b["key"]] = deferred.get(b["key"], 0) + b["minutes"]
    for b in timeline:
        if b["key"]:
            scheduled[b["key"]] = scheduled.get(b["key"], 0) + b["minutes"]
    visible, later = [], []
    for task in day["tasks"]:
        key = task["key"]
        (later if key in deferred and key not in scheduled else visible).append(task)
    groups = [(False, visible)]
    if deferred:
        groups.append((True, later))
    return dict(
        day,
        id=day_id,
        task_groups=groups,
        part_menus=pdf.part_options(day, cat) if not day_id else {},
        manual_order=bool(day.get("settings", {}).get(f"pdf_order_{day['week']}_{day['index']}")),
        windows_text=", ".join(f"{clock(a)}–{clock(b)}" for a, b in day["windows"]),
        deferred_minutes=deferred,
        deferred_total=sum(deferred.values()),
        scheduled_minutes=scheduled,
        deferred_video=sum(b["minutes"] for b in day.get("deferred", []) if b["kind"] == "video"),
        bookmarks=bookmarks,
        states=states,
        saved_cutoff=pdf.clock(day["sleep"]) if day.get("sleep") is not None else None,
        timeline=timeline,
        totals=summary,
        complete=sum(s in ("Completed", "Fulfilled") for s in states.values()),
        warnings=sorted(warnings),
    )


def overdue(cat):
    """List pending originals even when there is no later eligible PDF day."""
    asof = pdf.today().isoformat()
    out = []
    rows_by_due = {}
    for r in cat.rows:
        rows_by_due.setdefault(r["due"], []).append(r)
    for due, rows in rows_by_due.items():
        if due >= asof:
            continue
        d = pdf.Day(0, 0, due, "", [], [], None)
        pdf.Resolution(cat, d, {}, asof, ()).required(rows)
        for t in d.tasks:
            if t.status in ("Completed", "Fulfilled"):
                continue
            next_date = min(
                (r["due"] for r in cat.rows if r["subject"] == t.subject and r["due"] >= asof), default=None
            )
            out.append(
                dict(subject=t.subject, due=t.due, title=t.title or t.original, kind=t.kind, next=next_date)
            )
    return out
