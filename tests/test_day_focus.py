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
    # One legitimate PDF row maps to a whole course: 2,443 minutes of instruction.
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
    row(3, 2, kind="practice", topic="Independent exercises", minutes=15)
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


def test_day_preview_uses_confirmed_lesson_and_offers_only_optional_ahead_work(ui):
    row(3, 1, targets=(106,))
    html = day_button(ui)
    day = single_day(html)
    assert ids(day) == [106]
    assert [offer["video"] for offer in day["offers"]] == [105]
    assert day["offers"][0]["minutes"] == 30
    assert "Beyond the PDF target" in html and "30 min instruction" in html
    assert not single_day(day_button(ui, "10:00-11:00"))["offers"]
    assert not [t for t in day["tasks"] if t["kind"] == "practice"]
    denied = ui.post("/api/pdf-plan/change", data=dict(token=token(html), day=3, approve=107))
    assert "Generate a fresh extra-lesson offer." in denied.text
    extra = ui.post("/api/pdf-plan/change", data=dict(token=token(html), day=3, approve=105))
    extra_day = single_day(extra.text)
    assert ids(extra_day) == [106, 105]
    assert [t["role"] for t in extra_day["tasks"]] == ["Required", "Approved extra"]
    assert all(t["kind"] == "video" for t in extra_day["tasks"])
    for scope in ("week", "range"):
        many = preview(ui, scope=scope, day=3, day_from=3, day_to=4, windows=WINDOWS)
        days = drafts[token(many)][1]
        assert len(days) == (7 if scope == "week" else 2)
        original = next(d for d in days if d["index"] == 3)
        assert "focus_day" not in original and ids(original) == [108, 107, 106]
        assert any(t["kind"] == "practice" for t in original["tasks"])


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


def instruction_without_practice():
    """A synthetic Persian-labeled PDF instruction cell with two lessons and zero tests."""
    with db.connect() as c:
        c.execute("INSERT INTO courses(id,title) VALUES(137,'English')")
        c.execute("INSERT INTO sections(id,course_id,title,position) VALUES(2,137,'Lessons',1)")
        c.executemany(
            "INSERT INTO videos(id,course_id,section_id,position,title,minutes,status,note) "
            "VALUES(?,137,2,?,?,?,'unwatched','')",
            [(201, 1, "English synthetic part 1", 25), (202, 2, "English synthetic part 2", 35)],
        )
    video = row(3, 1, "English", targets=(201, 202), topic="درس نمونه", tests=0)
    practice = row(
        3, 2, "Physics", "practice", topic="حل تمرین حرکت", minutes=35, source="Synthetic exercises", tests=4
    )
    with db.connect() as c:
        c.execute("UPDATE schedule_rows SET activity='ویدیو آموزشی' WHERE id=?", (video,))
        c.execute("UPDATE schedule_rows SET activity='حل تمرین' WHERE id=?", (practice,))
    return video, practice


def test_day_preview_creates_practice_only_for_explicit_pdf_rows(ui):
    video_row, practice_row = instruction_without_practice()
    db.set_setting("test_min_default", "75")
    with db.connect() as c:
        before = c.execute("SELECT * FROM schedule_rows ORDER BY id").fetchall()

    html = day_button(ui)
    day = single_day(html)
    assert ids(day) == [201, 202]
    assert [(t["row"], t["minutes"]) for t in day["tasks"] if t["kind"] == "practice"] == [(practice_row, 35)]
    assert pdf.totals(day)["practice"] == 35
    assert not [b for b in day["blocks"] if b["subject"] == "English" and b["kind"] == "practice"]
    assert "Default practice setting" not in html and "4 exercises" in html

    db.set_setting("practice_policy_English", '{"minutes":20,"override":true}')
    db.set_setting("practice_policy_Physics", '{"minutes":42,"override":true}')
    html = day_button(ui)
    day = single_day(html)
    (practice,) = [t for t in day["tasks"] if t["kind"] == "practice"]
    assert practice["row"] == practice_row and practice["minutes"] == 42 and "Subject override" in html
    assert not day["deferred"]

    # A shorter day still keeps the real exercise under deferred work.
    short = single_day(day_button(ui, "10:00-11:15"))
    assert [b["kind"] for b in short["deferred"]] == ["practice"]

    # Week plans retain the older per-video planning policy.
    legacy = pdf.generate(1, [3], windows_for(WINDOWS))[0]
    assert sum(t["row"] == video_row and t["kind"] == "practice" for t in legacy["tasks"]) == 2
    with db.connect() as c:
        assert c.execute("SELECT * FROM schedule_rows ORDER BY id").fetchall() == before
        assert not c.execute("SELECT 1 FROM practice_done").fetchone()


def test_day_preview_keeps_one_explicit_practice_pair_and_progress(ui):
    row(3, 1, targets=(108,), topic="درس نمونه")
    exercise = row(3, 2, kind="practice", topic="درس نمونه", minutes=25)
    html = day_button(ui)
    day = single_day(html)
    (practice,) = [t for t in day["tasks"] if t["kind"] == "practice"]
    assert practice["row"] == exercise and practice["minutes"] == 25
    assert practice["key"].endswith("@108")
    assert practice["can_adjust"]
    day_id = accept(ui, html)
    accepted.record(day_id, set(_block_ids(day_id, "video") + _block_ids(day_id, "practice")))
    refreshed = single_day(ui.post(f"/api/pdf-plan/{day_id}/repreview").text)
    assert [t["status"] for t in refreshed["tasks"]] == ["Fulfilled", "Completed"]
    assert not refreshed["blocks"] and not refreshed["deferred"]


def synthetic_grade_course():
    """Interleave three grades in one synthetic Physics course and add another teacher."""
    from app.planner import progress

    names = {10: "دهم", 11: "یازدهم", 12: "دوازدهم"}
    chapters = {1: "Introductory motion", 2: "Forces", 3: "Waves", 4: "Further work"}
    with db.connect() as c:
        c.execute("INSERT INTO courses(id,title) VALUES(141,'Another Physics course')")
        c.execute(
            "INSERT INTO sections(id,course_id,title,position,year) VALUES(51,141,'Another course',1,'دوازدهم')"
        )
        c.execute(
            "INSERT INTO videos(id,course_id,section_id,position,title,minutes) VALUES(900,141,51,1,'Another teacher',30)"
        )
        for chapter in chapters:
            for grade, year in names.items():
                section = grade * 100 + chapter
                c.execute(
                    "INSERT INTO sections(id,course_id,title,position,year) VALUES(?,140,?,?,?)",
                    # Grade 11 demonstrates the shared exact-parentheses fallback.
                    (
                        section,
                        f"{chapters[chapter]} ( {year} )",
                        10 * chapter + grade,
                        None if grade == 11 else year,
                    ),
                )
                for part in range(1, 3 if chapter in (2, 3) else 2):
                    c.execute(
                        "INSERT INTO videos(id,course_id,section_id,position,title,minutes,status) "
                        "VALUES(?,140,?,?,?,60,?)",
                        (
                            grade * 100 + chapter * 10 + part,
                            section,
                            part,
                            f"Grade {grade} synthetic {chapters[chapter]} part {part}",
                            "watched" if grade > 10 and chapter == 1 else "unwatched",
                        ),
                    )
        progress.write(c, 1221, 60, 24 * 60 + 10, 24)
        progress.write(c, 1121, 60, 13 * 60 + 15, 13)


@pytest.mark.parametrize(
    ("grade", "parts", "start"),
    [(10, [1011, 1021], 0), (11, [1121, 1122], 13 * 60 + 15), (12, [1221, 1222], 24 * 60 + 10)],
)
def test_day_preview_resumes_correct_grade_to_pdf_target(ui, monkeypatch, grade, parts, start):
    monkeypatch.setattr(pdf, "today", lambda: TUESDAY)
    synthetic_grade_course()
    row(2, 1, "Physics", "practice", topic="Yesterday's optional review", minutes=90)
    row(3, 1, "Physics", targets=(grade * 100 + 31, grade * 100 + 32), topic=f"سال {grade} فصل 3", tests=0)
    row(4, 1, "Physics", targets=(grade * 100 + 41,), topic=f"سال {grade} فصل 4")
    before = db.get_setting(f"vwatch_content_{parts[0]}")
    html = day_button(ui)
    day = single_day(html)
    assert ids(day) == parts
    assert [t["target"] for t in day["tasks"]] == [grade * 100 + 31, grade * 100 + 32]
    assert all(t["kind"] == "video" for t in day["tasks"])
    assert day["watch"][str(parts[0])]["start"] == start
    assert day["tasks"][0]["minutes"] == (60 * 60 - start + 59) // 60
    assert f"Continue from your progress (Grade {grade})" in html
    assert "PDF target: Chapter 3" in html
    assert "Another teacher" not in html and "Yesterday's optional review" not in html
    assert not day["offers"]
    assert_inside(day)
    saved = accept(ui, html)
    assert db.get_setting(f"vwatch_content_{parts[0]}") == before
    assert ids(single_day(ui.post(f"/api/pdf-plan/{saved}/repreview").text)) == parts


def test_day_preview_does_not_infer_across_mixed_or_conflicting_grades(ui):
    synthetic_grade_course()
    row(3, 1, targets=(1131, 1231), topic="Mixed verified picks")
    row(3, 2, targets=(1232,), topic="سال ۱۱ فصل ۳")
    d = single_day(day_button(ui))
    assert not d["blocks"] and not d["offers"]
    assert [t["status"] for t in d["tasks"]] == ["Unresolved", "Unresolved"]
    assert "PDF grade does not match" in d["tasks"][1]["reason"]


def test_day_preview_untagged_does_not_pull_another_section(ui):
    with db.connect() as c:
        c.execute(
            "INSERT INTO sections(id,course_id,title,position) VALUES(52,140,'Untagged track',2),(53,140,'Another untagged track',3)"
        )
        c.execute(
            "INSERT INTO videos(id,course_id,section_id,position,title,minutes) VALUES"
            "(501,140,52,1,'Confirmed ungraded',30),(502,140,53,1,'Other unknown section',30)"
        )
    row(3, 1, targets=(501,), topic="Undefined grade")
    day = single_day(day_button(ui))
    assert ids(day) == [501] and not day["offers"]
