"""Synthetic accepted schedules only. A preview must not save any choice."""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app import db, paths
from app.api import pdf_plan_routes
from app.planner import accepted, catchup, progress
from app.planner import pdf_schedule as pdf
from tests.test_pdf_schedule import SAT, row, seed, token

TEHRAN = ZoneInfo("Asia/Tehran")
SUNDAY = datetime(2026, 11, 8, 8, tzinfo=TEHRAN)


@pytest.fixture(autouse=True)
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(pdf, "today", lambda: SAT)
    monkeypatch.setattr(catchup, "local_now", lambda: SUNDAY)
    db.init_db()
    seed()


def save(days, windows=None, sleep=None):
    plans = pdf.generate(1, days, windows or [[600, 720]], sleep=sleep)
    with db.connect() as con:
        return accepted.save(con, plans)


def exercise(day, slot=1, subject="Physics", minutes=30):
    return row(day, slot, subject, "practice", topic=f"Revision {day}", minutes=minutes)


def dump():
    with db.connect() as con:
        return list(con.iterdump())


def test_tehran_midnight_accepted_only_no_practice_or_video_from_drafts():
    exercise(0)
    exercise(1, minutes=120)
    assert catchup.report()["overdue"]["rows"] == []
    save([0, 1])
    before = datetime.fromisoformat("2026-11-07T20:29:59+00:00")
    after = datetime.fromisoformat("2026-11-07T20:30:00+00:00")
    assert catchup.report(now=before)["overdue"]["minutes"] == 0
    assert catchup.report(now=after)["overdue"]["minutes"] == 30
    exercise(0, 2, "Chemistry", minutes=25)
    assert catchup.report()["overdue"]["minutes"] == 30
    save([0])
    assert catchup.report()["overdue"]["minutes"] == 55


def test_split_shared_partial_credit_speed_change_and_accepted_practice():
    row(0, 1, targets=(108,))
    row(0, 2, targets=(108,))
    row(2, 1, targets=(107,))
    with db.connect() as con:
        con.execute("UPDATE videos SET minutes=180 WHERE id=108")
    save([0], [[600, 1000]])
    db.set_setting("extra_flat", "12")
    progress.reconcile(108, 120 * 60 + 3)
    db.set_setting("speed_courses", '{"140":2}')
    r = catchup.report()
    assert r["courses"]["minutes"] == 30
    assert r["overlap"] == {"video:108"}
    assert r["overdue"]["minutes"] == 30 + 15 + 15
    assert len(r["overdue"]["rows"]) == 3
    assert r["overdue"]["rows"][0].position == "120:03 / 180:00"
    assert r["days"][0]["first"]["padding"] == 12
    assert r["days"][1]["later"]["padding"] == 12
    db.set_setting("speed_courses", '{"140":1}')
    assert catchup.report()["overdue"]["minutes"] == 90


def test_legacy_or_missing_is_not_zero_and_review_does_not_invent_finish_times():
    row(0, 1, targets=(108,))
    row(3, 1, targets=(106,))
    save([0])
    db.set_setting("vwatched_108", "10")
    with db.connect() as con:
        con.execute("UPDATE videos SET minutes=NULL WHERE id=107")
    r = catchup.report()
    assert r["courses"]["minutes"] is None
    assert r["courses"]["unknown"] == 2
    assert r["overdue"]["unknown"] == 1
    assert r["overdue"]["minutes"] == 15
    assert r["days"][0]["first"]["finish"] is None


def test_watched_substitute_done_exercises_and_optional_extras_excluded():
    row(0, 1)
    ids = save([0], [[600, 1000]])
    first = catchup.report()
    assert first["overdue"]["minutes"] == 45
    with db.connect() as con:
        plan = json.loads(con.execute("SELECT snapshot FROM pdf_plans WHERE day_id=?", ids).fetchone()[0])
        assert any(t["role"] == "Catch-up" for t in plan["tasks"])
        blocks = con.execute(
            "SELECT id FROM plan_blocks WHERE plan_day_id=? ORDER BY position", ids
        ).fetchall()
    accepted.record(ids[0], {blocks[0][0], blocks[2][0]})
    assert catchup.report()["overdue"]["rows"] == []


def test_day_order_gap_and_legacy_cutoff_never_edited():
    exercise(0, minutes=45)
    exercise(1, minutes=30)
    exercise(1, 2, "Persian", 20)
    exercise(2, 1, "Chemistry", 25)
    exercise(3, minutes=20)
    db.set_setting("pdf_order_1_1", '["Persian","Physics"]')
    save([0, 1, 2, 3], [[600, 660], [720, 810]], sleep=780)
    state = dump()
    r = catchup.report(windows=[[800, 1050]])
    first, following = r["days"]
    assert first["subjects"] == ["Persian", "Physics"]
    assert first["remaining"] == [[600, 660], [720, 780]]
    assert first["saved_cutoff"] == "13:00"
    assert first["first"]["finish"] == "13:30"
    assert first["first"]["overflow"] == 30
    assert first["later"]["finish"] == "12:30"
    assert first["later"]["changes"] == 0
    assert following["date"] == "2026-11-10"
    assert following["first"]["finish"] == "10:20"
    assert following["later"]["finish"] == "12:20"
    assert following["later"]["changes"] == 2
    assert dump() == state


def test_no_next_slot_selected_date_and_late_clock():
    exercise(0)
    exercise(0, 2, "Biology", 10)
    exercise(1)
    exercise(3)
    save([0])
    r = catchup.report(subject="Biology", now=SUNDAY.replace(hour=21), windows=[[800, 900]])
    assert r["no_next"] and not r["days"][0]["later"]
    assert r["days"][0]["first"]["finish"] is None
    assert r["days"][0]["first"]["overflow"] == 55
    r = catchup.report(day="2026-11-10", subject="Physics", windows=[[800, 900]])
    assert len(r["days"]) == 1 and r["no_next"]
    assert r["days"][0]["first"]["finish"] == "14:35"
    assert r["days"][0]["source"] == "Imported · estimate"


def test_duplicate_accepted_carry_in_not_added_again():
    exercise(0)
    exercise(1)
    exercise(3)
    save([0])
    plans = pdf.generate(1, [1, 3], [[600, 800]], asof=SUNDAY.date())
    with db.connect() as con:
        accepted.save(con, plans)
    r = catchup.report()
    assert r["overdue"]["minutes"] == 30
    first, second = r["days"]
    assert first["first"]["finish"] == "11:15"
    assert first["first"]["changes"] == 0 and first["later"]["finish"] == "10:30"
    assert second["later"]["finish"] == "11:15"


def test_report_and_controls_get_only_preserve_calendar_plans_and_preferences():
    from app.main import create_app

    row(0, 1, targets=(108,))
    exercise(1)
    exercise(3)
    db.set_setting("planner_sleep", "23:45")
    save([0])
    with db.connect() as con:
        con.execute("INSERT INTO calendar_colors VALUES('unchanged','3')")
    api = TestClient(create_app())
    before = dump()
    tokens = list(pdf_plan_routes.drafts)
    page = api.get(
        "/planner/catch-up", params={"subject": "Physics", "windows": "12:00-14:00", "sleep": "13:15"}
    )
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    soup = BeautifulSoup(page.text, "html.parser")
    assert "45 min" in soup.select_one("#overdue summary").text
    assert "13:45" in soup.select_one(".recovery-option").text
    assert soup.find("input", attrs={"name": "sleep"}) is None
    assert "Saved cutoff" not in page.text
    ignored = api.get(
        "/planner/catch-up", params={"subject": "Physics", "windows": "12:00-14:00", "sleep": "bad"}
    )
    assert ignored.text == page.text
    assert all(f["method"] == "get" for f in soup.find_all("form"))
    assert not soup.select("[hx-post]")
    assert "non-overlapping" in api.get("/planner/catch-up?windows=bad").text
    assert "no longer available" in api.get("/planner/catch-up?day=missing").text
    assert api.post("/planner/catch-up").status_code == 405
    assert "/planner/catch-up" in api.get("/planner").text
    assert "/planner/catch-up" in api.get("/library/behind").text
    assert before == dump()
    assert tokens == list(pdf_plan_routes.drafts)


def test_empty_without_an_import():
    with db.connect() as con:
        con.execute("DELETE FROM schedule_weeks")
    assert catchup.report()["subjects"] == []


def test_mixed_credit_unknown_after_library_duration_change_and_skipped():
    row(0, 1, targets=(108,))
    row(2, 1, targets=(106,))
    save([0])
    progress.reconcile(108, 600)
    with db.connect() as con:
        con.execute("UPDATE videos SET minutes=40 WHERE id=108")
        con.execute("UPDATE videos SET status='skipped' WHERE id=107")
    r = catchup.report()
    assert len(r["courses"]["rows"]) == 1
    assert r["courses"]["unknown"] == 1 and r["courses"]["minutes"] is None
    assert r["overdue"]["unknown"] == 1
    assert r["days"][0]["first"]["finish"] is None


def test_repeated_import_preserves_one_accepted_copy_and_ignores_drafts():
    exercise(0, minutes=25)
    save([0])
    with db.connect() as con:
        con.execute(
            "INSERT INTO schedule_weeks(id,label,j_start,j_end,imported_at) "
            "VALUES(2,'New','1405/08/16','1405/08/22','again')"
        )
        con.execute(
            "INSERT INTO schedule_rows(week_id,day,slot,subject,raw_topic,slot_minutes,row_type) "
            "VALUES(2,0,1,'Physics','Other',55,'practice')"
        )
    assert catchup.report()["overdue"]["minutes"] == 25
    plans = pdf.generate(2, [0], [[600, 760]])
    with db.connect() as con:
        accepted.save(con, plans)
    assert catchup.report()["overdue"]["minutes"] == 55


def test_only_time_left_today_and_overnight_sleep():
    exercise(0, minutes=35)
    exercise(1, minutes=30)
    save([0, 1], [[600, 700], [1190, 1320]], sleep=60)
    now = SUNDAY.replace(hour=21, minute=5, second=18)
    day = catchup.report(now=now)["days"][0]
    assert day["remaining"] == [[1266, 1320]]
    assert day["first"]["finish"] == "22:26"
    assert day["first"]["overflow"] == 26


def test_shared_new_work_keeps_video_on_earlier_date_in_both_forecasts():
    row(0, 1, targets=(108,))
    row(1, 1, targets=(108,))
    row(2, 1, targets=(108,))
    save([0, 1, 2])
    r = catchup.report()
    assert r["days"][0]["later"]["pending"] == 2  # Current lesson + practice.
    for option in ("first", "later"):
        shifts = [s for d in r["days"] for s in d[option]["shifts"] if s["after"]]
        assert sum(s["item"].video == 108 for s in shifts) == 1
        assert sum(s["item"].kind == "practice" for s in shifts) == 3


def test_unplanned_dates_count_latest_import_only_and_do_not_create_debt():
    from app.main import create_app

    exercise(0)
    exercise(0, 2, "Chemistry")
    with db.connect() as con:
        con.execute(
            "INSERT INTO schedule_weeks(id,label,j_start,j_end,imported_at) "
            "VALUES(2,'Second import','1405/08/16','1405/08/22','test')"
        )
        con.execute(
            "INSERT INTO schedule_rows(week_id,day,slot,subject,raw_topic,row_type,slot_minutes) "
            "VALUES(2,0,1,'Physics','Other topic','practice',15)"
        )
    api = TestClient(create_app())
    before = dump()
    result = catchup.report()
    assert result["unplanned"] == {"2026-11-07": 2}
    assert not result["overdue"]["rows"] and not result["days"]
    links = BeautifulSoup(api.get("/planner/catch-up").text, "html.parser").select("#unplanned-dates a")
    assert [a["href"] for a in links] == ["/planner?week_id=2"]
    assert before == dump()
    with db.connect() as con:
        accepted.save(con, pdf.generate(2, [0], [[600, 720]]))
    assert catchup.report()["unplanned"] == {}


def test_bookmark_propagates_to_each_view_once_and_never_credits_practice():
    row(0, 1, targets=(108,))
    row(2, 1, targets=(107,))
    with db.connect() as con:
        con.execute("UPDATE videos SET minutes=45 WHERE id=108")
    day = save([0])[0]
    accepted.save_position(day, 108, 23 * 60 + 15, 0)
    db.set_setting("speed_courses", '{"140":1.5}')
    before = dump()
    report = catchup.report()
    assert report["courses"]["minutes"] == 15
    assert report["overdue"]["minutes"] == 30  # 15 watch + 15 practice
    assert report["overlap"] == {"video:108"}
    assert report["days"][0]["first"]["finish"] == "13:45"  # single watch, practice, rest
    assert dump() == before
    accepted.save_position(day, 108, 45 * 60, 23 * 60 + 15)
    final = catchup.report()
    assert final["courses"]["minutes"] == 0
    assert final["overdue"]["minutes"] == 15
    assert final["overdue"]["rows"][0].kind == "practice"


def test_imported_catchup_uses_only_remaining_windows_with_no_prework_credit():
    exercise(0, minutes=45)
    exercise(1, minutes=30)
    save([0])
    db.set_setting("planner_sleep", "09:00")
    before = dump()
    windows = [[600, 630], [720, 750]]
    first = catchup.report(windows=windows)["days"][0]
    assert first["remaining"] == windows
    assert first["saved_cutoff"] is None
    assert first["first"]["overflow"] > 0
    work = [step["after"] for step in first["first"]["shifts"] if step["after"]]
    assert work and min(work) >= "10:00"
    clipped = catchup.report(windows=windows, now=SUNDAY.replace(hour=11))["days"][0]
    assert clipped["remaining"] == [[720, 750]]
    assert min(step["after"] for step in clipped["first"]["shifts"] if step["after"]) >= "12:00"
    assert dump() == before


def test_new_pdf_preview_ignores_legacy_sleep_and_keeps_shortfall_warning():
    from app.main import create_app

    exercise(1, minutes=55)
    db.set_setting("planner_sleep", "not a time")
    with TestClient(create_app()) as api:
        before = dump()
        page = BeautifulSoup(api.get("/planner").text, "html.parser")
        assert page.find("input", attrs={"name": "sleep"}) is None
        assert "Only these windows count as study time." in page.text
        response = api.post("/api/plan", data=dict(
            week_id=1, day=1, windows="13:00-13:20,14:00-14:15", sleep="ignored",
        ))
        assert response.status_code == 200 and "Outside window" in response.text
        assert "Needs " in response.text and "additional minutes" in response.text
        _, days, _ = pdf_plan_routes.drafts[token(response.text)]
        assert None is days[0]["sleep"]
        assert days[0]["windows"] == [[780, 800], [840, 855]]
        assert days[0]["blocks"][0]["start"] == 60
        assert "cutoff saved" not in response.text
        assert dump() == before


def test_actual_progress_repreview_preserves_cutoff_until_new_acceptance():
    from app.main import create_app

    row(1, 1, targets=(108,))
    windows = [[600, 840]]
    day_id, = save([1], windows, sleep=630)
    accepted.save_position(day_id, 108, 12 * 60 + 15, 0)
    with TestClient(create_app()) as api:
        before = dump()
        page = BeautifulSoup(api.get("/planner").text, "html.parser")
        assert page.find("input", attrs={"name": "sleep"}) is None
        button = page.select_one(f'form[hx-post="/api/pdf-plan/{day_id}/repreview"]')
        assert button and "saved cutoff" in button.text
        refresh = api.post(f"/api/pdf-plan/{day_id}/repreview", data={"sleep": "0", "windows": "0"})
        opts, refresh_days, _ = pdf_plan_routes.drafts[token(refresh.text)]
        assert opts["windows"] == windows and refresh_days[0]["sleep"] == 630
        assert refresh_days[0]["watch"]["108"]["start"] == 12 * 60 + 15
        next_preview = api.post("/api/plan", data={"week_id": 1, "day": 1, "windows": "10:00-14:00"})
        fresh_token = token(next_preview.text)
        assert pdf_plan_routes.drafts[fresh_token][1][0]["sleep"] is None
        assert dump() == before
        with db.connect() as con:
            old = con.execute("SELECT snapshot FROM pdf_plans WHERE day_id=?", (day_id,)).fetchone()[0]
        assert "Open saved plan" in api.post("/api/pdf-plan/accept", data={"token": fresh_token}).text
        with db.connect() as con:
            history = con.execute("SELECT snapshot,active FROM pdf_plans ORDER BY day_id").fetchall()
        assert tuple(history[0]) == (old, 0) and history[1]["active"] == 1
        assert json.loads(history[1]["snapshot"])["sleep"] is None
        assert json.loads(history[1]["snapshot"])["watch"]["108"]["start"] == 12 * 60 + 15
        assert "plan was replaced" in api.post(f"/api/pdf-plan/{day_id}/repreview").text


def test_absent_legacy_cutoff_field_keeps_saved_plan_readable():
    from app.main import create_app

    exercise(0)
    exercise(1)
    ids = save([0, 1])
    with db.connect() as con:
        for day_id in ids:
            row = con.execute("SELECT snapshot FROM pdf_plans WHERE day_id=?", (day_id,)).fetchone()
            data = json.loads(row["snapshot"])
            del data["sleep"]
            con.execute("UPDATE pdf_plans SET snapshot=? WHERE day_id=?", (json.dumps(data), day_id))
    with TestClient(create_app()) as api:
        before = dump()
        assert api.get("/planner").status_code == 200
        assert api.get("/planner/catch-up").status_code == 200
        assert "Estimated finish" in api.post(f"/api/pdf-plan/{ids[1]}/repreview").text
        assert dump() == before
