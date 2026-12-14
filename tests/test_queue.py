"""Queue + Behind + status-batch tests (Phase 3).

Tracks are (course_id, effective year): sections.year wins; a pure year
parenthetical in the title is the read-time fallback; Discrete 253 maps
'(گسسته)'->Y12 and '(آمار و احتمال)'->Y11; everything else is 'untagged'
= one whole-course track. The frontier is the furthest watched OR scheduled
video in the track order — see behind_by_track()."""

from __future__ import annotations

import json

import pytest

from app import db
from app.sakkoo import queue as q


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr("app.paths.DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr("app.paths.BACKUP_DIR", tmp_path / "bak")
    db.init_db(tmp_path / "t.db")
    _seed()
    yield


def _seed():
    with db.connect() as con:
        con.execute("INSERT INTO courses(id,title) VALUES(1,'C'),(2,'D')")
        con.execute(
            "INSERT INTO sections(id,course_id,title,position,year) VALUES"
            "(11,1,'s1',1,'دهم'),(12,1,'s2',2,'دهم'),(21,2,'t1',1,NULL)"
        )
        for vid, cid, sec, pos, m, st in [
            (10, 1, 11, 1, 30, "watched"),
            (11, 1, 11, 2, 40, "unwatched"),
            (12, 1, 11, 3, 30, "watched"),
            (13, 1, 11, 4, 50, "unwatched"),
            (14, 1, 11, 5, 30, "skipped"),  # never behind, never frontier
            (20, 1, 12, 1, 30, "unwatched"),
            (30, 2, 21, 1, 60, "unwatched"),
            (31, 2, 21, 2, 60, "unwatched"),
        ]:
            con.execute(
                "INSERT INTO videos(id,course_id,section_id,position,title,minutes,status)"
                " VALUES(?,?,?,?,?,?,?)",
                (vid, cid, sec, pos, f"v{vid}", m, st),
            )


def _schedule(vid: int, week: int = 1, day: int = 0, slot: int = 1):
    """Insert a video schedule_row naming `vid` (the 'scheduled' frontier)."""
    with db.connect() as con:
        con.execute(
            "INSERT INTO schedule_weeks(id,label,imported_at) VALUES(?,?,?) ON CONFLICT(id) DO NOTHING",
            (week, "w", "2026-11-01T00:00:00"),
        )
        con.execute(
            "INSERT INTO schedule_rows(week_id,day,slot,subject,row_type,resolution)"
            " VALUES(?,?,?,?,'video',?)",
            (week, day, slot, "C", json.dumps({"videos": [{"id": vid}]})),
        )


class TestQueue:
    def test_only_unwatched_not_skipped_removed(self, lib):
        # video 14 skipped, 10/12 watched -> course1 queue = 11,13,20
        vids = q._unwatched(1)
        assert [v["id"] for v in vids] == [11, 13, 20]

    def test_hours_with_speed_and_extra(self, lib, monkeypatch):
        db.set_setting("speed_default", "2.0")
        db.set_setting("extra_mode", "flat")
        db.set_setting("extra_flat", "10")
        # 30min video -> ceil(30/2)=15 + 10 = 25
        assert q.block_minutes(30, 1) == 25
        # percent mode
        db.set_setting("extra_mode", "percent")
        db.set_setting("extra_percent", "20")
        assert q.block_minutes(30, 1) == 15 + 6


class TestBehind:
    def test_behind_only_up_to_furthest_watched(self, lib):
        behind = q.behind_by_track()
        # course 1 sections s1+s2 are one 'دهم' track: watched at pos 1,3 of
        # s1 -> unwatched before the furthest = video 11 only; s2[20] sits
        # after the frontier, 14 is skipped.
        t = [b for b in behind if b["course_id"] == 1][0]
        assert t["year"] == "دهم"
        assert [v["id"] for v in t["videos"]] == [11]
        assert t["sections"] == ["s1"]

    def test_skipped_never_behind(self, lib):
        behind = q.behind_by_track()
        all_ids = [v["id"] for b in behind for v in b["videos"]]
        assert 14 not in all_ids

    def test_cross_section_same_year(self, lib):
        # s1 and s2 are both 'دهم': scheduling s2[20] pushes the frontier past
        # s1's remaining unwatched 13 (11 watched? no — 11 is unwatched too).
        _schedule(20)
        behind = q.behind_by_track()
        t = [b for b in behind if b["course_id"] == 1][0]
        # frontier = s2[20]; before it: unwatched 11,13 (14 skipped, 10/12 watched)
        assert [v["id"] for v in t["videos"]] == [11, 13]
        assert t["sections"] == ["s1"]

    def test_cross_year_isolation(self, lib):
        # flip s2 to a different year -> scheduling s2[20] must not pull s1.
        with db.connect() as con:
            con.execute("UPDATE sections SET year='دوازدهم' WHERE id=12")
        _schedule(20)
        behind = q.behind_by_track()
        c1 = {b["year"]: [v["id"] for v in b["videos"]] for b in behind if b["course_id"] == 1}
        assert c1.get("دهم") == [11]  # only its own watched frontier counts
        assert "دوازدهم" not in c1  # the دهم side is untouched by s2

    def test_scheduled_unwatched_moves_frontier(self, lib):
        # watched a,b (10,12 already watched) — schedule 13 (unwatched) in the
        # same track: nothing *extra* appears since nothing sits before 13 that
        # isn't already counted... verify with a fresh course instead.
        with db.connect() as con:
            # a separate یازدهم chapter — isolated from the دهم sections above
            con.execute("INSERT INTO sections(id,course_id,title,position,year) VALUES(99,1,'s9',9,'یازدهم')")
            for i in range(1, 8):  # a..g as ids 90..96
                st = "watched" if i <= 2 else "unwatched"
                con.execute(
                    "INSERT INTO videos(id,course_id,section_id,position,title,minutes,status)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (89 + i, 1, 99, i, f"s9v{i}", 30, st),
                )
        _schedule(89 + 6)  # schedule 'f' = video 95
        behind = q.behind_by_track()
        t = [b for b in behind if b["course_id"] == 1 and "s9" in b["sections"]]
        assert t
        assert [v["id"] for v in t[0]["videos"]] == [92, 93, 94]  # c,d,e
        assert t
        assert [v["id"] for v in t[0]["videos"]] == [92, 93, 94]  # c,d,e

    def test_scheduled_behind_does_not_pull_back(self, lib):
        # frontier already at s1[12] (watched pos 3); scheduling s1[11] which
        # sits before it must not shrink anything.
        _schedule(11)
        behind = q.behind_by_track()
        t = [b for b in behind if b["course_id"] == 1][0]
        assert [v["id"] for v in t["videos"]] == [11]

    def test_skipped_never_frontier(self, lib):
        # a scheduled 'skipped' video must not advance the frontier.
        with db.connect() as con:
            con.execute("UPDATE videos SET status='skipped' WHERE id=13")
        _schedule(13)
        behind = q.behind_by_track()
        all_ids = [v["id"] for b in behind for v in b["videos"]]
        assert 20 not in all_ids  # still no frontier past the skipped video
        assert 13 not in all_ids


class TestEffectiveYear:
    def test_column_wins(self, lib):
        s = {"year": "یازدهم", "title": "x (دوازدهم)"}
        assert q._effective_year(s, 1) == "یازدهم"

    def test_pure_paren_infer(self, lib):
        assert q._infer_year_from_title("جریان الکتریکی ( یازدهم )") == "یازدهم"
        assert q._infer_year_from_title("ماتریس (دوازدهم)") == "دوازدهم"
        assert q._infer_year_from_title("فشار (دهم)") == "دهم"
        # 'دهم' alone must not match inside 'یازدهم'/'دوازدهم' titles
        assert q._infer_year_from_title("حرکت شناسی (دوازدهم)") == "دوازدهم"

    def test_mention_paren_stays_untagged(self, lib):
        # workshop titles merely MENTION a year — not a year-tagged chapter
        assert q._infer_year_from_title("کارگاه شماره 4 ( لایو با سرگروه ها - ویژه دوازدهم ریاضی )") is None
        assert q._infer_year_from_title("عبارت های جبری و توان های گویا (جلد دوم)") is None
        assert q._infer_year_from_title("صفر کلوین") is None

    def test_discrete_titles(self, lib):
        assert q._infer_year_from_title("نظریه اعداد (گسسته)", 253) == "دوازدهم"
        assert q._infer_year_from_title("ترکیبیات ( شمارش ) - (گسسته)", 253) == "دوازدهم"
        assert q._infer_year_from_title("آشنایی با مبانی ریاضیات ( آمار و احتمال )", 253) == "یازدهم"
        assert q._infer_year_from_title("آمـــار توصیفـــی ( آمار و احتمال )", 253) == "یازدهم"
        # the convention only applies to course 253
        assert q._infer_year_from_title("نظریه اعداد (گسسته)", 140) is None

    def test_title_inferred_section_joins_year_track(self, lib):
        # Physics id 85 'جریان الکتریکی ( یازدهم )' joins a یازدهم track even
        # when its year column is still NULL (read-time inference).
        with db.connect() as con:
            con.execute("INSERT INTO courses(id,title) VALUES(140,'P')")
            con.execute(
                "INSERT INTO sections(id,course_id,title,position,year) VALUES"
                "(80,140,'مغناطیس (یازدهم)',1,'یازدهم'),(85,140,'جریان الکتریکی ( یازدهم )',2,NULL)"
            )
            for vid, sec, pos, st in [
                (800, 80, 1, "watched"),
                (801, 80, 2, "unwatched"),
                (850, 85, 1, "unwatched"),
                (851, 85, 2, "watched"),
            ]:
                con.execute(
                    "INSERT INTO videos(id,course_id,section_id,position,title,minutes,status)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (vid, 140, sec, pos, f"p{vid}", 30, st),
                )
        behind = q.behind_by_track()
        t = [b for b in behind if b["course_id"] == 140][0]
        assert t["year"] == "یازدهم"
        # one یازدهم track: frontier at 851 (watched in the inferred section)
        # pulls unwatched 801 and 850 across BOTH sections
        assert [v["id"] for v in t["videos"]] == [801, 850]

    def test_untagged_course_is_one_track(self, lib):
        # course 2 has no year data at all -> whole course = one 'untagged' track
        with db.connect() as con:
            con.execute("UPDATE videos SET status='watched' WHERE id=31")
        behind = q.behind_by_track()
        t = [b for b in behind if b["course_id"] == 2][0]
        assert t["year"] == "untagged"
        assert [v["id"] for v in t["videos"]] == [30]
