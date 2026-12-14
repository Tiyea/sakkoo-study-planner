"""Service-level tests: video+practice pairing (video -> solving tests)."""

from __future__ import annotations

import json

import pytest

from app import db
from app.planner import service


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr("app.paths.DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr("app.paths.BACKUP_DIR", tmp_path / "bak")
    db.init_db(tmp_path / "t.db")
    with db.connect() as con:
        con.execute("INSERT INTO courses(id,title) VALUES(140,'Physics')")
        con.execute("INSERT INTO sections(course_id,title,position,year) VALUES(140,'s',1,NULL)")
        for i in range(1, 4):
            con.execute(
                "INSERT INTO videos(id,course_id,section_id,position,title,minutes) VALUES(?,?,?,?,?,?)",
                (300 + i, 140, 1, i, f"v{i}", 30),
            )
    yield


def _row(rid, kind, subject="Physics", vids=(), slot=75):
    return {
        "id": rid,
        "row_type": kind,
        "subject": subject,
        "slot_minutes": slot,
        "resolution": json.dumps(
            {"videos": [{"id": v, "title": f"v{v}", "minutes": 30} for v in vids], "subject": subject}
        ),
    }


class TestPairing:
    def test_video_then_practice_stay_together(self, lib):
        rows = [_row(1, "video", vids=[301]), _row(2, "practice")]
        items = service.items_for_rows(rows)
        assert [it.kind for it in items] == ["video", "practice"]

    def test_practice_before_video_reorders(self, lib):
        # PDF lists practice first (p5), video second (p6) — same subject
        rows = [_row(1, "practice"), _row(2, "video", vids=[301])]
        items = service.items_for_rows(rows)
        assert [it.kind for it in items] == ["video", "practice"]

    def test_catchup_goes_before_video_not_between(self, lib):
        # v301 watched, scheduled v302 -> catch-up is empty; v302+practice
        with db.connect() as con:
            con.execute("UPDATE videos SET status='watched' WHERE id=301")
        rows = [_row(1, "video", vids=[302]), _row(2, "practice")]
        items = service.items_for_rows(rows)
        assert [it.kind for it in items] == ["video", "practice"]
        assert items[0].video_id == 302

    def test_unpaired_practice_stays_in_place(self, lib):
        rows = [_row(1, "practice", subject="Physics"), _row(2, "video", subject="Chemistry", vids=[301])]
        items = service.items_for_rows(rows)
        assert [(it.kind, it.subject) for it in items] == [("practice", "Physics"), ("video", "Chemistry")]

    def test_different_subject_not_paired(self, lib):
        rows = [_row(1, "video", subject="Physics", vids=[301]), _row(2, "practice", subject="Chemistry")]
        items = service.items_for_rows(rows)
        assert [it.kind for it in items] == ["video", "practice"]
        assert items[1].subject == "Chemistry"


class TestPartialWatchCredit:
    """A video partly watched in a plan keeps status='unwatched' but holds a
    vwatched_<id> planned-minutes credit — the re-queued item must plan only
    the minutes still left, not the full length."""

    def test_credit_shrinks_requeue(self, lib):
        from app.sakkoo import queue as q

        full = int(q.block_minutes(30, 140))  # 30 source-min -> planned len
        db.set_setting("vwatched_301", "10")  # watched 10 planned-min earlier
        rows = [_row(1, "video", vids=[301])]
        items = service.items_for_rows(rows)
        vid = next(it for it in items if it.kind == "video" and it.video_id == 301)
        assert vid.minutes == full - 10

    def test_no_credit_full_length(self, lib):
        from app.sakkoo import queue as q

        rows = [_row(1, "video", vids=[301])]
        items = service.items_for_rows(rows)
        vid = next(it for it in items if it.kind == "video" and it.video_id == 301)
        assert vid.minutes == int(q.block_minutes(30, 140))

    def test_credit_floors_at_one_minute(self, lib):
        # a credit >= full length must never yield a 0/negative block
        db.set_setting("vwatched_301", "9999")
        rows = [_row(1, "video", vids=[301])]
        items = service.items_for_rows(rows)
        vid = next(it for it in items if it.kind == "video" and it.video_id == 301)
        assert vid.minutes == 1

    def test_manual_status_set_clears_credit(self, lib):
        db.set_setting("vwatched_301", "15")
        db.clear_watch_credit(301)
        assert db.get_setting("vwatched_301") is None


class TestCatchupTrack:
    """Catch-up pulls earlier unwatched videos of the SAME (course, year)
    track — across sections of that year — matching the Behind tab."""

    def _course140(self):
        """Physics-like course: دهالم sec (pos 2), یازدهم secs (pos 3,4).
        Positions start at 2 — the fixture already has a section at pos 1."""
        with db.connect() as con:
            con.execute(
                "INSERT INTO sections(id,course_id,title,position,year) VALUES"
                "(2,140,'ch-دهم',2,'دهم'),(3,140,'chA-یازدهم',3,'یازدهم'),"
                "(4,140,'chB-یازدهم',4,'یازدهم')"
            )
            # دهوم videos (unwatched — must never leak into a یازدهم catch-up)
            con.execute(
                "INSERT INTO videos(id,course_id,section_id,position,title,minutes,status)"
                " VALUES(10,140,2,1,'d1',30,'unwatched'),(11,140,2,2,'d2',30,'unwatched')"
            )
            # یازدهم chapter A: 1 watched, 2 unwatched
            con.execute(
                "INSERT INTO videos(id,course_id,section_id,position,title,minutes,status)"
                " VALUES(20,140,3,1,'a1',30,'watched'),(21,140,3,2,'a2',30,'unwatched')"
            )
            # یازدهم chapter B: the scheduled one
            con.execute(
                "INSERT INTO videos(id,course_id,section_id,position,title,minutes,status)"
                " VALUES(30,140,4,1,'b1',30,'unwatched')"
            )

    def test_same_year_cross_section_catchup(self, lib):
        self._course140()
        rows = [_row(1, "video", vids=[30])]  # chB[1]
        items = service.items_for_rows(rows)
        got = [it.video_id for it in items if it.kind == "video"]
        # a2 (earlier unwatched یازدهم) precedes the scheduled b1; دهم (10,11) stays out
        assert got == [21, 30]

    def test_other_year_not_pulled(self, lib):
        self._course140()
        rows = [_row(1, "video", vids=[21])]  # chA[2] in یازدهم
        items = service.items_for_rows(rows)
        got = [it.video_id for it in items if it.kind == "video"]
        assert got == [21]  # a1 watched; no دهم videos pulled

    def test_unresolvable_year_falls_back_to_sections(self, lib):
        # the fixture's section 's' has year NULL and no year paren -> untagged
        # track = that whole section (the only untagged one), i.e. same result
        # as the old per-section behaviour.
        rows = [_row(1, "video", vids=[303])]
        items = service.items_for_rows(rows)
        got = [it.video_id for it in items if it.kind == "video"]
        assert got == [301, 302, 303]


class TestUnmappedSubject:
    """Subject that maps to no course (course_id=0): plan the scheduled video
    by its own DB minutes, never a 1-minute ghost block from an empty course."""

    def test_unmapped_uses_own_minutes(self, lib):
        from app.sakkoo import queue as q

        # 'Nowhere' isn't in SUBJECT_MAP and not in subject_course_map -> 0
        rows = [_row(1, "video", subject="Nowhere", vids=[301])]
        items = service.items_for_rows(rows)
        vids = [it for it in items if it.kind == "video"]
        assert vids and vids[0].video_id == 301
        assert vids[0].minutes == int(q.block_minutes(30, 140))
        assert vids[0].minutes > 1  # not the ghost 1-min fallback
