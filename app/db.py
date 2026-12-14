"""SQLite layer. Single user, WAL mode, schema in SCHEMA below.

Backups: call backup_db() before every sync/migration; keeps last 10.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import paths
from .logging_setup import get

log = get("db")

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS courses (
    id             INTEGER PRIMARY KEY,
    title          TEXT NOT NULL,
    teacher        TEXT,
    listed_minutes INTEGER,
    video_count    INTEGER NOT NULL DEFAULT 0,
    synced_at      TEXT
);

CREATE TABLE IF NOT EXISTS sections (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id  INTEGER NOT NULL REFERENCES courses(id),
    title      TEXT NOT NULL,
    position   INTEGER NOT NULL,          -- site order, 1-based
    year       TEXT,                      -- 'دهم'|'یازدهم'|'دوازدهم' if in title
    UNIQUE(course_id, position)
);

CREATE TABLE IF NOT EXISTS videos (
    id         INTEGER PRIMARY KEY,
    course_id  INTEGER NOT NULL REFERENCES courses(id),
    section_id INTEGER REFERENCES sections(id),
    position   INTEGER NOT NULL,          -- order within section, 1-based
    title      TEXT NOT NULL,
    minutes    INTEGER,                   -- NULL = needs manual duration
    status     TEXT NOT NULL DEFAULT 'unwatched'
               CHECK(status IN ('unwatched','watched','skipped')),
    note       TEXT,
    removed    INTEGER NOT NULL DEFAULT 0  -- seen missing on last sync
);

CREATE TABLE IF NOT EXISTS subject_course_map (
    subject    TEXT PRIMARY KEY,          -- 'Physics', 'Chemistry', ...
    course_id  INTEGER NOT NULL REFERENCES courses(id),
    manual     INTEGER NOT NULL DEFAULT 0  -- subject is in the manual-pick set
);

CREATE TABLE IF NOT EXISTS section_map (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER NOT NULL REFERENCES courses(id),
    map_type    TEXT NOT NULL CHECK(map_type IN ('year_chapter','topic_name','lesson','manual')),
    pattern     TEXT NOT NULL,            -- e.g. 'Y10:ch2' | topic keyword | lesson number
    section_id  INTEGER NOT NULL REFERENCES sections(id),
    UNIQUE(course_id, map_type, pattern)
);

CREATE TABLE IF NOT EXISTS schedule_weeks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT,
    j_start     TEXT,                      -- Jalali 'YYYY/MM/DD'
    j_end       TEXT,
    imported_at TEXT NOT NULL,
    pdf_name    TEXT
);

CREATE TABLE IF NOT EXISTS schedule_rows (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    week_id      INTEGER NOT NULL REFERENCES schedule_weeks(id),
    day          INTEGER NOT NULL,         -- 0=Sat .. 6=Fri
    slot         INTEGER NOT NULL,         -- part index 1..10
    subject      TEXT,
    raw_topic    TEXT,
    activity     TEXT,
    source       TEXT,
    tests        INTEGER,
    slot_minutes INTEGER,
    row_type     TEXT NOT NULL DEFAULT 'unresolved'
                 CHECK(row_type IN ('video','practice','review','makeup','skip','unresolved')),
    resolution   TEXT                      -- JSON: video ids / fix data
);

CREATE TABLE IF NOT EXISTS plan_days (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_date  TEXT NOT NULL,              -- ISO date
    window_start TEXT NOT NULL,
    window_end   TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'draft'
               CHECK(status IN ('draft','confirmed','pushed'))
);

CREATE TABLE IF NOT EXISTS plan_blocks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_day_id INTEGER NOT NULL REFERENCES plan_days(id),
    position    INTEGER NOT NULL,
    block_type  TEXT NOT NULL CHECK(block_type IN ('video','practice','rest')),
    subject     TEXT,
    video_id    INTEGER REFERENCES videos(id),
    chunk       TEXT,                      -- '1/2' for split parts
    start_min   INTEGER NOT NULL,          -- minutes since window start
    length_min  INTEGER NOT NULL,
    overflow    INTEGER NOT NULL DEFAULT 0,
    description TEXT
);

CREATE TABLE IF NOT EXISTS gcal_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id      TEXT NOT NULL UNIQUE,
    plan_block_id INTEGER REFERENCES plan_blocks(id),
    plan_day_id   INTEGER REFERENCES plan_days(id),
    start         TEXT,
    end           TEXT,
    summary       TEXT,
    pushed_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_videos_course ON videos(course_id, section_id, position);
CREATE INDEX IF NOT EXISTS idx_sched_week  ON schedule_rows(week_id, day, slot);
CREATE INDEX IF NOT EXISTS idx_blocks_day  ON plan_blocks(plan_day_id, position);
"""

# New tables only. Legacy rows and calendar IDs keep their original identities.
PLANNER_SCHEMA = """
CREATE TABLE IF NOT EXISTS pdf_plans (
    day_id INTEGER PRIMARY KEY REFERENCES plan_days(id) ON DELETE CASCADE,
    week_id INTEGER NOT NULL REFERENCES schedule_weeks(id),
    day INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    snapshot TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS current_pdf_day ON pdf_plans(week_id, day) WHERE active=1;
CREATE TABLE IF NOT EXISTS practice_done (
    task_key TEXT PRIMARY KEY,
    finished_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calendar_blocks (
    block_id INTEGER PRIMARY KEY REFERENCES plan_blocks(id) ON DELETE CASCADE,
    remote_id TEXT NOT NULL UNIQUE,
    color_id TEXT,
    attempted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS calendar_colors (
    logical_key TEXT PRIMARY KEY,
    color_id TEXT NOT NULL
);
"""

KEEP_BACKUPS = 10


def init_db(path: Path | None = None) -> None:
    paths.ensure_dirs()
    db = path or paths.DB_PATH
    if db.exists():
        with connect(db) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "plan_days" in tables and "pdf_plans" not in tables:
            backup_db(db)
    with connect(db) as con:
        con.executescript(SCHEMA)
        con.executescript("BEGIN IMMEDIATE;\n" + PLANNER_SCHEMA + "\nCOMMIT;")
        # one-off backfill: section id 85 is 'جریان الکتریکی ( یازدهم )' — the
        # site title carries a spaced year paren the parser regex misses, so
        # its year column was left NULL. Guarded to that title so it can never
        # tag the wrong row (idempotent; safe if the section doesn't exist).
        con.execute(
            "UPDATE sections SET year='یازدهم' WHERE id=85 AND year IS NULL"
            " AND title LIKE '%جریان الکتریکی%یازدهم%'",
        )
    log.info("db initialized at %s", db)


@contextmanager
def connect(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    db = path or paths.DB_PATH
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def backup_db(path: Path | None = None) -> Path | None:
    """Copy the DB into data/backups/, keep the newest KEEP_BACKUPS."""
    db = path or paths.DB_PATH
    if not db.exists():
        return None
    paths.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = paths.BACKUP_DIR / f"planner-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns()}.db"
    with connect(db) as source, connect(dest) as target:
        source.backup(target)
    backups = sorted(paths.BACKUP_DIR.glob("planner-*.db"))
    for old in backups[:-KEEP_BACKUPS]:
        old.unlink()
    log.info("db backup -> %s", dest.name)
    return dest


# ------------------------------------------------------------- settings
def get_setting(key: str, default: str | None = None) -> str | None:
    with connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with connect() as con:
        con.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def del_setting(key: str) -> None:
    """Remove a settings row (no-op if absent)."""
    with connect() as con:
        con.execute("DELETE FROM settings WHERE key=?", (key,))


def clear_watch_credit(vid: int, con: sqlite3.Connection | None = None) -> None:
    """Drop the partial-watch minute credit for a video. Called whenever its
    status is set manually so a re-queued video re-plans its full length."""
    if con is None:
        with connect() as owned:
            clear_watch_credit(vid, owned)
        return
    con.execute("DELETE FROM settings WHERE key IN (?,?)", (f"vwatched_{vid}", f"vwatch_content_{vid}"))
