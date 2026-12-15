"""Resolve confirmed counselor rows against local progress, without writing progress."""

from __future__ import annotations

import json
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import jdatetime

from .. import db, paths
from ..mapping.resolve import stated_grade_chapter
from ..sakkoo import queue
from ..text import normalize
from . import progress
from .engine import REST_MIN, QueueItem, _split

GRADE_BY_YEAR = {"دهم": 10, "یازدهم": 11, "دوازدهم": 12}


def today():
    return datetime.now(ZoneInfo(paths.TIMEZONE)).date()


def week_start(value):
    try:
        return jdatetime.date(*(int(n) for n in value.split("/"))).togregorian()
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("Review the imported week's Jalali start date before planning.") from exc


def clock(minutes):
    days, within = divmod(minutes, 1440)
    return f"{within // 60:02d}:{within % 60:02d}" + (f" (+{days}d)" if days else "")


@dataclass
class Work:
    key: str
    row: int
    due: str
    subject: str
    original: str
    kind: str
    title: str = ""
    status: str = "Pending"
    reason: str = ""
    progress: str = ""
    minutes: int = 0
    base: int = 0
    video: int | None = None
    role: str = "Required"
    source: str = ""
    review: str = ""
    target: int | None = None
    adjustment: str = ""
    can_adjust: bool = False
    reconcile: bool = False


@dataclass
class Day:
    week: int
    index: int
    date: str
    jalali: str
    subjects: list
    windows: list
    sleep: int | None
    tasks: list[Work] = field(default_factory=list)
    blocks: list = field(default_factory=list)
    offers: list = field(default_factory=list)
    dependencies: dict = field(default_factory=dict)
    baseline: dict = field(default_factory=dict)
    projected: bool = False
    practice_dependencies: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    watch: dict = field(default_factory=dict)

    def snapshot(self):
        return asdict(self)


def timeline(tasks, subjects, windows):
    """Place whole legacy split chunks across windows. Show every excess minute."""
    blocks = []
    start = cursor = windows[0][0]
    wi = 0

    def place(kind, minutes, task=None, chunk=""):
        nonlocal cursor, wi
        while wi + 1 < len(windows) and cursor + minutes > windows[wi][1]:
            wi += 1
            cursor = max(cursor, windows[wi][0])
        blocks.append(
            dict(
                kind=kind,
                start=cursor - start,
                minutes=minutes,
                overflow=cursor + minutes > windows[-1][1],
                key=task.key if task else "",
                title=task.title if task else "Rest",
                subject=task.subject if task else "",
                video=task.video if task and kind == "video" else None,
                chunk=chunk,
                role=task.role if task else "Rest",
            )
        )
        cursor += minutes

    for subject in subjects:
        for t in tasks:
            if t.subject != subject or not t.minutes or t.status not in ("Pending", "Overdue"):
                continue
            item = QueueItem(t.kind, subject, t.video, t.title, t.minutes, t.base)
            for piece in _split([item]):
                if blocks:
                    # As in the custom planner, a gap can supply the rest
                    # when it won't fit at the end of the current window.
                    if (
                        wi + 1 < len(windows)
                        and cursor + REST_MIN > windows[wi][1]
                        and windows[wi + 1][0] - cursor >= REST_MIN
                    ):
                        wi += 1
                        cursor = windows[wi][0]
                    else:
                        place("rest", REST_MIN)
                place(t.kind, piece.minutes, t, piece.chunk_note)
    return blocks


def focused_blocks(proposed, subjects, windows, *, manual_order=False):
    """Fit whole PDF chunks; keep unscheduled work separate and untimed.

    Keep the existing order when it fits. On an overloaded day, give each
    subject a turn in PDF order before repeating the first. A manually saved
    subject order takes precedence over that rotation. Never advance past a
    subject's unfinished first piece (including prerequisites for practice).
    """
    if not any(b["overflow"] for b in proposed):
        return proposed, []

    queues = {subject: deque() for subject in subjects}
    for block in proposed:
        if block["kind"] != "rest":
            queues[block["subject"]].append(block)
    order = [s for s in subjects if queues[s]]
    first = windows[0][0]
    scheduled = []
    end = None
    for start, stop in windows:
        while order:
            cursor = max(start, end) if end is not None else start
            # A long gap already provides a break, but no gap is study time.
            rest = REST_MIN if end is not None and cursor - end < REST_MIN else 0
            choices = order[:1] if manual_order else order
            subject = next((s for s in choices if cursor + rest + queues[s][0]["minutes"] <= stop), None)
            if subject is None:
                break
            block = queues[subject].popleft()
            if rest:
                scheduled.append(
                    dict(
                        kind="rest",
                        start=cursor - first,
                        minutes=rest,
                        overflow=False,
                        key="",
                        title="Rest",
                        subject="",
                        video=None,
                        chunk="",
                        role="Rest",
                    )
                )
                cursor += rest
            scheduled.append(dict(block, start=cursor - first, overflow=False))
            end = cursor + block["minutes"]
            if not queues[subject]:
                order.remove(subject)
            elif not manual_order:
                order.remove(subject)
                order.append(subject)
    deferred = [
        dict(key=b["key"], minutes=b["minutes"], chunk=b["chunk"], kind=b["kind"])
        for subject in subjects
        for b in queues[subject]
    ]
    return scheduled, deferred


def totals(day):
    blocks = day["blocks"]
    windows = day["windows"]
    capacity = sum(end - start for start, end in windows)
    finish = windows[0][0] + max((b["start"] + b["minutes"] for b in blocks), default=0)
    total = sum(b["minutes"] for b in blocks)
    sleep = day.get("sleep")  # Compatibility with older accepted snapshots.
    if sleep is not None and sleep < windows[0][0] and sleep < 6 * 60:
        sleep += 1440
    end_label = clock(finish)
    if day.get("focus_day"):
        if not blocks:
            end_label = "—"
        elif finish == 1440:
            end_label = "24:00"
    return dict(
        capacity=capacity,
        total=total,
        finish=end_label,
        remaining=capacity - total,
        deficit=max(0, total - capacity, finish - windows[-1][1]),
        midnight=finish > 1440 or (finish == 1440 and not day.get("focus_day")),
        sleep=bool(blocks) and sleep is not None and finish > sleep,
        rest=sum(b["minutes"] for b in blocks if b["kind"] == "rest"),
        video=sum(b["minutes"] for b in blocks if b["role"] == "Required" and b["kind"] == "video"),
        practice=sum(b["minutes"] for b in blocks if b["role"] == "Required" and b["kind"] == "practice"),
        extra=sum(b["minutes"] for b in blocks if b["role"] not in ("Rest", "Required")),
    )


class Catalog:
    def __init__(self, con, week):
        self.settings = dict(con.execute("SELECT key,value FROM settings"))
        self.done = {r[0] for r in con.execute("SELECT task_key FROM practice_done")}
        self.videos = {}
        self.tracks = defaultdict(list)
        for r in con.execute(
            "SELECT v.*,s.title AS section_title,s.year,c.synced_at AS catalog_synced_at FROM videos v "
            "JOIN sections s ON s.id=v.section_id AND s.course_id=v.course_id "
            "JOIN courses c ON c.id=v.course_id "
            "WHERE v.removed=0 ORDER BY s.course_id,s.position,v.position,v.id"
        ):
            v = dict(r)
            year = queue._effective_year(dict(title=v["section_title"], year=v["year"]), v["course_id"])
            track = (v["course_id"], year)
            v["track"] = track
            self.tracks[track].append(v)
            self.videos[v["id"]] = v
        # Retain the latest accepted actual substitute for each PDF slot.
        # A projected or shared marker alone is never completion evidence.
        self.previous = {}
        self.legacy_practice = {}
        for r in con.execute("SELECT snapshot FROM pdf_plans ORDER BY day_id"):
            saved = json.loads(r[0])
            for t in saved["tasks"]:
                if (
                    t["role"] == "Required"
                    and t["video"]
                    and t["status"] in ("Pending", "Overdue", "Fulfilled")
                ):
                    prior = self.previous.get(t["key"], {})
                    explicit = saved.get("part_choices", {}).get(t["key"]) == t["video"]
                    same_fulfilled = (
                        t["status"] == "Fulfilled"
                        and prior.get("manual_part")
                        and prior.get("video") == t["video"]
                    )
                    self.previous[t["key"]] = dict(t, manual_part=bool(explicit or same_fulfilled))
                if t["kind"] == "practice" and t["key"] in self.done and "@" not in t["key"]:
                    self.legacy_practice[t["key"]] = t["title"]
        # Keep imports immutable; use just one revision of each older week.
        starts = {}
        for r in con.execute("SELECT id,j_start FROM schedule_weeks ORDER BY id"):
            try:
                starts[r["id"]] = week_start(r["j_start"])
            except ValueError:
                if r["id"] == week:
                    raise
        if week not in starts:
            raise ValueError("Choose a confirmed PDF week.")
        self.start = starts[week]
        latest = {start: wid for wid, start in starts.items() if start < self.start}
        chosen = {*latest.values(), week}
        self.rows = []
        for r in con.execute("SELECT * FROM schedule_rows WHERE row_type!='skip' ORDER BY day,slot,id"):
            if r["week_id"] not in chosen:
                continue
            row = dict(r)
            row["due"] = (starts[r["week_id"]] + timedelta(days=row["day"])).isoformat()
            row["subject"] = row["subject"] or "Unresolved subject"
            self.rows.append(row)
        self.rows.sort(key=lambda row: row["due"])
        # Keep import/revision rows untouched. Match only identical assignments
        # (including slot, timing, text, course/lesson picks and original dates).
        self.practice_aliases = defaultdict(set)
        canonical = defaultdict(list)
        for r in con.execute(
            "SELECT r.*,w.j_end FROM schedule_rows r JOIN schedule_weeks w ON w.id=r.week_id "
            "WHERE r.row_type IN ('review','makeup','practice','video') ORDER BY r.id"
        ):
            if r["week_id"] not in starts:
                continue
            key = (
                starts[r["week_id"]],
                r["j_end"],
                r["day"],
                r["slot"],
                r["row_type"],
                r["subject"],
                r["raw_topic"],
                r["activity"],
                r["tests"],
                r["source"],
                r["slot_minutes"],
                tuple(mapped_ids(r)),
            )
            canonical[key].append(r["id"])
        for ids in canonical.values():
            if len(ids) > 1:
                for rid in ids:
                    self.practice_aliases[rid].update(r for r in ids if r != rid)

    def equivalent_practice(self, key):
        yield key
        parts = key.split(":")
        i = 2 if len(parts) > 2 and parts[:2] == ["p", "v"] else 1
        if len(parts) <= i or parts[0] != "p":
            return
        row, sep, selected = parts[i].partition("@")
        if row.isdigit():
            for prior in sorted(self.practice_aliases[int(row)], reverse=True):
                parts[i] = str(prior) + sep + selected
                yield ":".join(parts)

    def practice_is_done(self, key):
        return any(k in self.done for k in self.equivalent_practice(key))

    def planning_settings(self, subjects, week, index):
        keys = {"practice_policy_" + s for s in subjects}
        keys.update(
            {
                f"pdf_order_{week}_{index}",
                "test_min_default",
                "speed_default",
                queue.SPEED_COURSES_KEY,
                queue.EXTRA_FLAT_KEY,
                queue.EXTRA_MODE_KEY,
                queue.EXTRA_PERCENT_KEY,
            }
        )
        return {k: self.settings[k] for k in sorted(keys) if k in self.settings}

    def policy(self, subject):
        return json.loads(self.settings.get("practice_policy_" + subject, "{}"))

    def practice(self, subject, pdf=None):
        policy = self.policy(subject)
        if pdf and pdf > 0 and not policy.get("override"):
            return pdf, "PDF slot"
        if policy:
            return policy["minutes"], "Subject override" if pdf else "Subject setting"
        minutes = int(self.settings.get("test_min_default", "75"))
        return minutes if minutes > 0 else 75, "Default practice setting"

    def stamp(self, vid):
        v = self.videos[vid]
        return [
            v["status"],
            int(self.settings.get(f"vwatched_{vid}", 0)),
            v["minutes"],
            self.settings.get(f"vwatch_content_{vid}"),
        ]

    def instruction(self, task, v):
        raw = v["minutes"]
        task.video, task.title = v["id"], v["title"]
        if not raw or raw < 0:
            task.status, task.reason = "Unresolved", "Missing video duration. Review the library duration."
            return
        seconds = progress.raw_credit(self.settings, v["id"], raw)
        if seconds is None or seconds >= raw * 60:
            task.status, task.reconcile = "Unresolved", True
            task.reason = (
                "Confirm the actual video timestamp. Older planned minutes are not a playback position."
            )
            return
        try:
            watch, total = progress.remaining(raw, seconds, v["course_id"])
        except (ValueError, TypeError, OverflowError):
            task.status, task.reason = "Unresolved", "Review the speed and time settings."
            return
        task.minutes = total
        task.base = watch
        task.source = "Content remaining at current speed, with configured extra time"
        if seconds:
            task.source += f" · resume at {seconds // 60}:{seconds % 60:02d} in the video"
        return {"duration": raw, "start": seconds, "watch_min": watch}


def new_task(row, key, kind):
    return Work(
        key,
        row["id"],
        row["due"],
        row["subject"],
        " · ".join(dict.fromkeys(t for t in (row["raw_topic"], row["activity"]) if t)) or "PDF slot",
        kind,
    )


def mapped_ids(row):
    try:
        ids = [v["id"] for v in json.loads(row["resolution"] or "{}").get("videos", [])]
        return list(dict.fromkeys(ids)) if all(type(v) is int for v in ids) else []
    except (ValueError, KeyError, TypeError, AttributeError):
        return []


def practice_pairs(rows):
    """Link only a specific lesson or an explicit neighboring video reference."""
    pairs = {}
    for row in rows:
        if row["row_type"] != "practice":
            continue
        topic = normalize(row["raw_topic"])
        wording = topic + " " + normalize(row["activity"])
        linked = "ویدیو" in wording or "ویدئو" in wording
        candidates = [
            v
            for v in rows
            if v["row_type"] == "video"
            and v["subject"] == row["subject"]
            and v["due"] == row["due"]
            and v["id"] not in pairs
        ]
        exact = [v for v in candidates if normalize(v["raw_topic"]) and normalize(v["raw_topic"]) == topic]
        if len(exact) == 1:
            pairs[exact[0]["id"]] = row
        elif linked:
            adjacent = [v for v in candidates if abs(v["slot"] - row["slot"]) == 1]
            if len(adjacent) == 1:
                pairs[adjacent[0]["id"]] = row
    return pairs


def adjustment_key(task_key):
    return "pdf_exercises_" + task_key


def can_pick_part(cat, anchor, candidate):
    """Use only the active, unfinished parts of one confirmed lesson section."""
    if (
        not anchor
        or not candidate
        or candidate["track"] != anchor["track"]
        or candidate["section_id"] != anchor["section_id"]
        or candidate["status"] != "unwatched"
        or not candidate["minutes"]
        or candidate["minutes"] < 1
    ):
        return False
    seconds = progress.raw_credit(cat.settings, candidate["id"], candidate["minutes"])
    return seconds is not None and 0 <= seconds < candidate["minutes"] * 60


def part_options(day, cat):
    if not day.get("focus_day"):
        return {}
    eligible = [
        t
        for t in day["tasks"]
        if t["role"] == "Required"
        and t["kind"] == "video"
        and t["status"] in ("Pending", "Overdue")
        and t["minutes"] > 0
    ]
    used = {b["video"] for b in day["blocks"] if b["video"]}
    used.update(t["video"] for t in day["tasks"] if t["kind"] == "video" and t["minutes"] > 0)
    menus = {}
    for task in eligible:
        anchor = cat.videos.get(task["video"])
        if not anchor:
            continue
        reserved = {vid for key, vid in day.get("auto_parts", {}).items() if key != task["key"]}
        options = [
            {"id": v["id"], "title": v["title"]}
            for v in cat.tracks[anchor["track"]]
            if (v["id"] == anchor["id"] or v["id"] not in used | reserved) and can_pick_part(cat, anchor, v)
        ]
        if len(options) > 1 or task["key"] in day.get("part_choices", {}):
            menus[task["key"]] = options
    return menus


class Resolution:
    def __init__(self, catalog, day, projected, asof, approvals, *, focus_day=False, part_choices=None):
        self.cat, self.day, self.projected = catalog, day, projected
        self.asof, self.approvals = asof, approvals
        self.focus_day = focus_day
        self.part_choices = (part_choices or {}) if focus_day else {}
        self.applied_parts = {}
        self.auto_parts = {}
        self.selected = set()
        self.targets = {}

    def video(self, row, target, reserved):
        cat, day = self.cat, self.day
        t = new_task(row, f"v:{row['id']}:{target}", "video")
        t.target = target
        v = cat.videos.get(target)
        if not v:
            t.status, t.reason = "Unresolved", "Target missing from the active library. Review the mapping."
            return t
        track = cat.tracks[v["track"]]
        order = track.index(v)
        grade = GRADE_BY_YEAR.get(v["track"][1])
        stated = stated_grade_chapter(row["raw_topic"]) if self.focus_day else None
        if stated and grade and grade != stated[0]:
            t.title, t.status = v["title"], "Unresolved"
            t.reason = f"PDF grade does not match the confirmed lesson (Grade {grade}). Review the mapping."
            return t
        # A known grade gives a safe sequence within this exact course.
        # Untagged sections do not prove that earlier videos share a grade.
        prefix = [v] if self.focus_day and grade is None else track[: order + 1]
        day.baseline.update({str(x["id"]): cat.stamp(x["id"]) for x in prefix})
        t.progress = "Watched: " + (
            ", ".join(x["title"] for x in prefix if x["status"] == "watched") or "none through target"
        )
        skipped = [x["title"] for x in prefix if x["status"] == "skipped"]
        if skipped:
            t.progress += " · Skipped: " + ", ".join(skipped)
        previous = cat.previous.get(t.key, {})
        old = cat.videos.get(previous.get("video"))
        t.title, t.video = v["title"], target
        credited = (
            old
            and old["status"] == "watched"
            and (
                old in prefix
                or (
                    self.focus_day
                    and previous.get("manual_part")
                    and old["track"] == v["track"]
                    and old["section_id"] == v["section_id"]
                )
            )
        )
        if credited:
            day.baseline[str(old["id"])] = cat.stamp(old["id"])
        if v["status"] == "watched" or credited:
            if credited:
                t.title, t.video = old["title"], old["id"]
            t.status, t.reason = (
                "Fulfilled",
                "Actual watched record for the target or its accepted substitute.",
            )
            return t
        if v["status"] == "skipped":
            t.status, t.reason = (
                "Unresolved",
                "PDF target is marked skipped. Review its mapping or local status.",
            )
            return t
        if target in self.projected:
            t.status, t.reason = "Projected", "This target is planned on an earlier day."
            return t
        eligible = [
            x
            for x in prefix
            if x["status"] == "unwatched" and x["id"] not in self.projected and x["id"] not in reserved
        ]
        if not eligible:
            t.status, t.reason = "Shared", "Covered by another instruction block in this plan."
            return t
        automatic = eligible[0]
        candidate = cat.videos.get(self.part_choices.get(t.key))
        manual = (
            can_pick_part(cat, automatic, candidate)
            and candidate["id"] not in self.selected
            and candidate["id"] not in reserved
        )
        if manual:
            chosen = candidate
            t.reason = f"Part chosen for this preview. PDF target: {v['title']}"
        elif self.focus_day and grade and automatic != v:
            chosen = automatic
            label = f"Chapter {stated[1]} · {v['title']}" if stated else v["title"]
            t.reason = f"Continue from your progress (Grade {grade}). PDF target: {label}"
        else:
            chosen = automatic
            t.reason = (
                "Earliest unfinished lesson in course order."
                if chosen != v
                else "Next unfinished PDF lesson."
            )
        plan = cat.instruction(t, chosen)
        if t.status == "Unresolved":
            return t
        if self.focus_day:
            self.auto_parts[t.key] = automatic["id"]
        reserved.add(t.video)
        if manual:
            # Keep independently assigned automatic slots stable and record
            # the correct source of partial/completion credit on acceptance.
            reserved.add(automatic["id"])
            self.applied_parts[t.key] = chosen["id"]
            day.baseline[str(chosen["id"])] = cat.stamp(chosen["id"])
        if t.video in self.selected:
            t.status, t.reason = "Shared", "Same unfinished lesson as another requirement today."
            t.minutes = 0
        self.selected.add(t.video)
        day.watch[str(t.video)] = plan
        if order > self.targets.get(v["track"], (None, -1))[1]:
            self.targets[v["track"]] = (row, order)
        return t

    def practice(self, row, key, paired=None, pdf=True, role="Required"):
        t = new_task(row, key, "practice")
        t.role = role
        t.minutes, t.source = self.cat.practice(t.subject, row["slot_minutes"] if pdf else None)
        t.title = t.original if pdf else "Lesson practice"
        if paired:
            titles = ", ".join(p.title for p in paired if p.title)
            t.title = "Practice · " + (titles or "review lesson mapping")
            changed = any(p.target != p.video for p in paired)
            uncertain = any(not p.video or p.status == "Unresolved" for p in paired)
            # An exercise decision or tick for part 2 must never apply to part 3.
            if not uncertain and role == "Required":
                t.key = key + "@" + ",".join(str(p.video) for p in paired)
            if uncertain:
                t.review = "Resolve the instructional lesson before choosing exercises."
            elif role == "Required":
                t.can_adjust = True
                t.adjustment = self.cat.settings.get(adjustment_key(t.key), "")
                if t.adjustment:
                    t.title += " · " + t.adjustment
                    t.reason = "Exercises chosen for this lesson."
                elif (
                    pdf
                    and changed
                    and (
                        row["tests"]
                        or row["source"] not in (None, "", ".")
                        or any(c.isdigit() for c in t.original)
                    )
                ):
                    t.review = "Choose exercises for the selected lesson. Original references are shown for review only."
        elif (
            pdf
            and row["row_type"] == "practice"
            and any(marker in normalize(t.original) for marker in ("ویدیو", "ویدئو", "پارت", "درس "))
        ):
            t.can_adjust = True
            t.adjustment = self.cat.settings.get(adjustment_key(t.key), "")
            if t.adjustment:
                t.title = t.adjustment
            else:
                t.title = "Practice · review lesson link"
                t.review = "No unambiguous lesson link. Confirm suitable exercises before starting."
        if row["tests"] is not None and pdf:
            t.source += f" · PDF workload: {row['tests']} exercises"
        if row["source"] and pdf:
            t.source += " · " + row["source"]
        if self.cat.practice_is_done(t.key) or (paired and self.cat.legacy_practice.get(key) == t.title):
            t.can_adjust = False
            t.review = ""
            t.status, t.reason = "Completed", "Practice explicitly recorded as complete."
        return t

    def required(self, rows):
        pairs = practice_pairs(rows)
        paired_ids = {r["id"] for r in pairs.values()}
        reserved = defaultdict(set)
        for row in rows:
            if row["id"] in paired_ids:
                continue
            rid, kind = row["id"], row["row_type"]
            items = []
            if kind == "video":
                ids = mapped_ids(row)
                if ids and all(v in self.cat.videos for v in ids):
                    tracks = {self.cat.videos[v]["track"] for v in ids}
                    if len(tracks) == 1:
                        order = {v["id"]: i for i, v in enumerate(self.cat.tracks[tracks.pop()])}
                        items = [self.video(row, v, reserved[row["due"]]) for v in sorted(ids, key=order.get)]
                if not items:
                    t = new_task(row, f"row:{rid}", "video")
                    t.status, t.reason = "Unresolved", "Review the course, target and lesson order."
                    items.append(t)
                pair = pairs.get(rid)
                if pair:
                    items.append(self.practice(pair, f"p:{pair['id']}", items))
                elif not self.focus_day:
                    # Only the legacy/multi-day policy bundles work with a video.
                    items.extend([self.practice(row, f"p:{t.key}", [t], False) for t in list(items)])
            elif kind in ("practice", "review", "makeup"):
                item = self.practice(row, f"p:{rid}")
                if kind != "practice":
                    item.title = f"{kind.title()} · {item.original}"
                items.append(item)
            else:
                t = new_task(row, f"row:{rid}", "unresolved")
                t.status, t.reason = (
                    "Unresolved",
                    "Review this PDF assignment and choose its course or activity.",
                )
                items.append(t)
            for t in items:
                if t.due < self.day.date and t.status in ("Completed", "Fulfilled"):
                    continue
                if t.due < self.asof and t.status == "Pending":
                    t.status = "Overdue"
                self.day.tasks.append(t)

    def extras(self):
        day, cat = self.day, self.cat

        def fits(items):
            blocks = timeline(day.tasks + items, day.subjects, day.windows)
            return (
                not any(b["overflow"] for b in blocks)
                and not totals(dict(blocks=blocks, windows=day.windows, sleep=day.sleep))["sleep"]
            )

        if any(t.status == "Unresolved" for t in day.tasks) or not fits([]):
            return
        for track, (row, limit) in self.targets.items():
            videos = cat.tracks[track]
            graded = track[1] in GRADE_BY_YEAR
            if (
                self.focus_day
                and graded
                and any(
                    v["status"] == "unwatched" and v["id"] not in self.selected for v in videos[: limit + 1]
                )
            ):
                # Do not offer work past a PDF target if any lesson en route
                # is still unplanned. The selected day's scope stays intact.
                continue
            for i, v in enumerate(videos):
                vid = v["id"]
                if v["status"] != "unwatched" or vid in self.selected or vid in self.projected:
                    continue
                if self.focus_day and (
                    i <= limit or (not graded and v["section_id"] != videos[limit]["section_id"])
                ):
                    # Extras never jump ahead across an unknown grade boundary.
                    continue
                key = f"extra:{day.week}:{day.index}:{vid}"
                t = new_task(row, key, "video")
                t.due = day.date
                t.role = "Catch-up" if i <= limit else "Approved extra"
                plan = cat.instruction(t, v)
                if t.status == "Unresolved":
                    break
                items = [t]
                if not self.focus_day:
                    p = self.practice(row, key + ":practice", [t], False, t.role)
                    p.due = day.date
                    items.append(p)
                if not fits(items):
                    break
                if i > limit and [day.index, vid] not in self.approvals:
                    day.offers.append(
                        dict(
                            video=vid,
                            title=v["title"],
                            subject=row["subject"],
                            minutes=sum(item.minutes for item in items),
                        )
                    )
                    break
                t.reason = (
                    "Within the PDF target." if i <= limit else "Explicitly approved beyond the PDF target."
                )
                day.tasks.extend(items)
                self.selected.add(vid)
                day.baseline[str(vid)] = cat.stamp(vid)
                day.watch[str(vid)] = plan


def generate(
    week,
    indices,
    windows,
    sleep=None,
    approvals=(),
    asof=None,
    declines=(),
    *,
    focus_day=False,
    include_review=False,
    part_choices=None,
):
    if focus_day and len(indices) != 1:
        raise ValueError("Select exactly one PDF day to plan within its study windows.")
    asof = (asof or today()).isoformat()
    with db.connect() as con:
        cat = Catalog(con, week)
    projected, days, recovered = {}, [], set()
    projected_practice = {}
    for index in indices:
        when = cat.start + timedelta(days=index)
        stamp = when.isoformat()
        current = [r for r in cat.rows if r["week_id"] == week and r["day"] == index]
        # Exclude only the confirmed PDF review category, never an incidental
        # word in a topic, a make-up slot or an exercise that needs review.
        excluded = 0
        if focus_day and not include_review:
            excluded = sum(r["row_type"] == "review" for r in current)
            current = [r for r in current if r["row_type"] != "review"]
        subjects = list(dict.fromkeys(r["subject"] for r in current))
        order = json.loads(cat.settings.get(f"pdf_order_{week}_{index}", "[]"))
        subjects.sort(key=lambda s: order.index(s) if s in order else len(order))
        day = Day(
            week,
            index,
            stamp,
            jdatetime.date.fromgregorian(date=when).strftime("%Y/%m/%d"),
            subjects,
            windows,
            sleep,
            settings=cat.planning_settings(subjects, week, index),
        )
        older = [
            r
            for r in cat.rows
            if stamp >= asof and r["due"] < asof and r["subject"] in subjects and r["id"] not in recovered
        ]
        resolver = Resolution(
            cat, day, projected, asof, approvals, focus_day=focus_day, part_choices=part_choices
        )
        resolver.required(current if focus_day else older + current)
        used_tracks = {cat.videos[v]["track"] for v in resolver.selected}
        day.dependencies = {
            str(v): due
            for v, due in projected.items()
            if cat.videos[v]["track"] in used_tracks or any(t.target == v for t in day.tasks)
        }
        day.practice_dependencies = {k: due for k, (s, due) in projected_practice.items() if s in subjects}
        day.projected = bool(day.dependencies or day.practice_dependencies)
        resolver.extras()
        day.offers = [o for o in day.offers if [index, o["video"]] not in declines]
        day.blocks = timeline(day.tasks, subjects, windows)
        if stamp >= asof:
            recovered.update(t.row for t in day.tasks)
            projected.update({v: stamp for v in resolver.selected})
            projected_practice.update(
                {
                    t.key: (t.subject, stamp)
                    for t in day.tasks
                    if t.role == "Required" and t.kind == "practice" and t.status in ("Pending", "Overdue")
                }
            )
        if focus_day:
            choices_snapshot = (
                dict(part_choices=resolver.applied_parts, auto_parts=resolver.auto_parts)
                if resolver.applied_parts
                else {}
            )
            day.blocks, deferred = focused_blocks(day.blocks, subjects, windows, manual_order=bool(order))
            days.append(
                dict(
                    day.snapshot(),
                    focus_day=True,
                    deferred=deferred,
                    include_review=include_review,
                    reviews_excluded=excluded,
                    **choices_snapshot,
                )
            )
        else:
            days.append(day.snapshot())
    return days
