"""Queue ("to watch") and Behind computations (SPEC §6, Phase 3).

- Queue: per subject, the unwatched videos in course order with hours
  remaining (speed and extra time applied).
- Behind: per track = (course_id, year). The frontier is the furthest video
  in the track order that is watched OR scheduled in any imported week;
  every unwatched, non-skipped video before it is behind.
- Year resolution (`effective_year`): sections.year when set; else a pure
  year parenthetical in the title ('( یازدهم )' — tested in substring-safe
  order, and only when the paren contains nothing else, so workshop titles
  like '( … ویژه دوازدهم ریاضی )' stay untagged); else Discrete 253's
  '(گسسته)'=Y12 / '(آمار و احتمال)'=Y11 title convention; else None.
  Courses with no year data at all are one whole 'untagged' track.
- Speed / extra-time settings come from the settings table:
    speed_default (float, default 1.0)
    extra_mode ('flat'|'percent', default flat)
    extra_flat (minutes per video, default 12)
    extra_percent (percent of video minutes, default 0)
"""

from __future__ import annotations

import json
import re

from .. import db
from ..text import normalize

SPEED_COURSES_KEY = "speed_courses"  # JSON {course_id: speed}
EXTRA_MODE_KEY = "extra_mode"
EXTRA_FLAT_KEY = "extra_flat"
EXTRA_PERCENT_KEY = "extra_percent"


def get_speed() -> float:
    try:
        return float(db.get_setting("speed_default", "1.0") or 1.0)
    except ValueError:
        return 1.0


def get_course_speed(course_id: int) -> float:
    import json

    try:
        per = json.loads(db.get_setting(SPEED_COURSES_KEY, "{}") or "{}")
    except Exception:
        per = {}
    try:
        return float(per.get(str(course_id)) or per.get(course_id) or get_speed())
    except (TypeError, ValueError):
        return get_speed()


def get_extra() -> tuple[str, float]:
    mode = db.get_setting(EXTRA_MODE_KEY, "flat") or "flat"
    if mode == "percent":
        try:
            return mode, float(db.get_setting(EXTRA_PERCENT_KEY, "0") or 0)
        except ValueError:
            return mode, 0.0
    try:
        return "flat", float(db.get_setting(EXTRA_FLAT_KEY, "12") or 12)
    except ValueError:
        return "flat", 12.0


def block_minutes(video_minutes: int | None, course_id: int) -> float:
    """Planned length for one video: ceil(minutes / speed) + extra."""
    import math

    if not video_minutes:
        return 0.0
    speed = get_course_speed(course_id)
    mode, val = get_extra()
    base = math.ceil(video_minutes / speed)
    extra = math.ceil(video_minutes * val / 100) if mode == "percent" else val
    return base + extra


def effective_minutes(video_minutes: int | None, course_id: int) -> float:
    return block_minutes(video_minutes, course_id)


# ------------------------------------------------------------------ queue
def queue_by_subject() -> list[dict]:
    """Per subject: unwatched (not skipped/removed) videos in order + hours."""
    subjects = _subject_rows()
    teachers = _teachers()
    out = []
    for subj, course_id in subjects:
        vids = _unwatched(course_id)
        total = sum(effective_minutes(v["minutes"], course_id) for v in vids)
        out.append(
            {
                "subject": subj,
                "course_id": course_id,
                "teacher": teachers.get(course_id, ""),
                "count": len(vids),
                "minutes": total,
                "videos": vids,
            }
        )
    return [q for q in out if q["count"]]


def _teachers() -> dict[int, str]:
    with db.connect() as con:
        return {r["id"]: r["teacher"] for r in con.execute("SELECT id,teacher FROM courses")}


def _subject_rows() -> list[tuple[str, int]]:
    with db.connect() as con:
        rows = con.execute(
            "SELECT s.subject, s.course_id, c.title FROM subject_course_map s"
            " JOIN courses c ON c.id = s.course_id"
        ).fetchall()
    if rows:
        return [(r["subject"], r["course_id"]) for r in rows]
    # default map (SPEC §5) when not customized
    from ..mapping.resolve import SUBJECT_MAP

    out = []
    for subj, cid in SUBJECT_MAP.values():
        if (subj, cid) not in out:
            out.append((subj, cid))
    return out


def _unwatched(course_id: int) -> list[dict]:
    with db.connect() as con:
        rows = con.execute(
            "SELECT id, section_id, position, title, minutes FROM videos"
            " WHERE course_id=? AND removed=0 AND status='unwatched'"
            " ORDER BY section_id, position",
            (course_id,),
        ).fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ tracks
# Year words, tested in substring-safe order ('دهم' is a substring of both
# 'یازدهم' and 'دوازدهم', so 'دهم' must be checked LAST).
_YEAR_WORDS = ("دوازدهم", "یازدهم", "دهم")
DISCRETE_COURSE_ID = 253


def _infer_year_from_title(title: str | None, course_id: int | None = None) -> str | None:
    """Year from the section title when sections.year is NULL.

    - a parenthetical that IS a year word, e.g. '(دوازدهم)' or the spaced
      '( یازدهم )' — long parens that merely MENTION a year ('ویژه دوازدهم
      ریاضی', '(جلد اول)'-style tags) stay untagged;
    - Discrete 253's convention: '(گسسته)' = Y12, '(آمار و احتمال)' = Y11;
    - otherwise None (untagged).
    """
    t = normalize(title)
    if course_id == DISCRETE_COURSE_ID:
        if "(گسسته)" in t:
            return "دوازدهم"
        if "آمار و احتمال" in t:
            return "یازدهم"
    parens = re.findall(r"\(([^)]*)\)", t)
    pure = {p.strip() for p in parens}
    for y in _YEAR_WORDS:
        if y in pure:
            return y
    return None


def _effective_year(section_row: dict, course_id: int | None = None) -> str | None:
    return section_row.get("year") or _infer_year_from_title(
        section_row.get("title"), course_id or section_row.get("course_id")
    )


def _course_sections(course_id: int, con=None) -> list[dict]:
    """Sections of a course, position order, each with `eff_year`."""
    sql = "SELECT id, course_id, title, position, year FROM sections WHERE course_id=? ORDER BY position"
    if con is None:
        with db.connect() as con:
            rows = con.execute(sql, (course_id,)).fetchall()
    else:
        rows = con.execute(sql, (course_id,)).fetchall()
    out = []
    for r in rows:
        s = dict(r)
        s["eff_year"] = _effective_year(s, course_id)
        out.append(s)
    return out


def track_videos(course_id: int, year: str | None, con=None) -> list[dict]:
    """One track's videos in course order: (sections.position, videos.position).
    `year` is the effective year ('دهم'|'یازدهم'|'دوازدهم'), or None for the
    untagged track."""
    secs = [s["id"] for s in _course_sections(course_id, con) if s["eff_year"] == year]
    if not secs:
        return []
    ph = ",".join("?" * len(secs))
    sql = (
        f"SELECT v.id, v.section_id, v.position, v.title, v.minutes, v.status"
        f" FROM videos v JOIN sections s ON s.id = v.section_id"
        f" WHERE v.course_id=? AND v.section_id IN ({ph}) AND v.removed=0"
        " ORDER BY s.position, s.id, v.position"
    )
    if con is None:
        with db.connect() as con:
            rows = con.execute(sql, (course_id, *secs)).fetchall()
    else:
        rows = con.execute(sql, (course_id, *secs)).fetchall()
    return [dict(r) for r in rows]


def _scheduled_video_ids(con) -> set[int]:
    """Every video id named in ANY schedule_rows.resolution JSON (all imported
    weeks, past and future) — the 'scheduled' half of the frontier."""
    ids: set[int] = set()
    for r in con.execute("SELECT resolution FROM schedule_rows WHERE row_type='video'"):
        try:
            for v in (json.loads(r["resolution"] or "{}")).get("videos", []):
                if isinstance(v, dict) and v.get("id"):
                    ids.add(v["id"])
        except (json.JSONDecodeError, TypeError):
            continue
    return ids


# ------------------------------------------------------------------ behind
def behind_by_track() -> list[dict]:
    """One row per (course, effective-year) track holding behind videos.

    Frontier = the furthest track-order position of any video that is watched
    OR scheduled in any imported week; behind = every unwatched, non-skipped
    video before it. Rows: {course_id, subject, year ('untagged' display word),
    sections (titles the behind videos span), videos[], minutes}."""
    out = []
    subjects = dict((cid, subj) for subj, cid in _subject_rows())
    with db.connect() as con:
        sched = _scheduled_video_ids(con)
        course_ids = [
            r["course_id"]
            for r in con.execute("SELECT DISTINCT course_id FROM videos WHERE removed=0 ORDER BY course_id")
        ]
        course_titles = {r["id"]: r["title"] for r in con.execute("SELECT id, title FROM courses")}
        for cid in course_ids:
            secs = _course_sections(cid, con)
            order = {s["id"]: i for i, s in enumerate(secs)}
            vids = con.execute(
                "SELECT id, section_id, position, title, minutes, status FROM videos"
                " WHERE course_id=? AND removed=0",
                (cid,),
            ).fetchall()
            vids = [dict(v) for v in vids]
            vids.sort(key=lambda v: (order.get(v["section_id"], 1 << 30), v["position"]))
            by_year: dict[str | None, list[dict]] = {}
            for v in vids:
                if order.get(v["section_id"], 1 << 30) == 1 << 30:
                    continue
                yr = next(s["eff_year"] for s in secs if s["id"] == v["section_id"])
                by_year.setdefault(yr, []).append(v)
            for yr, tvids in by_year.items():
                frontier = max(
                    (i for i, v in enumerate(tvids) if v["status"] == "watched" or v["id"] in sched),
                    default=-1,
                )
                if frontier <= 0:  # -1 = no frontier, 0 = frontier is the first video
                    continue
                behind = [v for v in tvids[:frontier] if v["status"] == "unwatched"]
                if not behind:
                    continue
                out.append(
                    {
                        "course_id": cid,
                        "course_title": course_titles.get(cid, f"course {cid}"),
                        "subject": subjects.get(cid) or course_titles.get(cid, f"course {cid}"),
                        "year": yr or "untagged",
                        "sections": list(
                            dict.fromkeys(
                                s["title"] for s in secs if s["id"] in {v["section_id"] for v in behind}
                            )
                        ),
                        "videos": behind,
                        "minutes": sum(v["minutes"] or 0 for v in behind),
                    }
                )
    return out
