"""Regression checks for the cloud audit, using synthetic planner data only."""

import json
import sqlite3

import pytest
from bs4 import BeautifulSoup

from app import db
from app.pdf.extract import DayRow, TaskCell, WeekParse
from app.planner import accepted, pdf_schedule
from app.planner.push import dry_run
from tests import test_pdf_schedule as helpers
from tests.test_pdf_schedule import _block_ids, accept, lib, preview, row  # noqa: F401

library_ui = helpers.ui


def upload(client, monkeypatch, topic, *, later=False, activity="ویدیو آموزشی"):
    from app.api import import_routes

    wp = WeekParse(
        [
            DayRow(
                1,
                "1405/08/24" if later else "1405/08/17",
                [TaskCell(1, "فیزیک", topic, activity=activity, start="10:00", end="10:30")],
            )
        ],
        "1405/08/23" if later else "1405/08/16",
        "1405/08/29" if later else "1405/08/22",
        total_rows=1,
    )
    monkeypatch.setattr(import_routes, "parse_pdf", lambda _: wp)
    result = client.post("/api/import/upload", files={"file": ("synthetic.pdf", b"%PDF synthetic")})
    assert result.status_code == 200
    return BeautifulSoup(result.text, "html.parser").select_one('input[name="draft"]')["value"]


def confirm(client, token):
    return client.post("/api/import/confirm", data={"draft": token})


def test_two_tabs_watched_is_staged_and_confirmation_uses_the_matching_draft(library_ui, monkeypatch):
    db.set_setting("vwatched_108", "5")
    db.set_setting("vwatched_107", "10")
    a = upload(library_ui, monkeypatch, "حرکت پارت ۲")
    b = upload(library_ui, monkeypatch, "حرکت پارت ۳", later=True)
    assert "pending confirmation" in library_ui.post(f"/api/review/{a}-1_1/watched").text
    assert db.get_setting("vwatched_108") == "5"
    assert "saved" in confirm(library_ui, a).text
    assert "expired" in confirm(library_ui, a).text
    assert db.get_setting("vwatched_108") is None
    assert db.get_setting("vwatched_107") == "10"
    with db.connect() as con:
        assert con.execute("SELECT status FROM videos WHERE id=108").fetchone()[0] == "watched"
        assert con.execute("SELECT status FROM videos WHERE id=107").fetchone()[0] == "unwatched"
        assert con.execute("SELECT j_start FROM schedule_weeks WHERE id=2").fetchone()[0] == "1405/08/16"
    assert "pending confirmation" in library_ui.post(f"/api/review/{b}-1_1/watched").text
    assert "canceled" in library_ui.post("/api/import/cancel", data={"draft": b}).text
    assert "expired" in confirm(library_ui, b).text
    assert library_ui.post(f"/api/review/{b}-1_1/watched").status_code == 410
    assert db.get_setting("vwatched_107") == "10"


def test_manual_pick_cannot_smuggle_chemistry_into_physics_label(library_ui, monkeypatch):
    a = upload(library_ui, monkeypatch, "حرکت پارت ۲")
    with db.connect() as con:
        con.execute("INSERT INTO courses(id,title) VALUES (260,'Chemistry')")
        con.execute("INSERT INTO sections(id,course_id,title,position) VALUES (2,260,'Intro',1)")
        con.execute(
            "INSERT INTO videos(id,course_id,section_id,position,title,minutes) VALUES (210,260,2,1,'Intro',30)"
        )
    bad = library_ui.post(f"/api/review/{a}-1_1/fix", data={"video_ids": "210"})
    assert bad.status_code == 422 and "does not match" in bad.text
    assert "saved" in confirm(library_ui, a).text
    with db.connect() as con:
        r = con.execute("SELECT subject,resolution FROM schedule_rows WHERE week_id=2").fetchone()
        assert r["subject"] == "Physics"
        assert json.loads(r["resolution"])["videos"][0]["id"] == 108


def test_partial_stored_in_content_time_and_replans_after_speed_change(library_ui):
    row(1, 1, targets=(108,))
    with db.connect() as con:
        con.execute("UPDATE videos SET minutes=180 WHERE id=108")
    d = accept(library_ui, preview(library_ui, windows="10:00-15:00"))
    first, second = _block_ids(d, "video")
    with pytest.raises(ValueError, match="earlier parts"):
        accepted.record(d, {second})
    accepted.record(d, {first})
    assert json.loads(db.get_setting("vwatch_content_108")) == [180, 5400]
    library_ui.post("/api/settings/speed", data={"speed": "1.5"})
    now = pdf_schedule.generate(1, [1], [[600, 900]])[0]
    assert [b["minutes"] for b in now["blocks"] if b["kind"] == "video"] == [60]
    assert now["tasks"][0]["status"] == "Pending"
    another = accept(library_ui, preview(library_ui, windows="10:00-15:00"))
    accepted.record(another, set(_block_ids(another, "video")))
    with db.connect() as con:
        assert con.execute("SELECT status FROM videos WHERE id=108").fetchone()[0] == "watched"


def test_legacy_minutes_preserved_until_explicit_reconciliation(library_ui):
    row(1, 1, targets=(108,))
    db.set_setting("vwatched_108", "12")
    assert "Confirm the actual video timestamp" in preview(library_ui)
    assert db.get_setting("vwatched_108") == "12"
    assert db.get_setting("vwatch_content_108") is None
    res = library_ui.post(
        "/api/pdf-plan/confirm-position", data={"video_id": 108, "minutes": 10, "seconds": 15}
    )
    assert "Saved the video timestamp" in res.text
    assert json.loads(db.get_setting("vwatch_content_108")) == [30, 615]
    assert "resume at 10:15" in preview(library_ui)


def test_identical_practice_stays_done_but_changed_assignment_does_not(library_ui, monkeypatch):
    a = upload(library_ui, monkeypatch, "مرور حرکت", activity="حل تمرین")
    assert "saved" in confirm(library_ui, a).text
    d = accept(library_ui, preview(library_ui, week_id=2))
    accepted.record(d, set(_block_ids(d, "practice")))
    a = upload(library_ui, monkeypatch, "مرور حرکت", activity="حل تمرین")
    assert "saved" in confirm(library_ui, a).text
    assert pdf_schedule.generate(3, [1], [[600, 660]])[0]["tasks"][0]["status"] == "Completed"
    a = upload(library_ui, monkeypatch, "تمرین تازه", activity="حل تمرین")
    assert "saved" in confirm(library_ui, a).text
    assert pdf_schedule.generate(4, [1], [[600, 660]])[0]["tasks"][0]["status"] == "Pending"
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM practice_done").fetchone()[0] == 1


def test_json_round_trip_maps_and_atomic_rollback_plus_database_backup(library_ui, tmp_path):
    with db.connect() as con:
        con.execute("INSERT INTO practice_done VALUES('retained','today')")
        con.execute(
            "INSERT INTO section_map(course_id,map_type,pattern,section_id) VALUES(140,'topic_name','retain',1)"
        )
    exported = library_ui.get("/api/export").json()
    db.set_setting("vwatched_108", "12")

    def restore(document):
        return library_ui.post("/api/import-json", files={"file": ("test.json", json.dumps(document))})

    malformed = dict(exported, settings=[{"key": "bad", "value": 1}])
    assert "No progress or settings changed" in restore(malformed).text
    assert db.get_setting("vwatched_108") == "12"
    assert "Imported 6 statuses" in restore(exported).text
    assert db.get_setting("vwatched_108") is None

    backup = library_ui.get("/api/export-database")
    assert backup.status_code == 200 and backup.content.startswith(b"SQLite format 3")
    path = tmp_path / "backup-export.db"
    path.write_bytes(backup.content)
    with sqlite3.connect(path) as con:
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("SELECT task_key FROM practice_done").fetchone()[0] == "retained"
        assert con.execute("SELECT pattern FROM section_map").fetchone()[0] == "retain"


def test_ics_and_dryrun_skip_overflow(library_ui):
    row(1, 1, kind="practice", targets=(), minutes=15, topic="One")
    row(1, 2, kind="practice", targets=(), minutes=90, topic="Two")
    d = accept(library_ui, preview(library_ui, windows="23:30-24:00"))
    expected = dry_run(d)
    assert expected["count"] > 0 and expected["skipped"] == 1
    ics = library_ui.post("/api/plan/ics", data={"plan_day_id": d})
    assert ics.text.count("BEGIN:VEVENT") == expected["count"]
