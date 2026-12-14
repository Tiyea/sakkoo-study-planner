"""Build plan QueueItems from the imported schedule + library (SPEC §7.1-2).

- take the day's confirmed schedule_rows (kind video|practice, PDF order);
- expand each video row with unwatched earlier videos of the same track —
  (course, effective year), the same grouping the Behind tab uses —
  in course order;
- compute each video's block length via speed + extra (queue.block_minutes);
- practice rows keep the PDF slot length.
"""

from __future__ import annotations

import json

from .. import db
from ..sakkoo import queue as q
from .engine import QueueItem


def items_for_rows(rows: list[dict]) -> list[QueueItem]:
    """schedule_rows -> QueueItems in order, with catch-up expansion.

    A video row and a practice row of the same subject that sit next to each
    other are kept as a pair: catch-up videos, then the video, then its
    'solving tests' block — never anything between video and practice,
    whichever order the PDF listed them in.
    """
    out: list[QueueItem] = []
    consumed: set[int] = set()  # indexes already emitted as part of a pair
    for i, r in enumerate(rows):
        if i in consumed:
            continue
        kind = r["row_type"]
        if kind == "practice":
            paired_j = _adjacent_video_j(rows, i, consumed)
            if paired_j is not None:
                out.extend(_video_items(rows[paired_j]))
                out.append(_practice_item(r))
                consumed.update((i, paired_j))
                continue
            out.append(_practice_item(r))
            continue
        if kind != "video":
            continue  # review/makeup/skip not planned
        out.extend(_video_items(r))
        nxt_j = _paired_practice_j(rows, i, consumed)
        if nxt_j is not None:
            out.append(_practice_item(rows[nxt_j]))
            consumed.add(nxt_j)
    return out


def _same_subject(a: dict, b: dict) -> bool:
    sa = (a["subject"] or "").strip()
    sb = (b["subject"] or "").strip()
    return bool(sa) and sa == sb


def _adjacent_video_j(rows: list[dict], i: int, consumed: set[int]) -> int | None:
    """Index of the video row paired with the practice at i (same subject,
    adjacent, not already consumed)."""
    for j in (i - 1, i + 1):
        if 0 <= j < len(rows) and j not in consumed:
            r = rows[j]
            if r["row_type"] == "video" and _same_subject(r, rows[i]):
                return j
    return None


def _paired_practice_j(rows: list[dict], i: int, consumed: set[int]) -> int | None:
    """Index of the practice row paired with the video at i."""
    for j in (i + 1, i - 1):
        if 0 <= j < len(rows) and j not in consumed:
            r = rows[j]
            if r["row_type"] == "practice" and _same_subject(r, rows[i]):
                return j
    return None


def _practice_item(r: dict) -> QueueItem:
    return QueueItem(
        kind="practice",
        subject=r["subject"] or "",
        title="solving tests",
        minutes=r["slot_minutes"] or 60,
        source_row=r["id"],
    )


def _video_items(r: dict) -> list[QueueItem]:
    res = json.loads(r["resolution"] or "{}")
    vids = res.get("videos", [])
    if not vids:
        return []
    subject = res.get("subject") or r["subject"] or ""
    course_id = _course_for_subject(subject)
    scheduled = [v["id"] for v in vids]
    # course_id 0 = subject isn't mapped to a course — plan the scheduled
    # videos as-is (their own DB minutes) but skip the catch-up expansion,
    # which would query a nonexistent course and yield ghost 1-min blocks.
    planned_ids = _catchup_ids(course_id, scheduled) if course_id else scheduled
    minutes_by_id = _minutes_for(scheduled) if not course_id else _minutes(course_id)
    out = []
    default_test = int(db.get_setting("test_min_default", "75") or 75)
    for vid in planned_ids:
        m = minutes_by_id.get(vid) or 0
        full = int(q.block_minutes(m, course_id))
        # partial-watch credit: minutes already watched in an earlier plan are
        # subtracted so a re-queued 'part 2/3' video only re-plans what's left.
        watched = int(db.get_setting(f"vwatched_{vid}", "0") or 0)
        minutes = max(full - watched, 1) if watched else full
        # each video may carry a solving-tests block (test_min>0 -> 'test'
        # item right after it, with its own duration and Rest)
        want_test = _video_wants_test(vid)
        out.append(
            QueueItem(
                kind="video",
                subject=subject,
                video_id=vid,
                title=_title(course_id, vid),
                minutes=minutes,
                # watchable minutes = raw video length (no padding); the 90m cap
                # splits on this so '90+45', never a 74+73+7m sliver. Scale by
                # the same credit fraction so a partially-watched video splits
                # only its remaining watchable time.
                base_minutes=max(round(m * minutes / full) if full else 0, 1),
                test_min=_video_test_min(vid, default_test) if want_test else 0,
                source_row=r["id"],
            )
        )
    return out


def _video_wants_test(vid: int) -> bool:
    """Per-video toggle: video_test_<id>='1'|'0'|'default'.
    'default' = NO test unless the student explicitly opts this video in —
    the global 'solving tests after each video' box handles the all-videos
    case separately, so a per-video default must NOT silently enable it."""
    v = db.get_setting(f"video_test_{vid}", "default")
    return v in ("1", "yes", "true")


def _video_test_min(vid: int, default_min: int) -> int:
    """Per-video test duration override: video_testmin_<id>."""
    v = db.get_setting(f"video_testmin_{vid}")
    return int(v) if v and v.isdigit() else default_min


def video_label(course_id: int, vid: int) -> str:
    """'Y12 ch1 p11' style label for a video (the part number within its
    section + the chapter index within the year, when the section has a year)."""
    with db.connect() as con:
        r = con.execute(
            "SELECT v.position, s.position AS spos, s.year FROM videos v"
            " JOIN sections s ON s.id=v.section_id WHERE v.id=?",
            (vid,),
        ).fetchone()
    if not r:
        return ""
    label = f"p{r['position']}"
    if r["year"]:
        ymap = {"دهم": "Y10", "یازدهم": "Y11", "دوازدهم": "Y12"}
        y = ymap.get(r["year"])
        if y:
            # chapter = count of same-year sections with position <= this one
            with db.connect() as con:
                ch = con.execute(
                    "SELECT COUNT(*) c FROM sections WHERE course_id=? AND year=? AND position<=?",
                    (course_id, r["year"], r["spos"]),
                ).fetchone()["c"]
            return f"{y} ch{ch} {label}"
    return label


def video_label_for(vid: int) -> str:
    """`video_label` for a bare video id — the course is looked up from the
    videos table. Used at push time, where plan_blocks stores only video_id."""
    with db.connect() as con:
        r = con.execute("SELECT course_id FROM videos WHERE id=?", (vid,)).fetchone()
    return video_label(r["course_id"], vid) if r else ""


def priority_items(section_ids: list[int]) -> list[QueueItem]:
    """Unwatched videos of the chosen priority sections, in order — these are
    prepended to the day's scheduled items (SPEC §7 priority-topics)."""
    out: list[QueueItem] = []
    if not section_ids:
        return out
    ph = ",".join("?" * len(section_ids))
    with db.connect() as con:
        vids = con.execute(
            "SELECT v.id, v.course_id, v.title, v.minutes, s.title AS section_title"
            " FROM videos v JOIN sections s ON s.id=v.section_id"
            f" WHERE v.section_id IN ({ph}) AND v.removed=0"
            " AND v.status='unwatched'"
            " ORDER BY v.course_id, s.position, v.position",
            section_ids,
        ).fetchall()
    for v in vids:
        m = v["minutes"] or 0
        full = int(q.block_minutes(m, v["course_id"]))
        # partial-watch credit, same as _video_items: a video with an 8m slice
        # done yesterday must plan only the remainder today.
        watched = int(db.get_setting(f"vwatched_{v['id']}", "0") or 0)
        minutes = max(full - watched, 1) if watched else full
        out.append(
            QueueItem(
                kind="video",
                subject=_subject_for_course(v["course_id"]),
                video_id=v["id"],
                title=v["title"],
                minutes=minutes,
                base_minutes=max(round(m * minutes / full) if full else 0, 1),
            )
        )
    return out


def manual_items(video_ids: list[int]) -> list[QueueItem]:
    """Explicitly-picked videos the student wants in this plan — appended
    after the day's own items (before priority). A picked video may carry a
    trailing '+test' flag (`vid:t`) to attach a solving-tests block."""
    if not video_ids:
        return []
    with_test = {int(x[:-2]) for x in (str(v) for v in video_ids) if str(x).endswith("+t")}
    ids = [int(str(x).removesuffix("+t")) for x in video_ids]
    ph = ",".join("?" * len(ids))
    with db.connect() as con:
        vids = con.execute(
            f"SELECT id,course_id,title,minutes FROM videos WHERE id IN ({ph}) AND removed=0", ids
        ).fetchall()
    by_id = {v["id"]: v for v in vids}
    test_min = int(db.get_setting("solving_default_min", "60") or 60)
    out = []
    for vid in ids:
        v = by_id.get(vid)
        if not v:
            continue
        full = int(q.block_minutes(v["minutes"] or 0, v["course_id"]))
        watched = int(db.get_setting(f"vwatched_{vid}", "0") or 0)
        minutes = max(full - watched, 1) if watched else full
        out.append(
            QueueItem(
                kind="video",
                subject=_subject_for_course(v["course_id"]),
                video_id=vid,
                title=v["title"],
                minutes=minutes,
                base_minutes=max(round((v["minutes"] or 0) * minutes / full) if full else 0, 1),
                test_min=test_min if vid in with_test else 0,
            )
        )
    return out


def with_solving_tests(items: list[QueueItem], minutes: int) -> list[QueueItem]:
    """Give every video a solving-tests block of `minutes` — sets test_min
    (the ONE mechanism) rather than appending items, so a video that already
    has a test (carried over, or per-video ＋test) is never doubled."""
    for it in items:
        if it.kind == "video" and it.test_min <= 0:
            it.test_min = minutes
    return items


def custom_practice(spec: str) -> list[QueueItem]:
    """Free 'solving tests' blocks the student drops into the plan, e.g.
    'Chemistry:60,Physics:45'. Appended after the day's own items."""
    from ..mapping.resolve import SUBJECT_MAP

    out = []
    for part in spec.split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        subj, mins = part.rsplit(":", 1)
        subj = subj.strip()
        if not subj:
            continue
        try:
            minutes = int(mins)
        except ValueError:
            minutes = 60
        if not minutes:
            continue
        # match subject word to the app name if given, else keep as-is
        app_name = SUBJECT_MAP.get(subj, (subj, None))[0] or subj
        out.append(QueueItem(kind="practice", subject=app_name, title="solving tests", minutes=minutes))
    return out


def insert_practices(items: list[QueueItem], inserts: list[tuple[int, str, int]]) -> list[QueueItem]:
    """Insert 'solving tests' blocks at chosen positions — `inserts` is a list
    of (index, subject, minutes) meaning 'after the item at index'."""
    out = list(items)
    # apply inserts from largest index down so earlier positions don't shift
    for idx, subj, mins in sorted(inserts, key=lambda x: -x[0]):
        pos = min(idx + 1, len(out))
        out.insert(pos, QueueItem(kind="practice", subject=subj, title="solving tests", minutes=mins))
    return out


def _subject_for_course(course_id: int) -> str:
    with db.connect() as con:
        r = con.execute(
            "SELECT subject FROM subject_course_map WHERE course_id=? LIMIT 1",
            (course_id,),
        ).fetchone()
        if r:
            return r["subject"]
    from ..mapping.resolve import SUBJECT_MAP

    for _, (s, cid) in SUBJECT_MAP.items():
        if cid == course_id:
            return s
    return "Video"


def _course_for_subject(subject: str) -> int:
    with db.connect() as con:
        row = con.execute("SELECT course_id FROM subject_course_map WHERE subject=?", (subject,)).fetchone()
        if row:
            return row["course_id"]
    from ..mapping.resolve import SUBJECT_MAP

    for _, (s, cid) in SUBJECT_MAP.items():
        if s == subject:
            return cid
    return 0


def _track_video_ids(course_id: int, year: str | None, section_ids: set[int] | None) -> list[int]:
    """Video ids of one track in course order.

    Track = (course_id, year): every section of that course sharing the same
    effective year — `year=None` means the UNTAGGED track (a legit scope,
    e.g. حسابان). `section_ids` is the per-section fallback used only when a
    scheduled video's year can't be resolved (mixed/NULL sections), where the
    track is exactly those sections."""
    if section_ids is not None:  # fallback: named sections only
        ph = ",".join("?" * len(section_ids))
        with db.connect() as con:
            return [
                r["id"]
                for r in con.execute(
                    f"SELECT id FROM videos WHERE course_id=? AND section_id IN ({ph})"
                    " AND removed=0 ORDER BY section_id, position",
                    (course_id, *section_ids),
                ).fetchall()
            ]
    return [v["id"] for v in q.track_videos(course_id, year)]  # year may be None = untagged


def _minutes(course_id: int) -> dict[int, int]:
    with db.connect() as con:
        return {
            r["id"]: r["minutes"]
            for r in con.execute("SELECT id,minutes FROM videos WHERE course_id=?", (course_id,)).fetchall()
        }


def _minutes_for(video_ids: list[int]) -> dict[int, int]:
    """minutes for an explicit id list — used when the subject maps to no
    course (course_id=0) so we can't pull the whole course table."""
    if not video_ids:
        return {}
    ph = ",".join("?" * len(video_ids))
    with db.connect() as con:
        return {
            r["id"]: r["minutes"]
            for r in con.execute(f"SELECT id,minutes FROM videos WHERE id IN ({ph})", video_ids).fetchall()
        }


def _statuses(course_id: int) -> dict[int, str]:
    with db.connect() as con:
        return {
            r["id"]: r["status"]
            for r in con.execute("SELECT id,status FROM videos WHERE course_id=?", (course_id,)).fetchall()
        }


def _title(course_id: int, vid: int) -> str:
    with db.connect() as con:
        r = con.execute("SELECT title FROM videos WHERE id=?", (vid,)).fetchone()
    return r["title"] if r else str(vid)


def _catchup_ids(course_id: int, scheduled: list[int]) -> list[int]:
    """Earlier unwatched same-track videos before the scheduled ones (§7.2),
    then the still-unwatched scheduled ones. Track = (course, effective year)
    — the same grouping the Behind tab uses. When a scheduled video's year
    can't be resolved the untagged sections take its place; when nothing at
    all resolves we fall back to the old per-section track."""
    if not scheduled:
        return []
    year, secs = _sections_of(scheduled)
    track = [{"id": i} for i in _track_video_ids(course_id, year, secs)]
    statuses = _statuses(course_id)
    from .engine import expand_with_catchup

    ids = expand_with_catchup(scheduled, track, statuses)
    # catch-up cap: limit the backlog each plan queues per scheduled video so
    # a long-unwatched track doesn't flood the day. '0' = unlimited (off).
    cap = int(db.get_setting("catchup_cap", "0") or 0)
    if cap and len(ids) > len(scheduled) + cap:
        ids = ids[: len(scheduled) + cap]
    return ids


def _sections_of(video_ids: list[int]) -> tuple[str | None, set[int] | None]:
    """Track spec for the scheduled videos: (year, section_ids).

    Returns (year, None) when the scheduled videos live in sections that all
    resolve to the same effective year — the catch-up track is that year.
    Returns (None, section_ids) as the fallback when their sections resolve
    to no year or to mixed years (a mixed row keeps the old per-section
    behaviour so nothing is silently dropped or over-pulled)."""
    if not video_ids:
        return None, None
    ph = ",".join("?" * len(video_ids))
    with db.connect() as con:
        secs = [
            dict(r)
            for r in con.execute(
                "SELECT DISTINCT s.id, s.course_id, s.title, s.position, s.year"
                " FROM videos v JOIN sections s ON s.id = v.section_id"
                f" WHERE v.id IN ({ph})",
                video_ids,
            ).fetchall()
        ]
    years = {q._effective_year(s) for s in secs}
    if len(years) == 1:
        return years.pop(), None
    return None, {s["id"] for s in secs}


def day_rows(week_id: int, day: int) -> list[dict]:
    with db.connect() as con:
        return [
            dict(r)
            for r in con.execute(
                "SELECT * FROM schedule_rows WHERE week_id=? AND day=? ORDER BY slot", (week_id, day)
            ).fetchall()
        ]
