"""Regression cases for the PDF Planner's actual Preview day button."""

from datetime import date

import pytest
from bs4 import BeautifulSoup

from app import db
from app.api.pdf_plan_routes import drafts, windows_for
from app.planner import accepted, push
from app.planner import pdf_schedule as pdf
from tests import test_pdf_schedule as fixtures
from tests.test_pdf_schedule import _block_ids, accept, ids, preview, row, token

lib = fixtures.lib
ui = fixtures.ui

TUESDAY = date(2026, 11, 10)
WINDOWS = "12:30-18:45,22:00-00:00"


def overloaded_tuesday():
    # One legitimate PDF row maps to a whole course: 2,443 minutes before practice.
    videos = list(range(201, 242))
    with db.connect() as c:
        c.execute("INSERT INTO courses(id,title) VALUES(137,'English')")
        c.execute("INSERT INTO sections(id,course_id,title,position) VALUES(2,137,'Lessons',1)")
        c.executemany(
            "INSERT INTO videos(id,course_id,section_id,position,title,minutes,status,note) "
            "VALUES(?,137,2,?,?,?,'unwatched','')",
            [(v, n, f"English lesson {n}", 60 if n <= 40 else 43) for n, v in enumerate(videos, 1)],
        )
    for slot in range(1, 21):
        row(2, slot, "English", "practice", topic=f"Older review {slot}", minutes=250)
    row(3, 1, "English", targets=videos, topic="English lesson series")
    row(3, 2, "Chemistry", "practice", topic="Chemical equilibrium", minutes=45)
    row(3, 3, "Physics", "practice", topic="Circular motion", minutes=45)
    row(4, 1, "Physics", "practice", topic="Tomorrow only", minutes=60)


def day_button(ui, windows=WINDOWS):
    return preview(ui, scope="day", day=3, day_from=0, day_to=6, windows=windows)


def single_day(html):
    (day,) = drafts[token(html)][1]
    return day


def assert_inside(day):
    begin = day["windows"][0][0]
    prev = None
    for b in day["blocks"]:
        start = begin + b["start"]
        end = start + b["minutes"]
        assert not b["overflow"] and any(a <= start < end <= z for a, z in day["windows"])
        if b["kind"] != "rest":
            assert prev is None or start >= prev + pdf.REST_MIN
            prev = end
    assert not day["blocks"] or day["blocks"][-1]["kind"] != "rest"


def test_overloaded_pdf_row_does_not_spill_into_work_or_next_days(ui, monkeypatch):
    monkeypatch.setattr(pdf, "today", lambda: TUESDAY)
    overloaded_tuesday()
    projected = pdf.generate(1, [3], windows_for(WINDOWS))[0]
    assert "(+" in pdf.totals(projected)["finish"]
    assert any("Older review" in t["original"] for t in projected["tasks"])

    html = day_button(ui)
    day = single_day(html)
    assert day["date"] == "2026-11-10" and day["focus_day"]
    assert day["windows"] == [[750, 1125], [1320, 1440]]
    assert all(t["due"] == day["date"] for t in day["tasks"])
    assert "Older review" not in html and "Tomorrow only" not in html and "(+" not in html
    assert_inside(day)
    study = [b for b in day["blocks"] if b["kind"] != "rest"]
    assert [b["subject"] for b in study[:3]] == ["English", "Chemistry", "Physics"]
    assert study[0]["start"] == 0 and study[-1]["start"] >= 1320 - 750
    assert day["deferred"] and all("start" not in b for b in day["deferred"])
    stat = pdf.totals(day)
    assert 0 < stat["total"] <= stat["capacity"] == 495
    assert stat["video"] + sum(b["minutes"] for b in day["deferred"] if b["kind"] == "video") == 2443
    assert sum(b["minutes"] for b in study + day["deferred"]) == sum(t["minutes"] for t in day["tasks"])
    soup = BeautifulSoup(html, "html.parser")
    assert len(soup.select(".pdf-day")) == 1
    assert "495 min (8 h 15 min)" in soup.select_one(".pdf-stats").get_text(" ", strip=True)
    assert "2,443 min" not in soup.select_one(".pdf-stats").text
    deferred = soup.select_one("details.deferred-work:not([open])")
    assert "2,443 min (40 h 43 min)" in deferred.text
    assert "English lesson 41" in deferred.text
    assert len(soup.select(".pdf-assignment")) == len(day["tasks"])
    assert "60 min (1 h 0 min)" in soup.select_one(".pdf-timeline").text
    with db.connect() as c:
        assert not c.execute("SELECT 1 FROM pdf_plans").fetchone()
        assert c.execute("SELECT COUNT(*) FROM videos WHERE status='watched'").fetchone()[0] == 1
    saved = accept(ui, html)
    check = push.dry_run(saved)
    assert check["count"] == len(day["blocks"]) and check["skipped"] == 0
    assert "English lesson 41" not in str(check["blocks"])
    assert "Deferred work" in ui.get("/planner").text
    assert single_day(ui.post(f"/api/pdf-plan/{saved}/repreview").text) == day


def test_manual_priority_survives_change_and_short_windows(ui):
    row(3, 1, "English", "practice", topic="E1", minutes=45)
    row(3, 2, "English", "practice", topic="E2", minutes=45)
    row(3, 3, "Physics", "practice", topic="P1", minutes=45)
    row(3, 4, "Physics", "practice", topic="P2", minutes=45)
    html = day_button(ui, "12:30-14:15")
    assert [b["subject"] for b in single_day(html)["blocks"] if b["subject"]] == ["English", "Physics"]
    changed = ui.post(
        "/api/pdf-plan/change", data=dict(token=token(html), day=3, subject="Physics", move=-1)
    ).text
    assert "Using your chosen subject order" in changed
    for h in [changed, day_button(ui, "12:30-14:15")]:
        d = single_day(h)
        assert [b["subject"] for b in d["blocks"] if b["subject"]] == ["Physics", "Physics"]
        assert_inside(d)


def test_partial_video_only_credits_scheduled_chunk(ui):
    row(3, 1, targets=(108,))
    with db.connect() as c:
        c.execute("UPDATE videos SET minutes=180 WHERE id=108")
    html = day_button(ui, "22:30-24:00")
    d = single_day(html)
    assert ids(d) == [108] and [b["minutes"] for b in d["blocks"]] == [90]
    assert [b["minutes"] for b in d["deferred"]] == [90, 15]
    assert "22:30–24:00" in html and "following day" not in html and "(+" not in html
    assert pdf.totals(d)["finish"] == "24:00"
    saved = accept(ui, html)
    accepted.record(saved, set(_block_ids(saved, "video")))
    assert db.get_setting("vwatched_108") == "90"
    with db.connect() as c:
        assert c.execute("SELECT status FROM videos WHERE id=108").fetchone()[0] == "unwatched"
        assert not c.execute("SELECT 1 FROM practice_done").fetchone()
    fresh = single_day(ui.post(f"/api/pdf-plan/{saved}/repreview").text)
    assert fresh["focus_day"] and fresh["watch"]["108"]["start"] == 5400
    assert ids(fresh) == [108] and fresh["deferred"][0]["kind"] == "practice"


def test_no_complete_block_fits_or_earlier_subject_too_long(ui):
    row(3, 1, "English", "practice", topic="Extended essay", minutes=180)
    html = day_button(ui, "22:00-00:00")
    d = single_day(html)
    assert not d["blocks"] and d["deferred"][0]["minutes"] == 180
    assert "No complete block fits" in html and pdf.totals(d)["finish"] == "—"
    assert "Extended essay" in BeautifulSoup(html, "html.parser").select_one(".deferred-work").text
    row(3, 2, "Physics", "practice", topic="Optics", minutes=45)
    d = single_day(day_button(ui, "22:00-00:00"))
    assert [b["subject"] for b in d["blocks"]] == ["Physics"]
    assert_inside(d)


def test_catchup_is_explicit_only_for_day_not_week_or_range(ui):
    row(3, 1, targets=(106,))
    html = day_button(ui)
    assert ids(single_day(html)) == [108] and "Add catch-up lesson" in html
    extra = ui.post("/api/pdf-plan/change", data=dict(token=token(html), day=3, approve=107)).text
    assert ids(single_day(extra)) == [108, 107]
    for scope in ("week", "range"):
        many = preview(ui, scope=scope, day=3, day_from=3, day_to=4, windows=WINDOWS)
        days = drafts[token(many)][1]
        assert len(days) == (7 if scope == "week" else 2)
        original = next(d for d in days if d["index"] == 3)
        assert "focus_day" not in original and ids(original) == [108, 107, 106]


@pytest.mark.parametrize(
    "spec",
    ["00:00-00:00", "24:00-00:00", "22:00-01:00", "12:30-18:45,18:30-00:00", "12:30-00:00,22:00-24:00"],
)
def test_midnight_alias_only_at_end_of_last_positive_range(spec):
    assert windows_for(WINDOWS) == windows_for("12:30-18:45,22:00-24:00")
    with pytest.raises(ValueError):
        windows_for(spec)


def test_day_review_choice_is_structured_reversible_and_retained(ui):
    row(3, 1, "مرور", "review", topic="Weekly revision", minutes=30)
    row(3, 2, "Physics", "practice", topic="مرور حرکت", minutes=20)
    row(3, 3, "جبرانی", "makeup", topic="Other make-up", minutes=25)
    with db.connect() as c:
        before = c.execute("SELECT * FROM schedule_rows ORDER BY id").fetchall()
    form = BeautifulSoup(ui.get("/planner").text, "html.parser").select_one(".schedule-form")
    assert form.select_one("input[name=include_review]:not([checked])")
    off = day_button(ui)
    d = single_day(off)
    assert d["reviews_excluded"] == 1 and not d["include_review"]
    assert "Weekly revision" not in off and "1 review slot" in off
    assert "مرور حرکت" in off and "Other make-up" in off
    assert pdf.totals(d)["practice"] == 45
    saved = accept(ui, off)
    assert single_day(ui.post(f"/api/pdf-plan/{saved}/repreview").text) == d
    on = preview(ui, scope="day", day=3, windows=WINDOWS, include_review="1")
    d = single_day(on)
    assert d["include_review"] and not d["reviews_excluded"]
    assert "Weekly revision" in on and pdf.totals(d)["practice"] == 75
    change = ui.post("/api/pdf-plan/change", data=dict(token=token(on), day=3, subject="Physics", move=-1))
    changed = single_day(change.text)
    assert changed["include_review"] and pdf.totals(changed)["practice"] == 75
    assert "Weekly revision" in preview(ui, scope="week", windows=WINDOWS)
    with db.connect() as c:
        assert c.execute("SELECT * FROM schedule_rows ORDER BY id").fetchall() == before
        assert not c.execute("SELECT 1 FROM practice_done").fetchone()
        assert c.execute("SELECT day_id FROM pdf_plans WHERE active=1").fetchone()[0] == saved


def test_review_only_day_stays_empty_unless_enabled(ui):
    row(3, 1, "مرور", "review", topic="Deferred revision", minutes=180)
    off = single_day(day_button(ui, "22:00-00:00"))
    assert not off["tasks"] and not off["blocks"] and not off["deferred"] and not off["subjects"]
    assert pdf.totals(off)["total"] == 0 and off["reviews_excluded"] == 1
    on = single_day(preview(ui, scope="day", day=3, windows="22:00-00:00", include_review="1"))
    assert on["deferred"][0]["minutes"] == 180 and not on["blocks"]
