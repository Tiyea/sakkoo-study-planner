"""Keep actual video content time separate from wall-clock schedule estimates."""

import json
import math
import re

from .. import db
from ..sakkoo import queue


def read(value):
    try:
        duration, seconds = json.loads(value)
        if type(duration) is int and type(seconds) is int and duration > 0 and 0 <= seconds <= 60 * duration:
            return duration, seconds
    except (ValueError, TypeError):
        pass
    return None


def raw_credit(settings, vid, duration):
    """None signals a legacy or stale timestamp needing explicit student review."""
    stored = settings.get(f"vwatch_content_{vid}")
    if stored is not None:
        decoded = read(stored)
        return decoded[1] if decoded and decoded[0] == duration else None
    return None if settings.get(f"vwatched_{vid}", "0") != "0" else 0


def remaining(duration, seconds, course):
    speed = queue.get_course_speed(course)
    if not math.isfinite(speed) or speed <= 0:
        raise ValueError("Check the video speed setting.")
    watch = math.ceil((duration * 60 - seconds) / (60 * speed))
    full = int(queue.block_minutes(duration, course))
    padding = max(0, full - math.ceil(duration / speed))
    return watch, watch + padding


def write(con, vid, duration, seconds, planned_credit):
    con.executemany(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [
            (f"vwatch_content_{vid}", json.dumps([duration, seconds])),
            (f"vwatched_{vid}", str(planned_credit)),
        ],
    )


def reconcile(vid, seconds):
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        v = con.execute("SELECT minutes,status FROM videos WHERE id=? AND removed=0", (vid,)).fetchone()
        if not v or not v["minutes"] or v["status"] != "unwatched" or not 0 <= seconds < v["minutes"] * 60:
            raise ValueError("Choose a playback position shorter than the duration of an unfinished lesson.")
        # A legacy-confirmation form may still be open in another tab.
        saved = con.execute("SELECT value FROM settings WHERE key=?", (f"vwatch_content_{vid}",)).fetchone()
        old = saved and read(saved[0])
        if old and old[0] == v["minutes"] and old[1] < v["minutes"] * 60:
            raise ValueError("A playback position is already saved. Reload the current lesson.")
        write(con, vid, v["minutes"], seconds, 0)


def parse_position(text):
    """Absolute time in the player, never study minutes or an increment."""
    value = text.strip()
    if not re.fullmatch(
        r"\d{1,5}(?::[0-5]\d){0,2}", "".join(str(int(char)) if char.isdecimal() else char for char in value)
    ):
        raise ValueError("Enter minutes, M:SS or H:MM:SS, for example 23:15.")
    parts = [int(item) for item in value.split(":")]
    if len(parts) == 1:
        return parts[0] * 60
    return sum(value * 60**i for i, value in enumerate(reversed(parts)))


def bookmark(day_id, video, seconds):
    """Show the source timestamp and wall-clock watch time separately."""
    course = video["course_id"]
    duration = video["minutes"]
    try:
        watch, total = remaining(duration, seconds, course)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Check playback speed and extra time before saving.") from exc
    return dict(
        day=day_id,
        video=video["id"],
        seconds=seconds,
        cursor=f"{seconds // 60}:{seconds % 60:02d}",
        duration=duration,
        speed=f"{queue.get_course_speed(course):g}",
        watch=watch,
        padding=total - watch if watch else 0,
    )
