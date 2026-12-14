"""Synthetic import/review/confirm flows. No live PDF, account or database."""

import json

import pytest
from bs4 import BeautifulSoup

from app import db
from app.api import import_routes, review_routes
from app.mapping.hints import previous_sections, topic_key
from app.pdf.extract import DayRow, TaskCell, WeekParse
from tests import test_pdf_schedule as helpers

lib = helpers.lib
ui = helpers.ui


def _upload(
    client, monkeypatch, title="حرکت خطی پارت ۲", subject="فیزیک", activity="ویدیو آموزشی", later=False
):
    task = TaskCell(1, subject, title, activity, start="10:00", end="10:30", raw="do not store raw cells")
    start, day, end = ("23", "24", "29") if later else ("16", "17", "22")
    wp = WeekParse([DayRow(1, f"1405/08/{day}", [task])], f"1405/08/{start}", f"1405/08/{end}", total_rows=1)
    monkeypatch.setattr(import_routes, "parse_pdf", lambda _: wp)
    res = client.post("/api/import/upload", files={"file": ("synthetic.pdf", b"%PDF synthetic")})
    assert res.status_code == 200
    view = BeautifulSoup(res.text, "html.parser")
    return view.select_one("[name=draft]")["value"], view


def _fix(client, token, videos):
    res = client.post(f"/api/review/{token}-1_1/fix", data={"video_ids": videos})
    assert res.status_code == 200 and "picked" in res.text


def _confirm(client, token):
    assert "saved" in client.post("/api/import/confirm", data={"draft": token}).text


def _manual(client, monkeypatch, videos="108", **kwargs):
    token, _ = _upload(client, monkeypatch, **kwargs)
    _fix(client, token, videos)
    _confirm(client, token)


def _last_resolution():
    with db.connect() as con:
        row = con.execute("SELECT resolution FROM schedule_rows ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row[0])


def test_hints_reopen_only_the_section_and_take_new_parts_after_explicit_review(ui, monkeypatch):
    _manual(ui, monkeypatch)
    saved = _last_resolution()
    assert "do not store raw cells" not in repr(saved) and "حرکت خطی" not in repr(saved)
    token, view = _upload(ui, monkeypatch, "حركت‌خطي پارت‌های ۳ تا ۴", later=True)
    hint = view.select_one(".rw-unresolved .section-hint")
    assert "1405/08/16" in hint.text and "فیزیک" in hint.text and "حرکت" in hint.text
    uri = hint.select_one("button")["hx-get"]
    assert token in uri
    pane = BeautifulSoup(ui.get(uri).text, "html.parser")
    assert [o["value"] for o in pane.select("option[selected]")] == ["140", "1"]
    assert len(pane.select(".pvc")) == 6 and not pane.select(".pvc[checked]")
    state = review_routes.take(f"{token}-1_1")
    assert state["kind"] == "unresolved" and state["videos"] == []
    assert "Resolve" in ui.post(f"/api/review/{token}-1_1/watched").text
    assert _last_resolution() == saved
    _fix(ui, token, "107,106")
    assert _last_resolution() == saved
    _confirm(ui, token)
    assert [v["id"] for v in _last_resolution()["videos"]] == [107, 106]
    assert ui.get(uri).status_code == 410
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM videos WHERE status='watched'").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM section_map").fetchone()[0] == 0
        assert not con.execute("SELECT 1 FROM settings WHERE key LIKE '%hint%'").fetchone()


def test_opening_hint_and_saving_without_a_manual_pick_keeps_row_unresolved(ui, monkeypatch):
    _manual(ui, monkeypatch)
    token, view = _upload(ui, monkeypatch)
    assert ui.get(view.select_one(".section-hint button")["hx-get"]).status_code == 200
    _confirm(ui, token)
    assert _last_resolution()["videos"] == []
    with db.connect() as con:
        assert (
            con.execute("SELECT row_type FROM schedule_rows ORDER BY id DESC LIMIT 1").fetchone()[0]
            == "unresolved"
        )


@pytest.mark.parametrize("action", ["cancel", "practice", "ignore"])
def test_draft_other_tab_or_nonvideo_cannot_teach(ui, monkeypatch, action):
    token, _ = _upload(ui, monkeypatch)
    _fix(ui, token, "108")
    assert not _upload(ui, monkeypatch)[1].select(".section-hint")
    if action == "cancel":
        ui.post("/api/import/cancel", data={"draft": token})
    else:
        ui.post(f"/api/review/{token}-1_1/{action}")
        _confirm(ui, token)
    assert not _upload(ui, monkeypatch)[1].select(".section-hint")


def test_deterministic_video_and_practice_stay_unchanged(ui, monkeypatch):
    _manual(ui, monkeypatch, title="حرکت پارت ۱", videos="108")
    token, view = _upload(ui, monkeypatch, "حرکت پارت ۳")
    assert view.select_one(".rw-video") and not view.select(".section-hint")
    assert review_routes.take(f"{token}-1_1")["videos"][0]["id"] == 107
    _, practice = _upload(ui, monkeypatch, "حرکت", activity="حل تمرین")
    assert practice.select(".rw-practice") and not practice.select(".section-hint")
    # Same topic without a part is unresolved; now the previous manual choice can be shown.
    assert _upload(ui, monkeypatch, "حرکت")[1].select(".section-hint")


def test_conflicting_manual_choices_suppress_even_open_hint(ui, monkeypatch):
    _manual(ui, monkeypatch)
    _manual(ui, monkeypatch, videos="107")
    _, view = _upload(ui, monkeypatch)
    uri = view.select_one(".section-hint button")["hx-get"]
    with db.connect() as con:
        con.execute("INSERT INTO sections(id,course_id,title,position) VALUES(2,140,'Second',2)")
        con.execute("INSERT INTO videos(id,course_id,section_id,position,title) VALUES(121,140,2,1,'Intro')")
    _manual(ui, monkeypatch, videos="121")
    assert not _upload(ui, monkeypatch)[1].select(".section-hint")
    assert "suggestion changed" in ui.get(uri).text


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE videos SET removed=1 WHERE id=108",
        "UPDATE videos SET position=12 WHERE id=108",
        "UPDATE sections SET title='New chapter' WHERE id=1",
        "UPDATE sections SET year='یازدهم' WHERE id=1",
        "UPDATE schedule_rows SET resolution='manual fix: malformed'",
        "UPDATE schedule_rows SET resolution='{}'",
        "INSERT INTO subject_course_map(subject,course_id) VALUES('Physics',2)",
    ],
)
def test_stale_or_invalid_history_never_becomes_a_hint(ui, monkeypatch, change):
    _manual(ui, monkeypatch, videos="108,107")
    _, view = _upload(ui, monkeypatch)
    uri = view.select_one(".section-hint button")["hx-get"]
    with db.connect() as con:
        con.execute(change)
    assert "suggestion changed" in ui.get(uri).text
    assert not _upload(ui, monkeypatch)[1].select(".section-hint")


def test_historical_manual_review_works_without_new_metadata(ui, monkeypatch):
    _manual(ui, monkeypatch)
    old = _last_resolution()
    old.pop("pdf_subject")
    old["videos"][0].pop("section")
    old["videos"][0].pop("year")
    with db.connect() as con:
        con.execute("UPDATE schedule_rows SET resolution=?", (json.dumps(old),))
    assert _upload(ui, monkeypatch)[1].select(".section-hint")
    assert not _upload(ui, monkeypatch, subject="شیمی")[1].select(".section-hint")


def test_year_chapter_and_lesson_numbers_not_treated_as_parts(ui, monkeypatch):
    with db.connect() as con:
        con.execute("UPDATE sections SET year='یازدهم' WHERE id=1")
    _manual(ui, monkeypatch, title="سال ۱۱ فصل ۳ پارت ۲")
    assert _upload(ui, monkeypatch, "سال یازدهم فصل۳ پارت ۴")[1].select(".section-hint")
    for title in ("سال ۱۰ فصل ۳ پارت ۲", "سال ۱۱ فصل ۴ پارت ۲", "فصل ۳ پارت ۲"):
        assert not _upload(ui, monkeypatch, title)[1].select(".section-hint")
    _manual(ui, monkeypatch, title="سال دهم فصل ۲")
    assert not _upload(ui, monkeypatch, "سال دهم فصل ۲")[1].select(".section-hint")
    assert topic_key("فارسی", "درس ۴") != topic_key("فارسی", "درس ۵")


def test_explicit_alternative_does_not_bleed_into_different_pdf_subject(ui, monkeypatch):
    with db.connect() as con:
        con.execute("INSERT INTO courses(id,title) VALUES(249,'Alternative')")
        con.execute("INSERT INTO sections(id,course_id,title,position) VALUES(8,249,'Chapter',1)")
        con.execute("INSERT INTO videos(id,course_id,section_id,position,title) VALUES(808,249,8,1,'Intro')")
    _manual(ui, monkeypatch, title="توابع", subject="حسابان", videos="808")
    _, view = _upload(ui, monkeypatch, "توابع", subject="حسابان")
    uri = view.select_one(".section-hint button")["hx-get"]
    pane = BeautifulSoup(ui.get(uri).text, "html.parser")
    assert [o["value"] for o in pane.select("option[selected]")] == ["249", "8"]
    assert not _upload(ui, monkeypatch, "توابع", subject="ریاضی")[1].select(".section-hint")


def test_no_fuzzy_match_for_bare_part_missing_subject_or_broken_expression():
    for title in ("", "پارت ۱", "سایت سکو", "سال ۱۱", "حرکت پارت ۴ تا", "حرکت پارت ۳ تا ۱", "۹"):
        assert topic_key("فیزیک", title) is None
    assert topic_key("", "حرکت") is None
    assert previous_sections([None]) == {}


def test_no_manual_signal_from_auto_match_or_confirming_an_unknown_subject(ui, monkeypatch):
    matched, _ = _upload(ui, monkeypatch, "حرکت پارت ۱")
    _confirm(ui, matched)
    assert not _upload(ui, monkeypatch, "حرکت")[1].select(".section-hint")
    _manual(ui, monkeypatch, subject="")
    assert not _upload(ui, monkeypatch)[1].select(".section-hint")


def test_legacy_ambiguous_subject_is_not_assumed(ui, monkeypatch):
    with db.connect() as con:
        con.execute("INSERT INTO courses(id,title) VALUES(142,'Calculus')")
        con.execute("INSERT INTO sections(id,course_id,title,position) VALUES(8,142,'Chapter',1)")
        con.execute("INSERT INTO videos(id,course_id,section_id,position,title) VALUES(808,142,8,1,'Intro')")
    _manual(ui, monkeypatch, title="توابع", subject="حسابان", videos="808")
    saved = _last_resolution()
    saved.pop("pdf_subject")
    with db.connect() as con:
        con.execute("UPDATE schedule_rows SET resolution=?", (json.dumps(saved),))
    for subject in ("حسابان", "ریاضی"):
        assert not _upload(ui, monkeypatch, "توابع", subject=subject)[1].select(".section-hint")
