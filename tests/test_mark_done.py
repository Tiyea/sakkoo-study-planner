"""mark-done route tests: part-aware watched status + planned-minutes credit.

A video split into parts ('part 1/2', boundary 'part ~Nm') only flips to
'watched' once EVERY block across every plan day is ticked done. While some
parts remain, it stays 'unwatched' and carries a vwatched_<id> credit of the
planned minutes already seen — so the next plan re-queues just the remainder.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import db


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr("app.paths.DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr("app.paths.BACKUP_DIR", tmp_path / "bak")
    db.init_db(tmp_path / "t.db")
    # The seeded blocks must add up to each video's FULL planned length
    # (queue.block_minutes with these settings), or mark-done correctly
    # treats them as a partial watch. extra_flat=0 -> full == raw minutes.
    # (Set before the seed transaction below: set_setting opens its own
    # connection and would block on this one's write lock.)
    db.set_setting("extra_flat", "0")
    with db.connect() as con:
        con.execute("INSERT INTO courses(id,title) VALUES(140,'Physics')")
        con.execute("INSERT INTO sections(course_id,title,position,year) VALUES(140,'s',1,NULL)")
        # one long video that the planner would split into 2 parts
        con.execute(
            "INSERT INTO videos(id,course_id,section_id,position,title,minutes)"
            " VALUES(301,140,1,1,'longvid',150)"
        )
        # a second video used only by the confirm-with-test tests
        con.execute(
            "INSERT INTO videos(id,course_id,section_id,position,title,minutes)"
            " VALUES(302,140,1,2,'vid302',60)"
        )
        # a video that will only get an edge slice (the '8m of 32m' case)
        con.execute(
            "INSERT INTO videos(id,course_id,section_id,position,title,minutes)"
            " VALUES(303,140,1,3,'garma',32)"
        )
        # The seeded blocks must add up to each video's FULL planned length
        # (queue.block_minutes with these settings), or mark-done correctly
        # treats them as a partial watch. extra_flat=0 -> full == raw minutes.
        con.execute(
            "INSERT INTO plan_days(id,plan_date,window_start,window_end,created_at,status)"
            " VALUES(1,'2026-11-11','13:00','18:45','2026-11-11T08:00:00','confirmed')"
        )
        # two blocks = the video's two parts (80 + 70 = the 150m video)
        con.execute(
            "INSERT INTO plan_blocks(id,plan_day_id,position,block_type,subject,video_id,"
            "chunk,start_min,length_min,overflow) VALUES(11,1,0,'video','Physics',301,"
            "'part 1/2',0,80,0)"
        )
        con.execute(
            "INSERT INTO plan_blocks(id,plan_day_id,position,block_type,subject,video_id,"
            "chunk,start_min,length_min,overflow) VALUES(12,1,1,'video','Physics',301,"
            "'part 2/2',95,70,0)"
        )
    from app.main import create_app

    return TestClient(create_app())


class TestMarkDone:
    def test_partial_stays_unwatched_with_credit(self, client):
        r = client.post("/api/plan/1/mark-done", data={"block_ids": "11"})
        assert r.status_code == 200
        with db.connect() as con:
            st = con.execute("SELECT status FROM videos WHERE id=301").fetchone()["status"]
        assert st == "unwatched"
        assert db.get_setting("vwatched_301") == "80"  # the done part's length

    def test_all_parts_marks_watched(self, client):
        r = client.post("/api/plan/1/mark-done", data={"block_ids": "11,12"})
        assert r.status_code == 200
        with db.connect() as con:
            st = con.execute("SELECT status FROM videos WHERE id=301").fetchone()["status"]
        assert st == "watched"
        assert db.get_setting("vwatched_301") == "150"  # 80 + 70

    def test_mark_all_when_no_ids(self, client):
        r = client.post("/api/plan/1/mark-done", data={"block_ids": ""})
        assert r.status_code == 200
        with db.connect() as con:
            st = con.execute("SELECT status FROM videos WHERE id=301").fetchone()["status"]
        assert st == "watched"

    def test_done_block_keys_recorded(self, client):
        client.post("/api/plan/1/mark-done", data={"block_ids": "11"})
        assert db.get_setting("done_block_11") == "1"
        assert db.get_setting("done_block_12") is None


class TestEdgeSliceIsPartial:
    """An edge slice is NOT the whole video. The leftover of a single-day plan
    never becomes a block, so counting stored 'parts' flipped a video to
    'watched' after an 8-minute slice of a 32-minute video and skipped the
    rest. Watched is now decided by credited minutes vs the full planned
    length, so the remainder re-plans."""

    def _seed_slice(self):
        with db.connect() as con:
            con.execute(
                "INSERT INTO plan_days(id,plan_date,window_start,window_end,created_at,status)"
                " VALUES(2,'2026-11-13','18:45','24:00','2026-11-13T18:36:00','confirmed')"
            )
            con.execute(
                "INSERT INTO plan_blocks(id,plan_day_id,position,block_type,subject,video_id,"
                "chunk,start_min,length_min,overflow) VALUES(41,2,0,'video','Physics',303,"
                "'part ~8m',0,8,0)"
            )

    def test_slice_alone_stays_unwatched(self, client):
        self._seed_slice()
        r = client.post("/api/plan/2/mark-done", data={"block_ids": "41"})
        assert r.status_code == 200
        with db.connect() as con:
            st = con.execute("SELECT status FROM videos WHERE id=303").fetchone()["status"]
        assert st == "unwatched"  # 8m of a 32m video is not done
        assert db.get_setting("vwatched_303") == "8"
        assert "minutes left" in r.text

    def test_remainder_replans_next_time(self, client):
        self._seed_slice()
        client.post("/api/plan/2/mark-done", data={"block_ids": "41"})
        import json

        from app.planner import service

        row = {
            "id": 1,
            "subject": "Physics",
            "resolution": json.dumps({"subject": "Physics", "videos": [{"id": 303}]}),
        }
        items = service._video_items(row)
        item = next(i for i in items if i.video_id == 303)
        assert item.minutes == 32 - 8  # only the unwatched remainder is queued

    def test_remaining_minutes_still_flip_watched(self, client):
        # finish the video in a second plan: slice 8 + remainder 24 = 32
        self._seed_slice()
        client.post("/api/plan/2/mark-done", data={"block_ids": "41"})
        with db.connect() as con:
            con.execute(
                "INSERT INTO plan_days(id,plan_date,window_start,window_end,created_at,status)"
                " VALUES(3,'2026-11-14','13:00','18:45','x','confirmed')"
            )
            con.execute(
                "INSERT INTO plan_blocks(id,plan_day_id,position,block_type,subject,video_id,"
                "chunk,start_min,length_min,overflow) VALUES(51,3,0,'video','Physics',303,"
                "'part ~24m',0,24,0)"
            )
        client.post("/api/plan/3/mark-done", data={"block_ids": "51"})
        with db.connect() as con:
            st = con.execute("SELECT status FROM videos WHERE id=303").fetchone()["status"]
        assert st == "watched"
        assert db.get_setting("vwatched_303") == "32"


class TestConfirmWithTestBlock:
    """A plan containing a solving-tests block must confirm: 'test' isn't a
    valid plan_blocks.block_type, so it's stored as 'practice' with
    video_id NULL — keeping it out of the per-video watched accounting."""

    def _stash_plan_with_test(self):
        import app.api.planner_routes as pr
        from app.planner.engine import QueueItem, build_day

        items = [
            QueueItem(kind="video", subject="Physics", video_id=302, title="v302", minutes=60, test_min=45),
        ]
        p = build_day("2026-11-11", items, 780, 1125)  # 13:00-18:45
        assert any(b.kind == "test" for b in p.blocks)  # sanity
        pr._last_plan = {
            "plans": [(0, p)],
            "week_id": None,
            "ws": 780,
            "we": 1125,
            "win_list": [(780, 1125)],
            "its": {0: items},
        }

    def _new_day_id(self):
        """The plan_day id that confirm_plan just inserted (fixture seeds id=1,
        so the confirmed day is a fresh, higher id)."""
        with db.connect() as con:
            return con.execute("SELECT MAX(id) m FROM plan_days").fetchone()["m"]

    def test_confirm_does_not_crash(self, client):
        self._stash_plan_with_test()
        r = client.post("/api/plan/confirm")
        assert r.status_code == 200

    def test_test_block_stored_as_practice(self, client):
        self._stash_plan_with_test()
        client.post("/api/plan/confirm")
        day = self._new_day_id()
        with db.connect() as con:
            rows = con.execute(
                "SELECT block_type, video_id FROM plan_blocks WHERE plan_day_id=? ORDER BY position",
                (day,),
            ).fetchall()
        kinds = [r["block_type"] for r in rows]
        assert "test" not in kinds  # CHECK constraint would have failed before
        # the drill is a 'practice' row and is NOT tied to the video's parts
        pr_rows = [r for r in rows if r["block_type"] == "practice"]
        assert pr_rows and all(r["video_id"] is None for r in pr_rows)

    def test_test_block_excluded_from_watched_parts(self, client):
        self._stash_plan_with_test()
        client.post("/api/plan/confirm")
        day = self._new_day_id()
        # mark every video_id'd block done -> video must flip 'watched'
        # even though a test block exists in the same day.
        with db.connect() as con:
            vid_blocks = con.execute(
                "SELECT id FROM plan_blocks WHERE plan_day_id=? AND video_id IS NOT NULL",
                (day,),
            ).fetchall()
        ids = ",".join(str(b["id"]) for b in vid_blocks)
        client.post(f"/api/plan/{day}/mark-done", data={"block_ids": ids})
        with db.connect() as con:
            st = con.execute("SELECT status FROM videos WHERE id=302").fetchone()["status"]
        assert st == "watched"


class TestRemovePlanDay:
    """The Calendar 'Remove' button: drops the plan_days row + its blocks +
    its gcal_events, and — if pushed — deletes the tagged Google events."""

    @pytest.fixture()
    def seeded(self, client):
        # plan_day 2: pushed (has gcal_events); plan_day 3: not pushed
        with db.connect() as con:
            con.execute(
                "INSERT INTO plan_days(id,plan_date,window_start,window_end,created_at,status)"
                " VALUES(2,'2026-11-12','13:00','18:45','x','pushed'),"
                "        (3,'2026-11-13','13:00','18:45','x','confirmed')"
            )
            con.execute(
                "INSERT INTO plan_blocks(id,plan_day_id,position,block_type,subject,video_id,"
                "chunk,start_min,length_min,overflow) VALUES"
                "(21,2,0,'video','Physics',301,'part 1/1',0,60,0),"
                "(31,3,0,'video','Physics',301,'part 1/1',0,60,0)"
            )
            con.execute(
                "INSERT INTO gcal_events(event_id,plan_block_id,plan_day_id,start,end,summary,pushed_at)"
                " VALUES('evt-21',21,2,'s','e','Physics -s','now')"
            )
        return client

    def test_unpushed_removes_db_only(self, seeded):
        with (
            patch("app.api.calendar_routes.gcal.ensure_calendar") as cal_mock,
            patch("app.api.calendar_routes.push_mod.delete_plan_day_events") as del_mock,
        ):
            r = seeded.post("/api/calendar/remove", data={"plan_day_id": "3"})
        assert r.status_code == 200
        cal_mock.assert_not_called()  # nothing pushed -> no Google work at all
        del_mock.assert_not_called()
        with db.connect() as con:
            assert con.execute("SELECT 1 FROM plan_days WHERE id=3").fetchone() is None
            assert con.execute("SELECT 1 FROM plan_blocks WHERE plan_day_id=3").fetchone() is None

    def test_pushed_calls_google_delete_first(self, seeded):
        with (
            patch("app.api.calendar_routes.gcal.ensure_calendar", return_value="cal"),
            patch("app.api.calendar_routes.push_mod.delete_plan_day_events", return_value=1) as del_mock,
        ):
            r = seeded.post("/api/calendar/remove", data={"plan_day_id": "2"})
        assert r.status_code == 200
        del_mock.assert_called_once_with(2, "cal")
        with db.connect() as con:
            assert con.execute("SELECT 1 FROM plan_days WHERE id=2").fetchone() is None
            assert con.execute("SELECT 1 FROM plan_blocks WHERE plan_day_id=2").fetchone() is None

    def test_google_error_retains_plan_and_ownership_for_retry(self, seeded):
        from app.gcal import client as gc

        with (
            patch("app.api.calendar_routes.gcal.ensure_calendar", return_value="cal"),
            patch(
                "app.api.calendar_routes.push_mod.delete_plan_day_events",
                side_effect=gc.GCalError("offline"),
            ),
        ):
            r = seeded.post("/api/calendar/remove", data={"plan_day_id": "2"})
        assert r.status_code == 200
        assert "error" in r.text
        with db.connect() as con:
            assert con.execute("SELECT 1 FROM plan_days WHERE id=2").fetchone()
            assert con.execute("SELECT 1 FROM gcal_events WHERE event_id='evt-21'").fetchone()


class TestCalendarTotals:
    """The Calendar table shows study/rest minutes per planned day."""

    def test_confirmed_days_carry_study_and_rest(self, client):
        from app.api import calendar_routes

        days = {d["id"]: d for d in calendar_routes._confirmed_days()}
        # fixture day 1: two 80+70 video blocks, no rest blocks
        assert days[1]["study_min"] == 150
        assert days[1]["rest_min"] == 0
        with db.connect() as con:
            con.execute(
                "INSERT INTO plan_blocks(plan_day_id,position,block_type,subject,video_id,"
                "chunk,start_min,length_min,overflow) VALUES(1,2,'rest',NULL,NULL,NULL,150,15,0)"
            )
        days = {d["id"]: d for d in calendar_routes._confirmed_days()}
        assert days[1]["rest_min"] == 15
        assert days[1]["study_min"] == 150  # rest never counts as study
