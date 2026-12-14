"""Sync the Sakkoo video library into SQLite (SPEC §3, Phase 1).

Order per SPEC: package page -> each course page (sections + videos) ->
ONE player page per course (sidebar minutes for every video of that course).
Diff by video id: insert new, mark removed, keep statuses/notes. A DB
backup runs first (CLAUDE.md §4). Courses with listed_minutes=0 are still
synced (boosters carry videos).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import db
from ..logging_setup import get
from ..paths import TIMEZONE
from ..text import normalize
from .client import SakkooClient, SakkooError, SessionExpired
from .parsers import SidebarEntry

log = get("sakkoo.sync")


@dataclass
class CourseSyncResult:
    course_id: int
    title: str
    sections: int = 0
    videos_found: int = 0
    new_videos: int = 0
    removed: int = 0
    missing_minutes: int = 0
    sidebar_minutes: int = 0
    listed_minutes: int | None = None
    error: str | None = None


@dataclass
class SyncResult:
    started_at: str
    finished_at: str = ""
    courses: list[CourseSyncResult] = field(default_factory=list)
    session_expired: bool = False
    error: str | None = None
    course_ids: list[int] | None = None

    @property
    def new_total(self) -> int:
        return sum(c.new_videos for c in self.courses if not c.error)

    @property
    def failed_courses(self) -> list[CourseSyncResult]:
        return [c for c in self.courses if c.error]

    @property
    def successful(self) -> bool:
        return bool(self.courses) and not (self.error or self.session_expired or self.failed_courses)


def _now() -> str:
    return datetime.now(ZoneInfo(TIMEZONE)).isoformat(timespec="seconds")


def _existing_video_ids() -> set[int]:
    with db.connect() as con:
        return {r["id"] for r in con.execute("SELECT id FROM videos")}


def sync_all(
    client: SakkooClient | None = None, course_ids: list[int] | None = None, progress=None
) -> SyncResult:
    """Full library sync. `progress(idx, total, course_title)` runs before
    each course so the UI can show movement."""
    client = client or SakkooClient()
    db.backup_db()
    res = SyncResult(started_at=_now(), course_ids=course_ids)
    before_ids = _existing_video_ids()

    cards = client.fetch_package()  # SessionExpired propagates -> UI re-paste
    if not cards:
        raise SakkooError("No courses could be read from the package page. Library unchanged. Check Setup.")
    if course_ids is not None:
        if not course_ids:
            raise SakkooError("No courses selected. Choose a course or sync the whole library.")
        wanted = {c.id: c for c in cards}
        missing = set(course_ids) - wanted.keys()
        if missing:
            raise SakkooError(
                "Selected course is absent from the package. Library unchanged. "
                "Check package access in Sakkoo and retry."
            )
        cards = [wanted[i] for i in dict.fromkeys(course_ids)]
    total = len(cards)
    log.info("sync start: %d courses", total)

    for idx, card in enumerate(cards):
        cr = CourseSyncResult(course_id=card.id, title=card.title, listed_minutes=card.listed_minutes)
        res.courses.append(cr)
        if progress:
            progress(idx, total, card.title)
        try:
            _sync_course(client, card.id, cr, before_ids, teacher=card.teacher)
        except SessionExpired:
            res.session_expired = True
            cr.error = "Session expired mid-sync."
            log.warning("session expired at course %s — stopped", card.id)
            break
        except SakkooError as e:
            cr.error = str(e)
            log.warning("course %s sync failed: %s", card.id, e)
        time.sleep(0.3)  # extra courtesy between courses, on top of GET throttle

    res.finished_at = _now()
    if res.successful and course_ids is None:
        _save_last_sync(res)
    log.info(
        "sync done: %d new videos across %d courses (%d failed, successful=%s)",
        res.new_total,
        len(res.courses),
        len(res.failed_courses),
        res.successful,
    )
    return res


def _sync_course(
    client: SakkooClient,
    course_id: int,
    cr: CourseSyncResult,
    before_ids: set[int],
    teacher: str | None = None,
) -> None:
    title, sections = client.fetch_course(course_id)
    cr.title = title or cr.title
    cr.sections = len(sections)
    flat = [v for s in sections for v in s.videos]
    cr.videos_found = len(flat)
    if not flat or any(not s.videos or not s.title or s.title == "?" for s in sections):
        raise SakkooError(
            "Course contents were empty or incomplete. This course was not changed; check Sakkoo access."
        )
    ids = [v.id for v in flat]
    if len(ids) != len(set(ids)) or any(v.id <= 0 or not v.title or v.title == "?" for v in flat):
        raise SakkooError(
            "Course contents contain invalid video records. This course was not changed; retry the sync."
        )

    # minutes: ONE player-page GET gives sidebar minutes for the whole course
    sidebar: dict[int, SidebarEntry] = {}
    if flat:
        _, sidebar = client.fetch_player_sidebar(flat[0].id)
    cr.sidebar_minutes = sum(v.minutes or 0 for v in sidebar.values())

    with db.connect() as con:
        old_sections = con.execute(
            "SELECT title FROM sections WHERE course_id=? ORDER BY position", (course_id,)
        ).fetchall()
        if len(sections) < len(old_sections) or any(
            normalize(old["title"]) != normalize(new.title)
            for old, new in zip(old_sections, sections, strict=False)
        ):
            raise SakkooError(
                "Course section layout changed. This course was not changed to protect saved mappings. "
                "Review the section changes before syncing again."
            )
        ph = ",".join("?" * len(ids))
        if con.execute(
            f"SELECT 1 FROM videos WHERE id IN ({ph}) AND course_id != ? LIMIT 1", (*ids, course_id)
        ).fetchone():
            raise SakkooError(
                "Video IDs conflict with another course. This course was not changed; review the source."
            )
        now = _now()
        con.execute(
            "INSERT INTO courses(id,title,teacher,listed_minutes,video_count,synced_at)"
            " VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET"
            " title=excluded.title, teacher=excluded.teacher,"
            " listed_minutes=excluded.listed_minutes,"
            " video_count=excluded.video_count, synced_at=excluded.synced_at",
            (course_id, cr.title, teacher, cr.listed_minutes, len(flat), now),
        )

        seen_ids: set[int] = set()
        for pos_sec, sec in enumerate(sections, 1):
            con.execute(
                "INSERT INTO sections(course_id,title,position,year) VALUES(?,?,?,?)"
                " ON CONFLICT(course_id,position) DO UPDATE SET"
                " title=excluded.title, year=excluded.year",
                (course_id, sec.title, pos_sec, sec.year),
            )
            section_id = con.execute(
                "SELECT id FROM sections WHERE course_id=? AND position=?", (course_id, pos_sec)
            ).fetchone()["id"]

            for pos_vid, v in enumerate(sec.videos, 1):
                seen_ids.add(v.id)
                minutes = sidebar[v.id].minutes if v.id in sidebar else None
                if v.id not in before_ids:
                    cr.new_videos += 1
                if minutes is None:
                    cr.missing_minutes += 1
                con.execute(
                    "INSERT INTO videos(id,course_id,section_id,position,title,minutes,removed)"
                    " VALUES(?,?,?,?,?,?,0) ON CONFLICT(id) DO UPDATE SET"
                    " course_id=excluded.course_id, section_id=excluded.section_id,"
                    " position=excluded.position, title=excluded.title,"
                    " minutes=COALESCE(excluded.minutes, videos.minutes), removed=0",
                    (v.id, course_id, section_id, pos_vid, v.title, minutes),
                )

        # videos gone from the site -> flagged removed, status/notes kept
        if seen_ids:
            ph = ",".join("?" * len(seen_ids))
            cur = con.execute(
                f"UPDATE videos SET removed=1 WHERE course_id=? AND removed=0 AND id NOT IN ({ph})",
                (course_id, *seen_ids),
            )
        cr.removed = cur.rowcount
        log.info(
            "course %s synced: %d videos, %d added, %d removed",
            course_id,
            len(flat),
            cr.new_videos,
            cr.removed,
        )


def _save_last_sync(res: SyncResult) -> None:
    import json

    db.set_setting(
        "last_sync",
        json.dumps(
            {
                "finished_at": res.finished_at,
                "courses": len(res.courses),
                "new_videos": res.new_total,
                "course_ids": res.course_ids,
                "successful": res.successful,
            }
        ),
    )


def library_stats() -> dict:
    """Counts for the Library header."""
    with db.connect() as con:
        v = con.execute(
            "SELECT COUNT(*) n, SUM(minutes) mins, SUM(minutes IS NULL) miss,"
            " SUM(status='watched') w FROM videos WHERE removed=0"
        ).fetchone()
        c = con.execute("SELECT COUNT(*) n FROM courses").fetchone()["n"]
    return {
        "courses": c,
        "videos": v["n"] or 0,
        "minutes": v["mins"] or 0,
        "missing_minutes": v["miss"] or 0,
        "watched": v["w"] or 0,
    }
