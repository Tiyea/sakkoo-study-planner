"""Read-only, minute-based backlog and two counterfactual PDF schedules.

The unit is one unfinished media interval [actual playhead, end), not a
scheduled block.  A split lesson, a carried row and a second PDF reference
must never add the same playback twice.  Practice keeps its own identity.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import db, paths
from ..sakkoo import queue
from . import pdf_schedule as pdf
from . import progress


def local_now():
    return datetime.now(ZoneInfo(paths.TIMEZONE))


@dataclass(frozen=True)
class Item:
    key: str
    subject: str
    title: str
    kind: str
    minutes: int | None
    due: str = ""
    course: str = ""
    speed: float | None = None
    position: str = ""
    padding: int = 0
    note: str = ""
    video: int | None = None


def unique(items):
    seen = set()
    for item in items:
        if item.key not in seen:
            seen.add(item.key)
            yield item


def summary(items):
    rows = list(unique(items))
    known = sum(r.minutes for r in rows if r.minutes is not None)
    unknown = sum(r.minutes is None for r in rows)
    return dict(rows=rows, minutes=known if known or not unknown else None, unknown=unknown)


class Timing:
    """One speed lookup per course; only original media seconds are credited."""

    def __init__(self, settings):
        self.settings = settings
        self.speeds = {}
        self.mode, self.extra = queue.get_extra()

    def video(self, video, subject, course, cid, due=""):
        vid = video["id"]
        duration = video["minutes"]
        info = dict(
            key=f"video:{vid}",
            video=vid,
            subject=subject,
            title=video["title"],
            kind="video",
            course=course,
            due=due,
        )
        if not duration or duration < 0:
            return Item(**info, minutes=None, note="Missing duration")
        seconds = progress.raw_credit(self.settings, vid, duration)
        if seconds is None or seconds >= 60 * duration:
            return Item(**info, minutes=None, note="Confirm playback position")
        if cid not in self.speeds:
            self.speeds[cid] = queue.get_course_speed(cid)
        speed = self.speeds[cid]
        if not math.isfinite(speed) or speed <= 0 or not math.isfinite(self.extra):
            return Item(**info, minutes=None, note="Check playback settings")
        watch = math.ceil((duration * 60 - seconds) / (60 * speed))
        padding = math.ceil(duration * self.extra / 100) if self.mode == "percent" else int(self.extra)
        return Item(
            **info,
            minutes=watch,
            padding=max(0, padding),
            speed=speed,
            position=f"{seconds // 60}:{seconds % 60:02d} / {duration}:00",
        )


def course_tracks(timing=None):
    if timing is None:
        with db.connect() as con:
            timing = Timing(dict(con.execute("SELECT key,value FROM settings WHERE key LIKE 'vwatch%'")))
    tracks = queue.behind_by_track()
    for track in tracks:
        course = track["course_title"]
        if track["year"] != "untagged":
            course += f" · {track['year']}"
        track["remaining"] = summary(
            timing.video(v, track["subject"], course, track["course_id"]) for v in track["videos"]
        )
    return tracks


def _item(t, catalog, courses, timing):
    """Reuse the accepted lesson pick, even if a newer import would pick another."""
    key, kind = t["key"], t["kind"]
    info = dict(subject=t["subject"], title=t["title"] or t["original"], due=t["due"], kind=kind)
    if kind == "practice":
        if catalog.practice_is_done(key) or t["status"] == "Completed":
            return None
        minutes = t["minutes"]
        return Item(
            **info,
            key=min(catalog.equivalent_practice(key)),
            minutes=minutes if minutes and minutes > 0 else None,
            note=t.get("review", ""),
        )
    video = catalog.videos.get(t.get("video"))
    target = catalog.videos.get(t.get("target"))
    if target and target["status"] == "watched":
        return None
    if video and video["status"] == "watched":
        if t["status"] != "Shared" or t.get("video") == t.get("target"):
            return None
        video = target
    if not video or video["status"] == "skipped":
        return Item(**info, key=key, minutes=None, note="Review PDF mapping or lesson status")
    cid = video["course_id"]
    return timing.video(video, t["subject"], courses.get(cid, f"Course {cid}"), cid, t["due"])


def _windows(windows, saved_cutoff, cursor):
    end = saved_cutoff
    if end is not None and end < windows[0][0] and end < 360:
        end += 1440  # same convention as pdf.totals
    clipped = []
    for a, b in windows:
        start = max(a, cursor)
        finish = min(b, end) if end is not None else b
        if start < finish:
            clipped.append([start, finish])
    return clipped


def _timeline(items, subjects, windows):
    """Run the planner's existing split/rest rules, never extend the saved windows."""
    tasks = [
        pdf.Work(
            i.key,
            0,
            i.due,
            i.subject,
            i.title,
            i.kind,
            title=i.title,
            minutes=i.minutes + i.padding,
            base=i.minutes,
            video=i.video,
        )
        for i in items
        if i.minutes is not None
    ]
    blocks = pdf.timeline(tasks, subjects, windows or [[0, 0]])
    start = windows[0][0] if windows else 0
    return {
        (b["key"], b["chunk"]): (start + b["start"], start + b["start"] + b["minutes"])
        for b in blocks
        if b["kind"] != "rest"
    }, sum(b["minutes"] for b in blocks if b["kind"] == "rest")


def _scenario(day, baseline, proposed, moved):
    windows = day["remaining"]
    order = day["subjects"]
    before, _ = _timeline(baseline, order, windows)
    after, rests = _timeline(proposed, order, windows)
    unknown = sum(i.minutes is None for i in proposed)
    end = windows[-1][1] if windows else 0
    finish = max((b for _, b in after.values()), default=0)
    original = max((b for _, b in before.values()), default=0)
    by_key = {i.key: i for i in baseline + proposed}
    shifts = []
    for pair in dict.fromkeys([*after, *before]):
        key, chunk = pair
        a, b = before.get(pair), after.get(pair)
        shifts.append(
            dict(
                item=by_key[key],
                chunk=chunk,
                before=pdf.clock(a[0]) if a and windows else None,
                after=pdf.clock(b[0]) if b and windows else None,
                changed=a != b,
                catchup=key in moved,
                outside=b is not None and b[1] > end,
            )
        )
    return dict(
        finish=pdf.clock(finish) if finish and windows and not unknown else None,
        original=pdf.clock(original)
        if original and windows and all(i.minutes is not None for i in baseline)
        else None,
        overflow=max(0, finish - end),
        rests=rests,
        shifts=shifts,
        unknown=unknown,
        pending=len(proposed),
        padding=sum(i.padding for i in proposed),
        reviews=sum(bool(i.note) for i in proposed if i.minutes is not None),
        changes=sum(s["changed"] for s in shifts),
        blocked=[i for i in proposed if i.minutes is None],
    )


def _date_slots(cat, accepted, today):
    """Only the latest import of an unplanned week is eligible, never replaced plans."""
    slots = defaultdict(list)
    if cat:
        for row in cat.rows:
            if row["due"] >= today:
                slots[row["due"]].append(row)
    for stamp in accepted:
        if stamp >= today:
            slots[stamp] = []
    slots.setdefault(today, [])
    return dict(sorted(slots.items()))


def _load_day(stamp, accepted, imported, cat, asof, windows):
    if stamp in accepted:
        d = accepted[stamp]
        return d["subjects"].copy(), d["tasks"], d["windows"], d.get("sleep"), "Accepted"
    if not imported:
        return [], [], windows, None, "No PDF today"
    week, index = imported[0]["week_id"], imported[0]["day"]
    subjects = list(dict.fromkeys(r["subject"] for r in imported))
    order = json.loads(cat.settings.get(f"pdf_order_{week}_{index}", "[]"))
    subjects.sort(key=lambda s: order.index(s) if s in order else len(order))
    day = pdf.Day(week, index, stamp, "", subjects, windows, None)
    # No extra-lesson offers and no automatic carry-in: only the chosen subject moves.
    pdf.Resolution(cat, day, {}, asof, ()).required(imported)
    return subjects, day.snapshot()["tasks"], windows, None, "Imported · estimate"


def report(subject=None, day=None, windows=None, now=None):
    """Report from accepted revisions only. No draft token, approval, sync or write."""
    now = (now or local_now()).astimezone(ZoneInfo(paths.TIMEZONE))
    today = now.date().isoformat()
    cursor = 60 * now.hour + now.minute + int(bool(now.second or now.microsecond))
    with db.connect() as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        revisions = list(
            con.execute(
                "SELECT d.plan_date,p.snapshot FROM pdf_plans p JOIN plan_days d ON d.id=p.day_id "
                "WHERE p.active=1 AND d.status IN ('confirmed','pushed') ORDER BY p.day_id"
            )
        )
        accepted = {d: json.loads(snapshot) for d, snapshot in revisions}
        courses = dict(con.execute("SELECT id,title FROM courses"))
        latest = {}
        for wid, start in con.execute("SELECT id,j_start FROM schedule_weeks ORDER BY id"):
            try:
                latest[pdf.week_start(start)] = wid
            except ValueError:
                continue
        cat = pdf.Catalog(con, latest[max(latest)]) if latest else None
        settings = (
            cat.settings
            if cat
            else dict(con.execute("SELECT key,value FROM settings WHERE key LIKE 'vwatch%'"))
        )
        timing = Timing(settings)
        courses_behind = summary(i for track in course_tracks(timing) for i in track["remaining"]["rows"])

    def resolve(task):
        return _item(task, cat, courses, timing)

    # A carried row can survive across multiple active days. Keep only the
    # last accepted pick for that assignment, then merge shared intervals.
    originals = {}
    if cat:
        for plan in accepted.values():
            for task in plan["tasks"]:
                if task["role"] == "Required" and task["due"] < today:
                    originals[task["key"]] = task
    pending = [i for t in originals.values() if (i := resolve(t)) is not None]
    pending.sort(key=lambda i: i.due)
    overdue = summary(pending)
    overlap = {i.key for i in courses_behind["rows"]} & {i.key for i in overdue["rows"]}
    choices = list(dict.fromkeys(i.subject for i in pending))
    subject = subject if subject in choices else (choices[0] if choices else None)
    slots = _date_slots(cat, accepted, today)
    date = day if day in slots else today
    # Catalog has already chosen the latest confirmed import per week.
    # An unplanned date is context, not debt: its work may be done or carried.
    unplanned = {}
    if cat:
        for row in cat.rows:
            if row["due"] < today and row["due"] not in accepted:
                unplanned[row["due"]] = row["week_id"]
    result = dict(
        unplanned=unplanned,
        today=today,
        time=now.strftime("%H:%M"),
        dates=list(slots),
        date=date,
        subject=subject,
        subjects=choices,
        overdue=overdue,
        courses=courses_behind,
        overlap=overlap,
        days=[],
        selected=None,
        no_next=False,
    )
    if not subject:
        return result
    late = list(unique(i for i in pending if i.subject == subject))
    moved = {i.key for i in late}
    result["selected"] = summary(late)

    def has_subject(stamp):
        if stamp in accepted:
            return subject in accepted[stamp]["subjects"]
        return any(r["subject"] == subject for r in slots[stamp])

    following = next((stamp for stamp in slots if stamp > date and has_subject(stamp)), None)
    result["no_next"] = not following
    seen = [set(), set(), set()]
    for idx, stamp in enumerate([date, following] if following else [date]):
        order, tasks, wins, cutoff, source = _load_day(
            stamp, accepted, slots[stamp], cat, today, windows or [[780, 1125]]
        )
        assigned = subject in order
        if not assigned:
            order.append(subject)
        row = dict(
            date=stamp,
            source=source,
            subjects=order,
            assigned=assigned,
            windows=", ".join(f"{pdf.clock(a)}–{pdf.clock(b)}" for a, b in wins),
            saved_cutoff=pdf.clock(cutoff) if cutoff is not None else None,
            remaining=_windows(wins, cutoff, cursor if stamp == today else 0),
        )
        current = [i for t in tasks if (i := resolve(t)) is not None]
        # If a *current* assignment also needs a shared video, it stays on
        # its first required day even when a late reference is deferred.
        base = [i for i in current if not (i.due < today and i.subject == subject)]
        cases = []
        for prior, work in zip(
            seen, (current, late + base if not idx else base, base if not idx else late + base), strict=True
        ):
            items = list(unique(i for i in work if i.key not in prior))
            prior.update(i.key for i in items)
            cases.append(items)
        row["first"] = _scenario(row, cases[0], cases[1], moved)
        row["later"] = _scenario(row, cases[0], cases[2], moved) if following else None
        result["days"].append(row)
    return result
