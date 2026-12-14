"""Sync logic tests — mocked client, temp DB. No network."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app import db
from app.sakkoo.client import SakkooError, SessionExpired
from app.sakkoo.parsers import ParsedSection, ParsedVideo, SidebarEntry
from app.sakkoo.sync import sync_all


@pytest.fixture()
def mem_db(tmp_path, monkeypatch):
    monkeypatch.setattr("app.paths.DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr("app.paths.BACKUP_DIR", tmp_path / "bak")
    db.init_db(tmp_path / "t.db")
    yield tmp_path / "t.db"


def _client(course_sections: dict[int, list[ParsedSection]], sidebar: dict[int, SidebarEntry]):
    cl = MagicMock()
    cl.has_cookie = True
    cl.fetch_package.return_value = [
        type("C", (), {"id": cid, "title": f"c{cid}", "listed_minutes": None, "teacher": None})
        for cid in course_sections
    ]
    cl.fetch_course.side_effect = lambda cid: (f"c{cid}", course_sections[cid])
    cl.fetch_player_sidebar.side_effect = lambda vid: (None, sidebar)
    return cl


def _sec(title, ids):
    return ParsedSection(title=title, year=None, videos=[ParsedVideo(id=i, title=f"v{i}") for i in ids])


@pytest.fixture(autouse=True)
def no_courtesy_sleep(monkeypatch):
    monkeypatch.setattr("app.sakkoo.sync.time.sleep", lambda _: None)


class TestSync:
    def test_inserts_videos_and_minutes(self, mem_db):
        cl = _client({1: [_sec("s1", [10, 11])]}, {10: SidebarEntry("s1", 30), 11: SidebarEntry("s1", 40)})
        res = sync_all(client=cl)
        assert res.new_total == 2
        with db.connect() as con:
            mins = {r["id"]: r["minutes"] for r in con.execute("SELECT id,minutes FROM videos")}
        assert mins == {10: 30, 11: 40}

    def test_second_sync_no_dupes_keeps_status(self, mem_db):
        secs = {1: [_sec("s1", [10, 11])]}
        side = {10: SidebarEntry("s1", 30), 11: SidebarEntry("s1", 40)}
        sync_all(client=_client(secs, side))
        with db.connect() as con:
            con.execute("UPDATE videos SET status='watched' WHERE id=10")
        res = sync_all(client=_client(secs, side))
        assert res.new_total == 0
        with db.connect() as con:
            st = con.execute("SELECT status FROM videos WHERE id=10").fetchone()["status"]
        assert st == "watched"

    def test_removed_flag(self, mem_db):
        secs1 = {1: [_sec("s1", [10, 11])]}
        secs2 = {1: [_sec("s1", [10])]}  # video 11 disappears
        side = {10: SidebarEntry("s1", 30), 11: SidebarEntry("s1", 40)}
        sync_all(client=_client(secs1, side))
        sync_all(client=_client(secs2, {10: SidebarEntry("s1", 30)}))
        with db.connect() as con:
            r = con.execute("SELECT removed FROM videos WHERE id=11").fetchone()
        assert r["removed"] == 1

    def test_missing_minutes_counted(self, mem_db):
        cl = _client({1: [_sec("s1", [10, 11])]}, {10: SidebarEntry("s1", 30)})  # 11 has no minutes
        res = sync_all(client=cl)
        assert res.courses[0].missing_minutes == 1

    @pytest.mark.parametrize("cards, scope", [([], None), ([], [1]), ([1], [2]), ([1], [])])
    def test_empty_discovery_and_missing_scope_preserve_snapshot(self, mem_db, cards, scope):
        cl = _client({1: [_sec("s1", [10, 11])]}, {10: SidebarEntry("s1", 30)})
        sync_all(client=cl)
        baseline = _snapshot()
        cl.fetch_package.return_value = [c for c in cl.fetch_package.return_value if c.id in cards]
        with pytest.raises(SakkooError):
            sync_all(client=cl, course_ids=scope)
        assert _snapshot() == baseline

    @pytest.mark.parametrize("sections", [[], [_sec("s1", [])], [_sec("s1", [10, 10])]])
    def test_invalid_course_does_not_remove_videos(self, mem_db, sections):
        cl = _client({1: [_sec("s1", [10, 11])]}, {10: SidebarEntry("s1", 30)})
        sync_all(client=cl)
        baseline = _snapshot()
        cl.fetch_course.return_value = None
        cl.fetch_course.side_effect = lambda _: ("c1", sections)
        res = sync_all(client=cl)
        assert res.failed_courses
        assert not res.successful
        assert _snapshot() == baseline

    def test_reorder_add_remove_restore_and_preserve_manual_data(self, mem_db):
        sync_all(client=_client({1: [_sec("s1", [10, 11, 12])]}, {10: SidebarEntry("s1", 30)}))
        with db.connect() as con:
            section_id = con.execute("SELECT id FROM sections").fetchone()["id"]
            con.execute("UPDATE videos SET status='watched',note='keep note' WHERE id=10")
            con.execute("UPDATE videos SET status='skipped' WHERE id=11")
        db.set_setting("vwatched_12", "8")
        old_marker = db.get_setting("last_sync")
        res = sync_all(client=_client({1: [_sec("s1", [12, 13, 10])]}, {}), course_ids=[1])
        assert res.successful and res.new_total == 1 and res.courses[0].removed == 1
        with db.connect() as con:
            assert [
                r["id"] for r in con.execute("SELECT id FROM videos WHERE removed=0 ORDER BY position")
            ] == [12, 13, 10]
            assert con.execute("SELECT id FROM sections").fetchone()["id"] == section_id
            v = con.execute("SELECT status,note,minutes FROM videos WHERE id=10").fetchone()
            assert tuple(v) == ("watched", "keep note", 30)
            assert tuple(con.execute("SELECT status,removed FROM videos WHERE id=11").fetchone()) == (
                "skipped",
                1,
            )
        assert db.get_setting("vwatched_12") == "8"
        assert db.get_setting("last_sync") == old_marker
        res = sync_all(client=_client({1: [_sec("s1", [12, 13, 10, 11])]}, {}), course_ids=[1])
        assert res.new_total == 0
        with db.connect() as con:
            assert tuple(con.execute("SELECT status,removed FROM videos WHERE id=11").fetchone()) == (
                "skipped",
                0,
            )

    def test_partial_and_expired_runs_do_not_advance_full_sync(self, mem_db):
        cl = _client({1: [_sec("s1", [10])], 2: [_sec("s2", [20])]}, {})
        sync_all(client=cl)
        db.set_setting("last_sync", "last-good-marker")
        for failure in (SakkooError("unreadable course"), SessionExpired()):
            cl.fetch_course.side_effect = lambda cid, failure=failure: (
                (_ for _ in ()).throw(failure) if cid == 2 else ("c1", [_sec("s1", [10])])
            )
            res = sync_all(client=cl)
            assert not res.successful
            assert db.get_setting("last_sync") == "last-good-marker"

    def test_scope_fetches_only_requested_course(self, mem_db):
        cl = _client({1: [_sec("s1", [10])], 2: [_sec("s2", [20])]}, {})
        res = sync_all(client=cl, course_ids=[2])
        assert res.successful and res.course_ids == [2]
        cl.fetch_course.assert_called_once_with(2)
        assert db.get_setting("last_sync") is None
        assert list((mem_db.parent / "bak").glob("planner-*.db"))

    def test_successful_refresh_preserves_downstream_rows(self, mem_db):
        sync_all(client=_client({1: [_sec("s1", [10])]}, {}))
        with db.connect() as con:
            sid = con.execute("SELECT id FROM sections").fetchone()["id"]
            con.execute("INSERT INTO subject_course_map VALUES('Chemistry',1,0)")
            con.execute(
                "INSERT INTO section_map(course_id,map_type,pattern,section_id) VALUES(1,'year_chapter','Y12:ch1',?)",
                (sid,),
            )
            con.execute("INSERT INTO schedule_weeks(id,imported_at) VALUES(1,'2026-12-07T01:00:00+03:30')")
            con.execute("INSERT INTO schedule_rows(week_id,day,slot,resolution) VALUES(1,0,1,'[10]')")
            con.execute(
                "INSERT INTO plan_days(id,plan_date,window_start,window_end,created_at) VALUES(1,'2026-12-07','13:00','15:00','2026-12-07T01:00:00+03:30')"
            )
            con.execute(
                "INSERT INTO plan_blocks(id,plan_day_id,position,block_type,video_id,start_min,length_min) VALUES(1,1,1,'video',10,0,30)"
            )
            con.execute(
                "INSERT INTO gcal_events(event_id,plan_block_id,plan_day_id) VALUES('synthetic-id',1,1)"
            )
        db.set_setting("vwatched_10", "8")
        before = _snapshot()
        assert sync_all(client=_client({1: [_sec("s1", [11, 10])]}, {}), course_ids=[1]).successful
        after = _snapshot()
        for table in ("settings", "section_map", "schedule_rows", "plan_days", "plan_blocks", "gcal_events"):
            assert before[table] == after[table]

    def test_hadi_source_confirmed_y12_order(self, mem_db):
        # Public metadata verified live Dec 7; HTML remains synthetic elsewhere.
        old_ids = [6037, 6038, 6049, 6380, 6381, 6500, 6503, 6504, 6567, 6568, 6569, 6570, 6571, 6609, 6572]
        new_ids = old_ids[:-1] + [6635, 6660, 6681, 6684, 6787, 6788, 6789, 6802, 6803] + old_ids[-1:]
        sync_all(client=_client({260: [_sec("Y12", old_ids)]}, {}))
        res = sync_all(client=_client({260: [_sec("Y12", new_ids)]}, {}), course_ids=[260])
        assert res.successful and res.new_total == 9
        with db.connect() as con:
            assert [
                r["id"] for r in con.execute("SELECT id FROM videos WHERE removed=0 ORDER BY position")
            ] == new_ids
        assert sync_all(client=_client({260: [_sec("Y12", new_ids)]}, {}), course_ids=[260]).new_total == 0

    def test_ambiguous_section_change_rejected(self, mem_db):
        sync_all(client=_client({1: [_sec("s1", [10]), _sec("s2", [20])]}, {}))
        baseline = _snapshot()
        res = sync_all(client=_client({1: [_sec("s2", [20]), _sec("s1", [10])]}, {}))
        assert not res.successful and "section layout" in res.courses[0].error
        assert _snapshot() == baseline

    def test_cross_course_video_id_conflict_rejected(self, mem_db):
        sync_all(client=_client({1: [_sec("s1", [10])]}, {}))
        res = sync_all(client=_client({2: [_sec("s2", [10])]}, {}))
        assert not res.successful
        with db.connect() as con:
            assert con.execute("SELECT course_id FROM videos WHERE id=10").fetchone()["course_id"] == 1


def _snapshot():
    with db.connect() as con:
        return {
            table: [tuple(r) for r in con.execute(f"SELECT * FROM {table} ORDER BY 1")]
            for table in (
                "courses",
                "sections",
                "videos",
                "settings",
                "section_map",
                "schedule_rows",
                "plan_days",
                "plan_blocks",
                "gcal_events",
            )
        }
