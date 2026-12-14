"""Synthetic clocks, RTL geometry and incomplete mapping checks; no private data."""

from types import SimpleNamespace

import pytest

from app.mapping import resolve
from app.pdf import extract


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        ("8:05", "9:15", 70),
        ("09:40", "10:00", 20),
        ("23:40", "24:00", 20),
        ("08:60", "12:00", None),
        ("09:00", "09:00", None),
        ("19:00", "08:00", None),
        ("x", "09:00", None),
    ],
)
def test_valid_slot_minutes_only(start, end, expected):
    assert extract.TaskCell(1, start=start, end=end).slot_minutes == expected


def test_clock_orphans_are_never_invented():
    assert extract.TaskCell(1, times_loose=[(11, 30)]).slot_minutes is None
    assert extract.TaskCell(1, times_loose=[(11, 30), (10, 30)]).slot_minutes == 60
    assert extract.TaskCell(1, times_loose=[(11, 30), (10, 30), (11, 45)]).slot_minutes is None


def test_excel_right_to_left_and_straddling_clock(monkeypatch):
    def word(left, right, text, top):
        return dict(x0=left, x1=right, top=top, text=text)

    words = [
        word(800, 817, "فیزیک"[::-1], 110),
        word(777, 796, "9:15", 150),
        word(812, 831, "8:05", 150),
        word(730, 751, "شیمی"[::-1], 110),
        word(707, 726, "10:15", 150),
        word(746, 772, "9:30", 150),
    ]
    edges = [dict(orientation="h", x0=77, x1=961, top=100 + 60 * i) for i in range(8)]
    page = SimpleNamespace(edges=edges, extract_words=lambda **kw: words)
    from contextlib import nullcontext

    monkeypatch.setattr(extract.pdfplumber, "open", lambda _: nullcontext(SimpleNamespace(pages=[page])))
    cells = extract.parse_pdf("synthetic").days[0].tasks
    assert [(c.part, c.subject, c.slot_minutes) for c in cells] == [(1, "فیزیک", 70), (2, "شیمی", 45)]


def test_timed_revision_makeup_and_empty_label_are_distinct():
    for subj, kind in (("مرور", "review"), ("جبرانی", "makeup")):
        timed = extract.TaskCell(1, subject=subj, start="11:00", end="11:40")
        assert resolve.resolve_row(timed).kind == kind
        assert resolve.resolve_row(extract.TaskCell(1, subject=subj)).kind == "skip"


def test_partial_or_ambiguous_mapping_is_not_auto_accepted(monkeypatch):
    monkeypatch.setattr(resolve, "_section_by_year_chapter", lambda *_: {"id": 1})
    monkeypatch.setattr(resolve, "_section_videos", lambda *_: [resolve.VideoRef(1, "a", 20, 1)])
    partial = resolve.resolve_row(extract.TaskCell(1, subject="فیزیک", topic="سال 12 فصل 1 پارت 1 و 2"))
    assert partial.kind == "unresolved" and "beyond section" in partial.reason
    monkeypatch.setattr(resolve, "_sections", lambda _: [{"title": "keyword A"}, {"title": "keyword B"}])
    assert resolve._section_by_topic(140, "keyword") is None
