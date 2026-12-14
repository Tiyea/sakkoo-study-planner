"""Mapping sanity checks — the SPEC §5 cases are MANDATORY tests.

These run against a DB fixture seeded to mirror the real probe numbers
(course 260: سال10فصل2 -> 5880/5881; course 140: حرکت شناسی 12 videos;
course 142: مثلثات (جلد اول) 15 videos; کار و انرژی (دهم) 5 videos).
"""

from __future__ import annotations

import pytest

from app import db
from app.mapping.resolve import (
    ResolvedRow,
    _section_by_topic,
    _section_by_year_chapter,
    _section_videos,
    resolve_row,
)


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr("app.paths.DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr("app.paths.BACKUP_DIR", tmp_path / "bak")
    db.init_db(tmp_path / "t.db")
    seed()
    yield


def seed():
    """Insert the minimal sections+videos the sanity checks need."""
    with db.connect() as con:
        # Chemistry 260 — سال10فصل2 = 'ردپای گازها در زندگی (دهم)' section 3,
        # parts 9,10 -> videos 5880,5881
        _course(con, 260, "شیمی")
        _section(con, 260, "صفر کلوین", 1, None)
        _section(con, 260, "مقدمه (دهم)", 2, "دهم")
        _section(con, 260, "ردپای گازها در زندگی (دهم)", 3, "دهم")
        s3 = con.execute("SELECT id FROM sections WHERE course_id=260 AND position=3").fetchone()["id"]
        # 12 videos; ids 5870..5881 so positions 9,10 are exactly 5880,5881
        for i in range(1, 13):
            con.execute(
                "INSERT INTO videos(id,course_id,section_id,position,title,minutes) VALUES(?,?,?,?,?,?)",
                (5871 + i, 260, s3, i, f"v{i}", 40),
            )

        # Physics 140 — سال12فصل1 'حرکت شناسی (دوازدهم)' 12 videos;
        # سال10فصل4 'کار و انرژی (دهم)' = 4th دهم section in site order, 5 videos
        _course(con, 140, "فیزیک")
        _section(con, 140, "حرکت شناسی (دوازدهم)", 1, "دوازدهم")
        for pos in (2, 3, 4):  # other دهم sections so ch4 lands correctly
            _section(con, 140, f"فصل دهم {pos}", pos, "دهم")
        _section(con, 140, "کار و انرژی (دهم)", 5, "دهم")
        s12 = con.execute("SELECT id FROM sections WHERE course_id=140 AND position=1").fetchone()["id"]
        for i in range(1, 13):
            con.execute(
                "INSERT INTO videos(id,course_id,section_id,position,title,minutes) VALUES(?,?,?,?,?,?)",
                (3000 + i, 140, s12, i, f"p{i}", 30),
            )
        # 'کار و انرژی' is the 4th دهم section (positions 2,3,4,5 -> دهms 1..4)
        s10 = con.execute("SELECT id FROM sections WHERE course_id=140 AND position=5").fetchone()["id"]
        for i in range(1, 6):
            con.execute(
                "INSERT INTO videos(id,course_id,section_id,position,title,minutes) VALUES(?,?,?,?,?,?)",
                (2185 + i, 140, s10, i, f"w{i}", 35),
            )

        # Calculus 142 — مثلثات (جلد اول) section 5, 15 videos
        _course(con, 142, "حسابان")
        for pos, t in enumerate(["تابع", "حد", "مشتق", "کاربرد", "مثلثات (جلد اول)"], 1):
            _section(con, 142, t, pos, None)
        s5 = con.execute("SELECT id FROM sections WHERE course_id=142 AND position=5").fetchone()["id"]
        # ids 3350..3364 so the 15th (last) video is 3364, matching the probe
        for i in range(1, 16):
            con.execute(
                "INSERT INTO videos(id,course_id,section_id,position,title,minutes) VALUES(?,?,?,?,?,?)",
                (3349 + i, 142, s5, i, f"m{i}", 50),
            )


def _course(con, cid, title):
    con.execute("INSERT INTO courses(id,title) VALUES(?,?)", (cid, title))


def _section(con, cid, title, pos, year):
    con.execute(
        "INSERT INTO sections(course_id,title,position,year) VALUES(?,?,?,?)", (cid, title, pos, year)
    )


class Cell:
    def __init__(self, subject="", topic="", activity="", source="", tests=None):
        self.subject, self.topic, self.activity, self.source, self.tests = (
            subject,
            topic,
            activity,
            source,
            tests,
        )
        self.start = self.end = ""
        self.times_loose = []

    @property
    def slot_minutes(self):
        return None


class TestSanityChecks:
    def test_chem_y10ch2_parts_9_10(self, lib):
        s = _section_by_year_chapter(260, "Y10", 2)
        vids = _section_videos(260, s["id"])
        assert (vids[8].video_id, vids[9].video_id) == (5880, 5881)

    def test_phys_y12ch1_twelve_videos(self, lib):
        s = _section_by_year_chapter(140, "Y12", 1)
        assert "حرکت شناسی" in s["title"]
        assert len(_section_videos(140, s["id"])) == 12

    def test_calc_meslasat_part13(self, lib):
        s = _section_by_topic(142, "مثلثات")
        assert s["position"] == 5
        assert len(_section_videos(142, s["id"])) == 15

    def test_phys_y10ch4_parts_1_2(self, lib):
        s = _section_by_year_chapter(140, "Y10", 4)
        assert "کار و انرژی" in s["title"]
        vids = _section_videos(140, s["id"])
        assert len(vids) == 5
        assert (vids[0].video_id, vids[1].video_id) == (2186, 2187)

    def test_meslasat_etemam_is_last(self, lib):
        s = _section_by_topic(142, "مثلثات")
        vids = _section_videos(142, s["id"])
        row = ResolvedRow(kind="unresolved")
        from app.mapping.resolve import _resolve_etemam

        r = _resolve_etemam(row, 142, "حسابان", "مثلثات")
        assert r.videos[0].video_id == vids[-1].video_id == 3364


class TestRowResolution:
    def test_year_chapter_part_video(self, lib):
        r = resolve_row(Cell(subject="شیمی", topic="سال 10 فصل 2 پارت 9 و 10"))
        assert r.kind == "video"
        assert [v.video_id for v in r.videos] == [5880, 5881]

    def test_etemam_last_video(self, lib):
        r = resolve_row(Cell(subject="حسابان", topic="مثلثات اتمام"))
        assert r.kind == "video"
        assert r.videos[0].video_id == 3364

    def test_review_and_makeup_skipped(self, lib):
        assert resolve_row(Cell(subject="مرور", topic="مباحث خوانده شده")).kind == "skip"
        assert resolve_row(Cell(subject="جبرانی")).kind == "skip"

    def test_practice_block(self, lib):
        r = resolve_row(Cell(subject="فیزیک", topic="حل تمرین", activity="حل تمرین"))
        assert r.kind == "practice"
        assert r.description == "solving tests"

    def test_unknown_is_unresolved_not_guessed(self, lib):
        r = resolve_row(Cell(subject="فیزیک", topic="فصل ۱ سال ۱۲ و ۱۰"))
        assert r.kind == "unresolved"
