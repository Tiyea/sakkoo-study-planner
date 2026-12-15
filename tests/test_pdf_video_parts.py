"""Public-safe regressions for PDF Planner's part picker and exact player links."""

import json

import pytest
from bs4 import BeautifulSoup

from app import db
from app.planner import accepted, progress
from app.sakkoo.client import video_player_url
from tests import test_pdf_schedule as fixtures
from tests.test_day_focus import day_button, single_day
from tests.test_pdf_schedule import _block_ids, accept, ids, row, token

lib = fixtures.lib
ui = fixtures.ui


def play_pick_catalog():
    with db.connect() as c:
        c.execute(
            "INSERT INTO courses(id,title,synced_at) VALUES(137,'Synthetic English','synthetic'),"
            "(139,'Unsynced',NULL)"
        )
        c.execute(
            "INSERT INTO sections(id,course_id,title,position,year) VALUES"
            "(11,137,'One same lesson',1,'دوازدهم'),"
            "(12,137,'Other grade',2,'یازدهم'),"
            "(13,137,'Other chapter same grade',3,'دوازدهم'),"
            "(14,139,'Unsynced section',1,NULL)"
        )
        c.execute(
            "INSERT INTO videos(id,course_id,section_id,position,title,minutes,removed,status) VALUES"
            "(301,137,11,1,'English original',30,0,'unwatched'),"
            "(303,137,11,2,'English alternate',35,0,'unwatched'),"
            "(305,137,11,3,'English long alternate',180,0,'unwatched'),"
            "(307,137,11,4,'English no duration',NULL,0,'unwatched'),"
            "(309,137,11,5,'English removed',30,1,'unwatched'),"
            "(311,137,11,6,'English skipped',30,0,'skipped'),"
            "(321,137,12,1,'English different grade',30,0,'unwatched'),"
            "(331,137,13,1,'English different chapter',30,0,'unwatched'),"
            "(341,139,14,1,'Local video without link',25,0,'unwatched')"
        )
        progress.write(c, 303, 35, 12 * 60 + 15, 12)


def part_form(html):
    return BeautifulSoup(html, "html.parser").select_one("details.video-part form")


def pick(ui, html, value, key=None, day=3):
    key = key if key is not None else part_form(html).select_one("input[name=part_key]")["value"]
    return ui.post(
        "/api/pdf-plan/change", data=dict(token=token(html), day=day, part_key=key, part_video=value)
    ).text


def get_play_links(html, scope="#pdf-preview"):
    # Preview responses are fragments; an accepted plan is part of the full page.
    soup = BeautifulSoup(html, "html.parser")
    return [a["href"] for a in soup.select(f"{scope} .pdf-timeline a.spot".strip())]


def test_choose_another_part_and_open_exact_sakkoo_page_in_preview_and_saved_plan(ui):
    play_pick_catalog()
    row(3, 1, "English", targets=(301,), topic="سال 12 فصل 1")
    row(3, 2, "Physics", "practice", topic="Explicit required practice", minutes=25)
    html = day_button(ui)
    assert ids(single_day(html)) == [301]
    assert get_play_links(html, "") == [video_player_url(301)]
    form = part_form(html)
    assert not form.find_parent("form")
    assert [int(o["value"]) for o in form.select("select option")] == [0, 301, 303, 305]
    assert form.select_one("option[selected]")["value"] == "0"

    changed = pick(ui, html, 303)
    day = single_day(changed)
    assert ids(day) == [303] and day["watch"]["303"]["start"] == 735
    assert day["baseline"]["303"][0] == "unwatched"
    assert get_play_links(changed, "") == [video_player_url(303)]
    assert "Explicit required practice" in changed and "Part chosen for this preview" in changed
    assert part_form(changed).select_one("option[selected]")["value"] == "303"
    soup = BeautifulSoup(changed, "html.parser")
    a = soup.select_one(".pdf-timeline a.spot")
    assert a["target"] == "_blank" and set(a["rel"]) == {"noopener", "noreferrer"}
    assert "English alternate" in a["aria-label"]
    with db.connect() as c:
        assert not c.execute("SELECT id FROM plan_days").fetchone()
        assert c.execute("SELECT status FROM videos WHERE id=303").fetchone()[0] == "unwatched"
        assert not c.execute("SELECT 1 FROM practice_done").fetchone()
    assert db.get_setting("vwatch_content_303") == json.dumps([35, 735])
    assert "Preview expired" in ui.post("/api/pdf-plan/accept", data=dict(token=token(html))).text

    saved = accept(ui, changed)
    assert get_play_links(ui.get("/planner").text, "#accepted-3") == [video_player_url(303)]
    assert ids(single_day(ui.post(f"/api/pdf-plan/{saved}/repreview").text)) == [303]
    accepted.record(saved, set(_block_ids(saved, "video")))
    with db.connect() as c:
        statuses = dict(c.execute("SELECT id,status FROM videos WHERE id IN (301,303)"))
        assert statuses == {301: "unwatched", 303: "watched"}
    fresh_html = ui.post(f"/api/pdf-plan/{saved}/repreview").text
    fresh = single_day(fresh_html)
    assert fresh["tasks"][0]["status"] == "Fulfilled" and not ids(fresh)
    # Reaccepting completed work must not discard the manual substitution proof.
    new_plan = accept(ui, fresh_html)
    again = single_day(ui.post(f"/api/pdf-plan/{new_plan}/repreview").text)
    assert again["tasks"][0]["status"] == "Fulfilled" and not ids(again)


def test_select_long_part_can_be_reset_from_deferred_work(ui):
    play_pick_catalog()
    row(3, 1, "English", targets=(301,), topic="سال 12 فصل 1")
    html = day_button(ui, "10:00-11:00")
    changed = pick(ui, html, 305)
    d = single_day(changed)
    assert d["deferred"] and not d["blocks"]
    form = part_form(changed)
    assert form.find_parent("details", class_="deferred-work") and not form.find_parent("form")
    assert form.select_one("option[selected]")["value"] == "305"
    reset = pick(ui, changed, 0)
    assert ids(single_day(reset)) == [301] and "part_choices" not in single_day(reset)
    assert get_play_links(reset, "") == [video_player_url(301)]
    assert part_form(reset).select_one("option[selected]")["value"] == "0"


def test_reject_other_grade_other_chapter_and_unsynced_links(ui):
    play_pick_catalog()
    row(3, 1, "English", targets=(301,), topic="سال 12 فصل 1")
    row(3, 2, "Other", targets=(341,), topic="No connected catalogue")
    html = day_button(ui)
    assert get_play_links(html, "") == [video_player_url(301)]
    for forged in (307, 309, 311, 321, 331, 341, 999999):
        assert "Choose an available part of the same lesson" in pick(ui, html, forged)
    assert "Choose one change" in pick(ui, html, 303, day=4)

    with db.connect() as c:
        c.execute("UPDATE videos SET minutes=45 WHERE id=301")
    assert "Review a fresh preview" in pick(ui, html, 303)


def test_multiple_slots_keep_independent_selections_and_no_duplicates(ui):
    play_pick_catalog()
    with db.connect() as c:
        c.execute(
            "INSERT INTO videos(id,course_id,section_id,position,title,minutes) VALUES"
            "(306,137,11,7,'English another unused part',25)"
        )
    row(3, 1, "English", targets=(301, 303), topic="سال 12 فصل 1")
    html = day_button(ui)
    first, second = single_day(html)["tasks"]
    assert ids(single_day(html)) == [301, 303]
    assert "Choose an available part of the same lesson" in pick(ui, html, 303, first["key"])
    changed = pick(ui, html, 305, first["key"])
    regenerated = single_day(changed)
    assert [t["video"] for t in regenerated["tasks"] if t["kind"] == "video"] == [305, 303]
    # The long chosen lesson is split, but still one assignment.
    assert ids(regenerated) == [305, 305, 303]
    assert "Choose an available part of the same lesson" in pick(ui, changed, 305, second["key"])
    assert len(single_day(changed)["part_choices"]) == 1
    second_picker = BeautifulSoup(changed, "html.parser").select("details.video-part form")[1]
    assert [int(o["value"]) for o in second_picker.select("option")] == [0, 303, 306]
    denied = ui.post(
        "/api/pdf-plan/change", data=dict(token=token(changed), day=3, part_key=second["key"], part_video=301)
    )
    assert denied.headers["HX-Retarget"] == "#part-choice-error-3"
    both = pick(ui, changed, 306, second["key"])
    assert single_day(both)["part_choices"] == {first["key"]: 305, second["key"]: 306}
    reset = pick(ui, both, 0, second["key"])
    assert ids(single_day(reset)) == [305, 305, 303]
    assert single_day(reset)["part_choices"] == {first["key"]: 305}


@pytest.mark.parametrize("bad", [0, -1, "1", "https://example.com/", True])
def test_player_route_does_not_accept_untrusted_ids(bad):
    with pytest.raises(ValueError):
        video_player_url(bad)
