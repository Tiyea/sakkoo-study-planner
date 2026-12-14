"""Absolute player positions, separate from calendar and block-completion credits."""

import json

import pytest
from bs4 import BeautifulSoup

from app import db
from app.planner import accepted, progress
from tests import test_pdf_schedule as helpers
from tests.test_pdf_schedule import _block_ids, accept, generate, lib, preview, row, token  # noqa: F401

ui = helpers.ui


def start(ui, length=45):
    row(1, 1, targets=(108,))
    with db.connect() as c:
        c.execute("UPDATE videos SET minutes=? WHERE id=108", (length,))
    proposed = preview(ui, windows="10:00-17:00")
    assert not BeautifulSoup(proposed, "html.parser").select(".bookmark")
    return accept(ui, proposed)


def save(ui, day, value, previous=0, video=108):
    return ui.post(
        f"/api/pdf-plan/{day}/position", data={"position": value, "expected": previous, "video_id": video}
    )


def snapshot():
    with db.connect() as c:
        return {
            name: [tuple(r) for r in c.execute(f"SELECT * FROM {name} ORDER BY rowid")]
            for name in ("settings", "videos", "practice_done", "pdf_plans", "plan_blocks", "gcal_events")
        }


def test_pausing_is_absolute_idempotent_and_invalidates_old_preview(ui):
    day = start(ui)
    stale = preview(ui)
    baseline = snapshot()
    page = BeautifulSoup(ui.get("/planner").text, "html.parser")
    assert len(page.select(".bookmark")) == 1
    assert page.select_one("input[name=observed]")["value"] == "108:0"
    assert page.select_one("input[name=expected]")["value"] == "0"
    res = save(ui, day, "۲۳:۱۵")
    assert res.headers["HX-Retarget"] == f"#bookmark-{day}-108"
    assert "23:15 / 45:00" in res.text and "22 min" in res.text
    assert json.loads(db.get_setting("vwatch_content_108")) == [45, 1395]
    assert db.get_setting("vwatched_108") == "0"
    after = snapshot()
    assert all(after[k] == baseline[k] for k in baseline if k != "settings")
    assert not any(key.startswith("done_block_") for key, _ in after["settings"])
    assert "fresh preview" in ui.post("/api/pdf-plan/accept", data={"token": token(stale)}).text
    assert "Progress changed" in save(ui, day, "23:15").text
    assert "Progress changed" in save(ui, day, "35:00").text
    assert "after 23:15" in save(ui, day, "22", 1395).text
    assert (
        "already saved"
        in ui.post("/api/pdf-plan/confirm-position", data={"video_id": 108, "minutes": 0}).text
    )
    assert (
        "progress or timing"
        in ui.post(
            f"/api/pdf-plan/{day}/done", data={"observed": "108:0", "block_ids": _block_ids(day, "video")[0]}
        ).text
    )
    assert snapshot() == after
    assert "Saved" in save(ui, day, "25", 1395).text
    assert json.loads(db.get_setting("vwatch_content_108")) == [45, 1500]


def test_course_speed_change_and_replacement_use_remaining_without_double_credit(ui):
    db.set_setting("extra_flat", "7")
    day = start(ui)
    save(ui, day, "23:00")
    db.set_setting("speed_default", "1.2")
    db.set_setting("speed_courses", '{"140":1.5}')
    html = ui.get("/planner").text
    assert "15 min</b> left at 1.5×" in html and "7 min extra" in html
    working = generate()[0]
    assert working["tasks"][0]["minutes"] == 22
    assert working["watch"]["108"] == {"duration": 45, "watch_min": 15, "start": 1380}
    newer = accept(ui, preview(ui))
    assert "replaced" in save(ui, day, "45:00", 1380).text
    assert "1 min" in save(ui, newer, "44:59", 1380).text
    assert generate()[0]["watch"]["108"]["watch_min"] == 1
    assert "Lesson complete" in save(ui, newer, "45:00", 2699).text
    assert json.loads(db.get_setting("vwatch_content_108")) == [45, 2700]
    assert generate()[0]["tasks"][0]["status"] == "Fulfilled"
    assert len(snapshot()["practice_done"]) == 0
    assert "duration changed" in save(ui, newer, "15").text
    assert not BeautifulSoup(ui.get("/planner").text, "html.parser").select(".bookmark")


def test_split_block_manual_tick_and_later_pause_never_rewind(ui):
    day = start(ui, 180)
    a, b = _block_ids(day, "video")
    assert "100:05" in save(ui, day, "1:40:05").text
    assert (
        "earlier parts"
        in ui.post(f"/api/pdf-plan/{day}/done", data={"block_ids": b, "observed": "108:6005"}).text
    )
    assert (
        "Completion saved"
        in ui.post(f"/api/pdf-plan/{day}/done", data={"block_ids": a, "observed": "108:6005"}).text
    )
    assert db.get_setting("vwatched_108") == "90"
    assert json.loads(db.get_setting("vwatch_content_108")) == [180, 6005]
    assert "Saved" in save(ui, day, "105:06", 6005).text
    assert db.get_setting("vwatched_108") == "90"
    assert generate()[0]["watch"]["108"]["start"] == 6306
    assert (
        "Completion saved"
        in ui.post(f"/api/pdf-plan/{day}/done", data={"block_ids": [a, b], "observed": "108:6306"}).text
    )
    assert json.loads(db.get_setting("vwatch_content_108")) == [180, 10800]
    assert db.get_setting("vwatched_108") == "180"


def test_replan_then_reset_does_not_confer_old_credits(ui):
    day = start(ui)
    save(ui, day, "23")
    replacement = accept(ui, preview(ui))
    db.clear_watch_credit(108)
    baseline = snapshot()
    assert "fresh preview" in save(ui, replacement, "24", 1380).text
    assert not BeautifulSoup(ui.get("/planner").text, "html.parser").select(".bookmark")
    with pytest.raises(ValueError, match="progress or timing"):
        accepted.record(replacement, set(_block_ids(replacement, "video")), {108: 0})
    assert snapshot() == baseline


@pytest.mark.parametrize(
    "value", ["", "0:00", "-1", "3:3", "0:60", "00:60:00", "46", "45:01", "23.5", "23m", "۱:۹۰"]
)
def test_invalid_or_past_end_has_no_side_effects(ui, value):
    day = start(ui)
    baseline = snapshot()
    res = save(ui, day, value)
    assert "Saved" not in res.text
    assert snapshot() == baseline


def test_wrong_video_legacy_or_changed_library_never_overwritten(ui):
    day = start(ui)
    baseline = snapshot()
    assert "duration changed" in save(ui, day, "1", video=107).text
    assert snapshot() == baseline
    db.set_setting("vwatched_108", "12")
    legacy = snapshot()
    assert "fresh preview" in save(ui, day, "1").text
    assert snapshot() == legacy
    assert "Saved" in ui.post("/api/pdf-plan/confirm-position", data={"video_id": 108, "minutes": 17}).text
    for sql in ("minutes=35", "status='skipped'", "removed=1"):
        with db.connect() as c:
            c.execute("UPDATE videos SET minutes=45,status='unwatched',removed=0 WHERE id=108")
            c.execute(f"UPDATE videos SET {sql} WHERE id=108")
        before = snapshot()
        assert "duration changed" in save(ui, day, "24", 1020).text
        assert snapshot() == before


def test_position_formats():
    assert progress.parse_position(" ۲۳ ") == 1380
    assert progress.parse_position("٢٣:٠٩") == 1389
    assert progress.parse_position("2:03:04") == 7384
    assert progress.parse_position("115:59") == 6959
