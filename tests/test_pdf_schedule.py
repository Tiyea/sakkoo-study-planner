"""A–T use synthetic library records, verified PDF mappings and explicit local dates."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app import db, paths
from app.gcal import client as gcal
from app.planner import accepted
from app.planner import pdf_schedule as pdf

SAT = date(2026, 11, 7)


def seed():
    with db.connect() as c:
        c.execute(
            "INSERT INTO schedule_weeks(id,label,j_start,j_end,imported_at) "
            "VALUES(1,'Test week','1405/08/16','1405/08/22','test')"
        )
        c.execute("INSERT INTO courses(id,title) VALUES(140,'فیزیک'),(2,'Empty')")
        c.execute("INSERT INTO sections(id,course_id,title,position) VALUES(1,140,'حرکت',1)")
        # IDs run backwards to catch accidental ordering by ID or title.
        c.executemany(
            "INSERT INTO videos(id,course_id,section_id,position,title,minutes,status,note) "
            "VALUES(?,140,1,?,?,30,?,'retain')",
            [(110 - i, i, f"جلسه {i}", "watched" if i == 1 else "unwatched") for i in range(1, 7)],
        )
    db.set_setting("extra_flat", "0")
    db.set_setting("test_min_default", "15")


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "DB_PATH", tmp_path / "planner.db")
    monkeypatch.setattr(paths, "BACKUP_DIR", tmp_path / "backup")
    monkeypatch.setattr(pdf, "today", lambda: SAT)
    db.init_db()
    seed()


def row(
    day,
    slot,
    subject="Physics",
    kind="video",
    targets=(106,),
    topic="پارت ۴",
    minutes=None,
    source="",
    tests=None,
):
    with db.connect() as c:
        return c.execute(
            "INSERT INTO schedule_rows(week_id,day,slot,subject,raw_topic,source,tests,slot_minutes,row_type,resolution)"
            " VALUES(1,?,?,?,?,?,?,?,?,?)",
            (
                day,
                slot,
                subject,
                topic,
                source,
                tests,
                minutes,
                kind,
                json.dumps({"videos": [{"id": v} for v in targets]}),
            ),
        ).lastrowid


def generate(days=(1,), cap=345, **kw):
    return pdf.generate(1, list(days), [[600, 600 + cap]], **kw)


def ids(day):
    return [b["video"] for b in day["blocks"] if b["kind"] == "video"]


def test_a_b_g_h_i_daily_fidelity_mandatory_priority(lib):
    row(1, 1)
    row(1, 2, kind="practice", topic="حل تمرین از مبحث ویدیو", source="کتاب", tests=7, minutes=40)
    row(1, 3, "Chemistry", "practice", topic="Independent revision")
    row(1, 4, "Persian", "practice", topic="Reading", minutes=10)
    row(2, 1, "Geometry", "practice")
    db.set_setting("practice_policy_Chemistry", '{"minutes":25}')
    d = generate(cap=165)[0]
    assert d["subjects"] == ["Physics", "Chemistry", "Persian"]
    assert ids(d) == [108]
    assert [t["minutes"] for t in d["tasks"]] == [30, 40, 25, 10]
    assert d["tasks"][0]["original"] == "پارت ۴" and d["tasks"][0]["progress"] == "Watched: جلسه 1"
    assert "جلسه 2" in d["tasks"][1]["title"] and d["tasks"][1]["review"]
    assert "7 exercises" in d["tasks"][1]["source"]
    db.set_setting("practice_policy_Physics", '{"minutes":12,"override":true}')
    assert generate(cap=155)[0]["tasks"][1]["minutes"] == 12


def test_c_d_lesson_practice_and_breaks_are_atomic(lib):
    row(1, 1)
    d = generate(cap=210)[0]
    assert ids(d) == [108, 107, 106]
    assert pdf.totals(d)["total"] == 210 and pdf.totals(d)["rest"] == 75
    assert ids(generate(cap=209)[0]) == [108, 107]
    assert not d["offers"]
    d = generate(cap=400)[0]
    assert ids(d) == [108, 107, 106] and d["offers"][0]["video"] == 105
    assert ids(generate(cap=400, approvals=[[1, 105]])[0]) == [108, 107, 106, 105]
    assert generate(cap=400, declines=[[1, 105]])[0]["offers"] == []


def test_e_f_skipped_and_progress_gaps(lib):
    row(1, 1)
    with db.connect() as c:
        c.execute("UPDATE videos SET status='watched' WHERE id IN (107,105)")
    assert ids(generate(cap=80)[0]) == [108]
    with db.connect() as c:
        c.execute("UPDATE videos SET status='skipped' WHERE id=108")
    assert ids(generate(cap=80)[0]) == [106]
    with db.connect() as c:
        c.execute("UPDATE videos SET status='watched' WHERE id=106")
    d = generate(cap=400)[0]
    assert not ids(d) and not d["offers"]
    assert d["tasks"][0]["status"] == "Fulfilled" and d["blocks"][0]["kind"] == "practice"
    with db.connect() as c:
        c.execute("UPDATE videos SET status='skipped' WHERE id=106")
    assert generate()[0]["tasks"][0]["status"] == "Unresolved"


def test_j_k_projected_overload_sleep_and_split(lib):
    row(1, 1, targets=(108,))
    row(1, 2, kind="practice", topic="حل تمرین از مبحث ویدیو", minutes=270)
    with db.connect() as c:
        c.execute("UPDATE videos SET minutes=180 WHERE id=108")
    d = pdf.generate(1, [1], [[1080, 1440]], sleep=1380)[0]
    assert [b["minutes"] for b in d["blocks"]] == [90, 15, 90, 15, 270]
    assert sum(b["overflow"] for b in d["blocks"]) == 1
    summary = pdf.totals(d)
    assert (summary["total"], summary["deficit"], summary["finish"]) == (480, 120, "02:00 (+1d)")
    assert summary["midnight"] and summary["sleep"] and not d["offers"]


def test_l_m_recover_only_on_assigned_day_without_false_fulfillment(lib):
    row(1, 1)
    row(2, 1, "Chemistry", "practice", topic="Revision")
    row(3, 1, targets=(105,))
    monday, tuesday = generate((2, 3), cap=60, asof=date(2026, 11, 9))
    assert monday["subjects"] == ["Chemistry"] and not ids(monday)
    assert ids(tuesday) == [108]
    videos = [t for t in tuesday["tasks"] if t["kind"] == "video"]
    assert [t["status"] for t in videos] == ["Overdue", "Shared"]
    assert [t["due"] for t in videos] == ["2026-11-08", "2026-11-10"]
    assert len([b for b in tuesday["blocks"] if b["kind"] == "practice"]) == 2


def test_n_o_projection_and_divergence_leave_saved_revision_intact(lib, monkeypatch):
    row(1, 1)
    row(3, 1)
    days = generate((1, 3), cap=60)
    assert [ids(d) for d in days] == [[108], [107]]
    with db.connect() as c:
        accepted.save(c, days)
        saved = c.execute("SELECT snapshot FROM pdf_plans").fetchall()
        assert c.execute("SELECT COUNT(*) FROM videos WHERE status='watched'").fetchone()[0] == 1
        monkeypatch.setattr(pdf, "today", lambda: date(2026, 11, 9))
        cat = pdf.Catalog(c, 1)
        assert "unfinished" in accepted.view(days[1], cat)["warnings"][0]
        assert c.execute("SELECT snapshot FROM pdf_plans").fetchall() == saved
        assert not any(r[0] for r in c.execute("SELECT COUNT(*) FROM practice_done"))


def test_missing_targets_partial_credit_multiple_targets_and_last_overdue(lib, monkeypatch):
    row(1, 1, targets=(106, 105))
    from app.planner.progress import reconcile

    reconcile(108, 600)
    d = generate(cap=115)[0]
    assert ids(d) == [108, 107] and d["blocks"][0]["minutes"] == 20
    with db.connect() as c:
        c.execute("UPDATE videos SET minutes=NULL WHERE id=108")
    d = generate(cap=400)[0]
    assert d["tasks"][0]["status"] == "Unresolved" and not ids(d)
    row(4, 1, "Other", "unresolved", targets=(), topic="Unknown")
    row(5, 1, "Empty", "video", targets=())
    assert generate((4,), cap=400)[0]["tasks"][0]["original"] == "Unknown"
    assert generate((5,), cap=400)[0]["tasks"][0]["status"] == "Unresolved"
    monkeypatch.setattr(pdf, "today", lambda: date(2026, 11, 14))
    with db.connect() as c:
        assert all(t["next"] is None for t in accepted.overdue(pdf.Catalog(c, 1)))


@pytest.fixture
def ui(lib, monkeypatch):
    from app.main import create_app

    monkeypatch.setattr(gcal, "status", lambda: gcal.GCalStatus(False, False, None, None))
    guard = Mock(side_effect=AssertionError("Unexpected Google API call"))
    monkeypatch.setattr(gcal, "api", guard)
    monkeypatch.setattr(gcal, "ensure_calendar", guard)
    with TestClient(create_app()) as client:
        yield client
    guard.assert_not_called()


def token(html):
    return BeautifulSoup(html, "html.parser").select_one("input[name=token]")["value"]


def preview(ui, **options):
    return ui.post("/api/plan", data=dict(week_id=1, day=1, windows="10:00-11:30") | options).text


def accept(ui, html):
    res = ui.post("/api/pdf-plan/accept", data={"token": token(html)})
    assert "Open saved plan" in res.text
    with db.connect() as c:
        return c.execute("SELECT MAX(day_id) FROM pdf_plans WHERE active=1").fetchone()[0]


def test_p_q_order_practice_completion_stale_preview_and_history(ui):
    row(1, 1)
    row(1, 2, "Persian", "practice", minutes=10)
    page = ui.get("/planner")
    assert page.status_code == 200 and "Preview week" in page.text
    html = preview(ui)
    changed = ui.post("/api/pdf-plan/change", data=dict(token=token(html), day=1, subject="Persian", move=-1))
    day_id = accept(ui, changed.text)
    with db.connect() as c:
        blocks = c.execute(
            "SELECT * FROM plan_blocks WHERE plan_day_id=? AND block_type!='rest' ORDER BY position",
            (day_id,),
        ).fetchall()
    assert [b["subject"] for b in blocks] == ["Persian", "Physics", "Physics"]
    assert [b["start_min"] for b in blocks] == [0, 25, 70]
    assert "Open custom planner" in ui.get("/planner").text
    html = preview(ui)
    ui.post(f"/api/pdf-plan/{day_id}/done", data={"block_ids": blocks[1]["id"]})
    with db.connect() as c:
        assert c.execute("SELECT status FROM videos WHERE id=108").fetchone()[0] == "watched"
        assert c.execute("SELECT COUNT(*) FROM practice_done").fetchone()[0] == 0
    assert "Review a fresh preview" in ui.post("/api/pdf-plan/accept", data={"token": token(html)}).text
    ui.post(f"/api/pdf-plan/{day_id}/done", data={"block_ids": blocks[2]["id"]})
    page = ui.get("/planner").text
    assert "Practice completion changed" in page
    ui.post("/api/pdf-plan/practice", data=dict(subject="Persian", minutes=8, override=True))
    new_id = accept(ui, preview(ui))
    assert new_id != day_id
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM practice_done").fetchone()[0] == 1
        assert c.execute("SELECT active FROM pdf_plans WHERE day_id=?", (day_id,)).fetchone()[0] == 0
        snapshot = json.loads(
            c.execute("SELECT snapshot FROM pdf_plans WHERE day_id=?", (new_id,)).fetchone()[0]
        )
        assert snapshot["subjects"] == ["Persian", "Physics"] and not ids(snapshot)
        assert c.execute("SELECT COUNT(*) FROM gcal_events").fetchone()[0] == 0
        assert c.execute("SELECT raw_topic FROM schedule_rows WHERE slot=1").fetchone()[0] == "پارت ۴"
    assert accept(ui, preview(ui)) == new_id


def test_q_confirm_reviewed_import_manually_and_decline(ui, monkeypatch):
    from app.api import import_routes
    from app.pdf.extract import DayRow, TaskCell, WeekParse

    sample = WeekParse(
        [DayRow(1, "1405/08/17", [TaskCell(1, "فیزیک", "مبحث نامشخص")])],
        "1405/08/16",
        "1405/08/22",
        total_rows=1,
    )
    monkeypatch.setattr(import_routes, "parse_pdf", lambda _: sample)
    response = ui.post(
        "/api/import/upload", files={"file": ("week.pdf", b"%PDF synthetic", "application/pdf")}
    )
    assert response.status_code == 200 and "Confirm" in response.text
    draft = BeautifulSoup(response.text, "html.parser").select_one('input[name="draft"]')["value"]
    ui.post(f"/api/review/{draft}-1_1/fix", data={"video_ids": "106"})
    assert "saved" in ui.post("/api/import/confirm", data={"draft": draft}).text
    html = preview(ui, week_id=2, windows="10:00-18:00")
    assert "Approve extra lesson" in html
    declined = ui.post("/api/pdf-plan/change", data=dict(token=token(html), day=1, decline=105))
    assert "Approve extra lesson" not in declined.text
    accept(ui, declined.text)
    assert "Calendar" in ui.get("/calendar").text


def test_r_s_retry_after_lost_response_and_remote_tag_check(ui, monkeypatch):
    row(1, 1, targets=(108,))
    day_id = accept(ui, preview(ui))
    from app.planner import push

    remote = {}
    lost = [True]

    def fake_api(method, path, body=None):
        if method == "POST":
            assert path == "/calendars/dedicated/events"
            eid = body["id"]
            if eid in remote:
                raise gcal.Conflict("duplicate")
            remote[eid] = body
            if lost.pop() if lost else False:
                raise gcal.GCalError("Simulated lost acknowledgment")
            return body
        eid = path.rsplit("/", 1)[-1]
        assert path.startswith("/calendars/dedicated/events/")
        if method == "DELETE":
            del remote[eid]
            return {}
        assert method == "GET"
        return remote[eid]

    monkeypatch.setattr(gcal, "api", fake_api)
    monkeypatch.setattr(gcal, "ensure_calendar", lambda: "dedicated")
    assert "dry-run" in ui.post("/api/calendar/push", data={"plan_day_id": day_id}).text
    assert not remote
    colors = iter([1, 2, 3, 4, 5, 6] * 20)
    monkeypatch.setattr(push.secrets, "randbelow", lambda _: next(colors))
    preview_html = ui.post("/api/calendar/dryrun", data={"plan_day_id": day_id}).text
    assert "Google color" in preview_html and not remote
    data = {"plan_day_id": day_id, "token": token(preview_html)}
    assert "failed" in ui.post("/api/calendar/push", data=data).text
    ui.post("/api/calendar/push", data=data)
    baseline = dict(remote)
    ui.post("/api/calendar/push", data=data)
    assert remote == baseline and len(remote) == 3
    colors = {b["colorId"] for b in remote.values() if b["summary"] != "Rest"}
    assert len(colors) == 2 and all(1 <= int(c) <= 11 for c in colors)
    assert b"BEGIN:VCALENDAR" in ui.post("/api/plan/ics", data=data).content
    eid = next(iter(remote))
    remote[eid]["extendedProperties"] = {}
    remote["unrelated"] = {"id": "unrelated"}
    assert "Ownership check failed" in ui.post("/api/calendar/replan", data=data).text
    assert eid in remote and "unrelated" in remote
    with db.connect() as c:
        assert c.execute("SELECT 1 FROM gcal_events WHERE event_id=?", (eid,)).fetchone()


def test_t_migration_backups_foreign_keys_and_idempotence(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    monkeypatch.setattr(paths, "DB_PATH", path)
    monkeypatch.setattr(paths, "BACKUP_DIR", tmp_path / "backups")
    with sqlite3.connect(path) as c:
        c.executescript(db.SCHEMA)
    seed()
    row(1, 1)
    with db.connect() as c:
        c.execute("INSERT INTO plan_days VALUES(1,'2026-11-08','13:00','14:00','test','pushed')")
        c.execute(
            "INSERT INTO plan_blocks(id,plan_day_id,position,block_type,start_min,length_min) VALUES(1,1,0,'practice',0,20)"
        )
        c.execute("INSERT INTO gcal_events(event_id,plan_day_id,plan_block_id) VALUES('legacy',1,1)")
        tables = (
            "courses",
            "videos",
            "settings",
            "schedule_weeks",
            "schedule_rows",
            "plan_days",
            "plan_blocks",
            "gcal_events",
        )
        before = {t: c.execute(f"SELECT * FROM {t}").fetchall() for t in tables}
    db.init_db()
    db.init_db()
    assert len(list(paths.BACKUP_DIR.glob("*.db"))) == 1
    with db.connect() as c, db.connect(next(paths.BACKUP_DIR.glob("*.db"))) as backup:
        for table in tables:
            assert (
                c.execute(f"SELECT * FROM {table}").fetchall()
                == before[table]
                == backup.execute(f"SELECT * FROM {table}").fetchall()
            )
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def _block_ids(day_id, kind):
    with db.connect() as c:
        return [
            r["id"]
            for r in c.execute(
                "SELECT id FROM plan_blocks WHERE plan_day_id=? AND block_type=? ORDER BY position",
                (day_id, kind),
            )
        ]


def test_exercise_resolution_is_per_lesson_preserves_original_and_stale_edits(ui):
    row(1, 1)
    pair = row(1, 2, kind="practice", topic="حل تمرین", source="Book", tests=8, minutes=30)
    with db.connect() as c:
        c.execute("UPDATE schedule_rows SET activity='حل تمرین از مبحث ویدیو' WHERE id=?", (pair,))
    initial = preview(ui)
    assert "Exercise review needed" in initial
    key = BeautifulSoup(initial, "html.parser").select_one("input[name=practice_key]")["value"]
    assert key.endswith("@108")
    edit = dict(token=token(initial), day=1, practice_key=key, exercises="Chapter A <selected>")
    updated = ui.post("/api/pdf-plan/change", data=edit).text
    assert "Chapter A &lt;selected&gt;" in updated and "Exercise review needed" not in updated
    assert (
        "Review a fresh preview"
        in ui.post("/api/pdf-plan/change", data=edit | {"exercises": "stale choice"}).text
    )
    assert "Review a fresh preview" in ui.post("/api/pdf-plan/accept", data=dict(token=token(initial))).text
    assert "Chapter A" in preview(ui)
    saved = accept(ui, updated)
    accepted.record(saved, set(_block_ids(saved, "practice")))
    with db.connect() as c:
        assert c.execute("SELECT status FROM videos WHERE id=108").fetchone()[0] == "unwatched"
        assert c.execute("SELECT raw_topic, tests, source FROM schedule_rows WHERE id=?", (pair,)).fetchone()[
            :
        ] == ("حل تمرین", 8, "Book")
        c.execute("UPDATE videos SET status='skipped' WHERE id=108")
    replanned = preview(ui)
    assert "Chapter A" not in replanned and "Exercise review needed" in replanned
    assert (
        BeautifulSoup(replanned, "html.parser")
        .select_one("input[name=practice_key]")["value"]
        .endswith("@107")
    )
    assert "Exercise choices changed" not in ui.get("/planner").text
    assert "Preview this day from actual progress" in ui.get("/planner").text
    new = accept(ui, replanned)
    with pytest.raises(ValueError, match="Review this exercise"):
        accepted.record(new, set(_block_ids(new, "practice")))
    with db.connect() as c:
        assert [r[0] for r in c.execute("SELECT task_key FROM practice_done")] == [key]


def test_partial_credit_replan_is_idempotent_after_manual_reset(ui):
    row(1, 1, targets=(108,))
    with db.connect() as c:
        c.execute("UPDATE videos SET minutes=180 WHERE id=108")
    first = accept(ui, preview(ui, windows="10:00-14:00"))
    a, b = _block_ids(first, "video")
    accepted.record(first, {a})
    accepted.record(first, {a})
    assert db.get_setting("vwatched_108") == "90"
    assert generate(cap=120)[0]["blocks"][0]["minutes"] == 90
    second = accept(ui, preview(ui, windows="10:00-14:00"))
    with pytest.raises(ValueError, match="replaced"):
        accepted.record(first, {b})
    assert db.get_setting("vwatched_108") == "90"
    db.clear_watch_credit(108)
    with pytest.raises(ValueError, match="progress or timing"):
        accepted.record(second, set(_block_ids(second, "video")))
    assert db.get_setting("vwatched_108") is None
    assert generate(cap=240)[0]["tasks"][0]["minutes"] == 180
    third = accept(ui, preview(ui, windows="10:00-14:00"))
    accepted.record(third, set(_block_ids(third, "video")))
    with db.connect() as c:
        assert c.execute("SELECT status FROM videos WHERE id=108").fetchone()[0] == "watched"
        assert c.execute("SELECT COUNT(*) FROM practice_done").fetchone()[0] == 0


def test_missing_or_contradictory_watch_credit_never_creates_a_fake_minute(lib):
    row(1, 1)
    db.set_setting("vwatched_108", "30")
    d = generate()[0]
    assert d["tasks"][0]["status"] == "Unresolved"
    assert not ids(d) and not d["offers"]


def test_prior_week_reimports_recover_latest_once_with_no_history_rewrite(lib):
    row(1, 1, kind="practice", topic="New")
    row(3, 1, kind="practice", topic="Later")
    with db.connect() as c:
        for wid, text in [(2, "Earlier import"), (3, "Corrected")]:
            c.execute(
                "INSERT INTO schedule_weeks(id,j_start,imported_at) VALUES(?,'1405/08/09','test')", (wid,)
            )
            c.execute(
                "INSERT INTO schedule_rows(week_id,day,slot,subject,raw_topic,row_type,slot_minutes) VALUES(?,1,1,'Physics',?,'practice',15)",
                (wid, text),
            )
    sunday, tuesday = generate((1, 3))
    assert [t["original"] for t in sunday["tasks"]] == ["Corrected", "New"]
    assert sunday["tasks"][0]["due"] == "2026-11-01"
    assert [t["original"] for t in tuesday["tasks"]] == ["Later"]
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM schedule_rows").fetchone()[0] == 4
        assert len(accepted.overdue(pdf.Catalog(c, 1))) == 1


def test_projected_missed_practice_alone_suggests_replanning(lib, monkeypatch):
    row(1, 1, kind="practice", topic="General review")
    row(3, 1)
    first, second = generate((1, 3), cap=80)
    assert second["projected"] and not second["dependencies"]
    with db.connect() as c:
        saved = accepted.save(c, [first, second])
    monkeypatch.setattr(pdf, "today", lambda: date(2026, 11, 9))
    with db.connect() as c:
        warnings = accepted.view(second, pdf.Catalog(c, 1))["warnings"]
        assert any("required practice" in w for w in warnings)
    accepted.record(saved[0], set(_block_ids(saved[0], "practice")))
    with db.connect() as c:
        assert not accepted.view(second, pdf.Catalog(c, 1))["warnings"]


def test_shared_substitute_cannot_fulfill_two_later_pdf_targets(lib, monkeypatch):
    row(1, 1)
    row(3, 1, targets=(105,))
    monkeypatch.setattr(pdf, "today", lambda: date(2026, 11, 9))
    day = generate((3,), cap=80)[0]
    assert ids(day) == [108]
    with db.connect() as c:
        day_id = accepted.save(c, [day])[0]
    accepted.record(day_id, set(_block_ids(day_id, "video")))
    nxt = generate((3,), cap=80)[0]
    assert ids(nxt) == [107]
    assert [t["target"] for t in nxt["tasks"] if t["kind"] == "video"] == [105]


def test_gaps_can_supply_rest_and_sleep_blocks_extra_work(lib):
    row(1, 1)
    day = pdf.generate(1, [1], [[600, 630], [700, 715]])[0]
    assert [b["kind"] for b in day["blocks"]] == ["video", "practice"]
    assert pdf.totals(day)["deficit"] == 0
    d = generate(cap=400, sleep=660)[0]
    assert ids(d) == [108] and not d["offers"]
    d = pdf.generate(1, [1], [[1320, 1440]], sleep=1260)[0]
    assert pdf.totals(d)["sleep"]


def test_active_revision_and_calendar_guard_span_reimports(ui):
    row(1, 1)
    with db.connect() as c:
        c.execute("INSERT INTO schedule_weeks(id,j_start,imported_at) VALUES(2,'1405/08/16','again')")
        c.execute(
            "INSERT INTO schedule_rows(week_id,day,slot,subject,row_type,raw_topic,slot_minutes) VALUES(2,1,1,'Physics','practice','review',15)"
        )
    obsolete = preview(ui, week_id=2)
    orig = accept(ui, preview(ui))
    assert "Review a fresh preview" in ui.post("/api/pdf-plan/accept", data={"token": token(obsolete)}).text
    ui.post("/api/calendar/dryrun", data={"plan_day_id": orig})
    with db.connect() as c:
        c.execute("UPDATE calendar_blocks SET attempted=1 WHERE block_id=?", (_block_ids(orig, "video")[0],))
    repeated = preview(ui, week_id=2)
    assert "repeated import" in repeated
    newer = accept(ui, repeated)
    assert "archived" in ui.post("/api/calendar/dryrun", data={"plan_day_id": orig}).text
    assert "Clear the archived" in ui.post("/api/calendar/dryrun", data={"plan_day_id": newer}).text
    with db.connect() as c:
        assert [r[0] for r in c.execute("SELECT active FROM pdf_plans ORDER BY day_id")] == [0, 1]


def test_unresolved_manual_pick_rejects_bad_or_deleted_targets_and_preserves_selection(ui):
    from app.api import review_routes

    review_routes.stash("pending", "unresolved", "", [], 0, "unknown")
    assert "Resolve" in ui.post("/api/review/pending/watched").text
    assert ui.post("/api/review/pending/fix", data={"video_ids": "106,bad"}).status_code == 422
    assert ui.post("/api/review/pending/fix", data={"video_ids": "106,999"}).status_code == 422
    with db.connect() as c:
        c.execute("UPDATE videos SET removed=1 WHERE id=105")
    assert ui.post("/api/review/pending/fix", data={"video_ids": "105"}).status_code == 422
    assert "2 picked" in ui.post("/api/review/pending/fix", data={"video_ids": "106,108,106"}).text
    corrected = review_routes.take("pending")
    assert corrected["subject"] == "Physics" and [v["id"] for v in corrected["videos"]] == [108, 106]
    assert ui.post("/api/review/pending/fix", data={"video_ids": "0"}).status_code == 422
    assert review_routes.take("pending") == corrected


def test_manually_reset_progress_gets_fresh_block_ids_without_losing_history(ui):
    row(1, 1, targets=(108,))
    d = accept(ui, preview(ui))
    previous = _block_ids(d, "video")
    accepted.record(d, set(previous))
    with db.connect() as c:
        c.execute("UPDATE videos SET status='unwatched' WHERE id=108")
    db.clear_watch_credit(108)
    assert "Watch credit was reset" in ui.get("/planner").text
    with pytest.raises(ValueError, match="credit was reset"):
        accepted.record(d, set(previous))
    replacement = accept(ui, preview(ui))
    assert replacement != d
    assert db.get_setting(f"done_block_{previous[0]}") == "1"
    accepted.record(replacement, set(_block_ids(replacement, "video")))
    with db.connect() as c:
        assert c.execute("SELECT status FROM videos WHERE id=108").fetchone()[0] == "watched"
