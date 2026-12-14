"""Regressions for explicit section parts, field boundaries and overnight PDF slots."""

import pytest

from app.mapping import resolve
from app.pdf import extract


@pytest.fixture
def videos(monkeypatch):
    section = dict(id=1, title="حرکت", year="دوازدهم")
    monkeypatch.setattr(resolve, "_sections", lambda _: [section])
    refs = [resolve.VideoRef(100 + p, f"Session {p}", 30, p) for p in range(1, 13)]
    monkeypatch.setattr(resolve, "_section_videos", lambda *_: refs)
    return refs


@pytest.mark.parametrize("prefix", ["حرکت", "سال ۱۲ فصل ۱", "سال دوازدهم فصل ۱"])
@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        ("پارت ۲، ۳ و ۴", [2, 3, 4]),
        ("پارت ۲ تا ۴", [2, 3, 4]),
        ("پارت ۲ و پارت ۳", [2, 3]),
        ("پارت‌های ٢-٤، و ۱۰و۱۲", [2, 3, 4, 10, 12]),
        ("پارت۹و۱۰", [9, 10]),
        ("پارت ۲ تا پارت ۴، ۴ و ۵", [2, 3, 4, 5]),
    ],
)
def test_explicit_part_lists_are_complete(videos, prefix, suffix, expected):
    row = resolve.resolve_row(extract.TaskCell(1, subject="فیزیک", topic=f"{prefix} {suffix}"))
    assert row.kind == "video"
    assert [v.position for v in row.videos] == expected


@pytest.mark.parametrize("prefix", ["حرکت", "سال ۱۲ فصل ۱"])
@pytest.mark.parametrize(
    "suffix",
    [
        "پارت",
        "پارت ۲،",
        "پارت ۲ و ؟",
        "پارت ۲ ۰",
        "پارت ۳–۲",
        "پارت ۲ تا ۹۹۹۹",
        "پارت ۰",
        "پارت ۲ و ۱۳",
        "پارت *",
    ],
)
def test_incomplete_or_invalid_parts_never_fall_back(videos, prefix, suffix):
    row = resolve.resolve_row(extract.TaskCell(1, subject="فیزیک", topic=f"{prefix} {suffix}"))
    assert row.kind == "unresolved"
    assert not row.videos and "part" in row.reason


def test_only_explicitly_absent_parts_leave_whole_chapter(videos):
    row = resolve.resolve_row(extract.TaskCell(1, subject="فیزیک", topic="سال12فصل1"))
    assert row.kind == "video" and row.videos == videos
    missing = resolve.resolve_row(extract.TaskCell(1, subject="فیزیک", topic="سال۱۲ فصل۱ ۲ و ۳"))
    assert missing.kind == "unresolved" and not missing.videos


@pytest.mark.parametrize("count", ["۲۰", "۲"])
def test_count_after_activity_stays_separate(count):
    cell = extract.TaskCell(1)
    extract._classify_lines(cell, ["فیزیک", "حرکت پارت ۲و۳", "حل تمرین", "کتاب تست", count, "۰۹:۳۰ ۱۰:۳۰"])
    assert cell.topic == "حرکت پارت 2و3" and cell.slot_minutes == 60
    assert cell.tests == int(count)


def test_adjacent_count_needs_more_than_one_digit_to_be_definitive():
    cell = extract.TaskCell(1)
    extract._classify_lines(cell, ["فیزیک", "حرکت پارت ۲و۳", "۲۰"])
    assert cell.topic == "حرکت پارت 2و3" and cell.tests == 20


def test_adjacent_wrapped_part_digit_is_preserved(videos):
    cell = extract.TaskCell(1)
    extract._classify_lines(
        cell, ["فیزیک", "سال ۱۲ فصل ۱ پارت۹و۱", "۰", "ویدیو آموزشی", "سایت سکو", "۲۰", "10:30 11:30"]
    )
    row = resolve.resolve_row(cell)
    assert [v.position for v in row.videos] == [9, 10]
    assert cell.tests == 20 and cell.slot_minutes == 60


@pytest.mark.parametrize("clock_line", ["۰۰:۳۰ ۲۳:۳۰", "۲۳:۳۰ ۰۰:۳۰"])
def test_midnight_cell_takes_one_hour_not_twenty_three(clock_line):
    cell = extract.TaskCell(1)
    extract._classify_lines(cell, [clock_line])
    assert (cell.start, cell.end, cell.slot_minutes) == ("23:30", "00:30", 60)


def test_overnight_orphan_clock_pair_and_boundaries():
    clipped = extract.TaskCell(1, times_loose=[(0, 30), (23, 30)])
    assert clipped.slot_minutes == 60
    assert extract.TaskCell(1, start="23:20", end="00:15").slot_minutes == 55
    assert extract.TaskCell(1, start="19:00", end="08:00").slot_minutes is None
    assert extract.TaskCell(1, start="23:40", end="24:00").slot_minutes == 20
