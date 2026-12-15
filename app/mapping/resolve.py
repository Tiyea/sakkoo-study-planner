"""Resolve PDF task-rows to library videos (SPEC §4-5, Phase 2).

A TaskCell (subject/topic/activity) becomes a ResolvedRow with video ids or a
non-video flag. Section lookup uses the synced DB (sections + videos) and the
subject→course / section-map rules — all editable in the DB.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import db
from ..text import ascii_digits, normalize

# Subject word in the PDF -> app subject name + default course (SPEC §5)
SUBJECT_MAP = {
    "فیزیک": ("Physics", 140),
    "شیمی": ("Chemistry", 260),  # Hadi; alternative Malek-shahi 141
    "حسابان": ("Calculus", 142),  # Afrooz; alternative Salmani 249
    "هندسه": ("Geometry", 254),
    "گسسته": ("Discrete", 253),
    "فارسی": ("Persian", 135),
    "زبان": ("English", 137),
    "سلامت": ("Health", 138),
    "هویت": ("Social Identity", 139),
    "عربی": ("Arabic", 136),
    "دین": ("Religion", 133),
    "دیفرانسیل": ("Calculus", 142),
    "معادله": ("Calculus", 142),
    "ریاضی": ("Calculus", 142),
}
MANUAL_SUBJECTS = {
    "Persian",
    "English",
    "Social Identity",
    "Health",
    "Arabic",
    "Religion",
}  # default manual-pick set (SPEC §5)
SKIP_TOPICS = ("جبرانی", "مرور", "مباحث خوانده شده", "مطالعه")
REVIEW_SUBJECTS = ("مرور", "جبرانی")


@dataclass
class VideoRef:
    video_id: int
    title: str
    minutes: int | None
    position: int


@dataclass
class ResolvedRow:
    """A schedule_rows entry after mapping."""

    kind: str  # 'video'|'practice'|'skip'|'unresolved'
    subject: str = ""  # app subject name
    videos: list[VideoRef] = field(default_factory=list)
    reason: str = ""  # why unresolved / what it became
    slot_minutes: int | None = None
    description: str = ""  # for non-video blocks e.g. 'solving tests'


_YCF_RE = re.compile(r"سال\s*([0-9]+|دهم|یازدهم|دوازدهم)\s*فصل\s*([0-9]+)")
_PART_MARKER = r"پارت(?:\s*های?)?\s*"
_PART_MARKER_RE = re.compile(_PART_MARKER)
_PART_SPAN_RE = re.compile(
    rf"(?:{_PART_MARKER})?([0-9]{{1,4}})(?:\s*(?:تا|[-–—])\s*(?:{_PART_MARKER})?([0-9]{{1,4}}))?"
)
_PART_SEPARATOR_RE = re.compile(r"\s*(?:و|[,،]\s*و?)\s*")
_ETEMAM_RE = re.compile(r"(.+?)\s*اتمام")
_DARS_RE = re.compile(r"درس\s*(\d+)")
_YEAR_FA = {"دهم": "Y10", "یازدهم": "Y11", "دوازدهم": "Y12"}
_YEAR_NUM = {"10": "Y10", "11": "Y11", "12": "Y12", "دهم": "Y10", "یازدهم": "Y11", "دوازدهم": "Y12"}


def stated_grade_chapter(topic: str) -> tuple[int, int] | None:
    """Read an explicit PDF grade/chapter using the same syntax as the mapper."""
    m = _YCF_RE.search(normalize(topic))
    if m and (key := _YEAR_NUM.get(m.group(1))) and len(m.group(2)) <= 4:
        return int(key[1:]), int(m.group(2))
    return None


def resolve_row(cell) -> ResolvedRow:
    """Map a TaskCell to videos / a non-video row. Never guesses (SPEC §12)."""
    raw_topic = normalize(cell.topic)
    subject = normalize(cell.subject)
    row = ResolvedRow(kind="unresolved", slot_minutes=cell.slot_minutes, description="", subject="")
    topic = _clean_topic(raw_topic)

    # The template also includes unclocked placeholder labels. Do not
    # discard timed revision or make-up slots alongside those placeholders.
    if subject in REVIEW_SUBJECTS or topic in SKIP_TOPICS or MAKEUP_TOPIC(topic):
        kind = "makeup" if "جبرانی" in (subject, topic) else "review"
        return ResolvedRow(
            kind=kind if cell.slot_minutes or cell.activity else "skip",
            subject=_app_subject(subject) or subject,
            reason=topic or subject or "review/makeup",
            slot_minutes=cell.slot_minutes,
        )

    # practice / problem-solving block
    if _is_practice(cell, topic):
        return ResolvedRow(
            kind="practice",
            subject=_app_subject(subject),
            reason="solving tests",
            slot_minutes=cell.slot_minutes,
            description="solving tests",
        )

    row.subject = _app_subject(subject)
    if not row.subject:
        row.reason = f"unknown subject {subject!r}"
        return row
    course_id = SUBJECT_MAP.get(subject, (None, None))[1]
    if course_id is None:
        row.reason = f"no course mapped for {subject!r}"
        return row

    # ----- topic -> videos --------------------------------------------
    n_topic = normalize(topic)
    # 1) year/chapter/part: سال Y فصل C [پارت a و b]
    m = _YCF_RE.search(n_topic)
    if m:
        return _resolve_ycf(row, course_id, subject, m)
    # An explicit part clause must parse in full; never fall back to a whole
    # lesson or "finish section" after seeing an incomplete part reference.
    m = _PART_MARKER_RE.search(n_topic)
    if m:
        return _resolve_topic_part(row, course_id, subject, n_topic, m)
    # <topic> اتمام -> last video of that section
    m = _ETEMAM_RE.search(n_topic)
    if m:
        return _resolve_etemam(row, course_id, subject, m.group(1).strip())
    # 4) درس N  (lesson subjects)
    m = _DARS_RE.search(n_topic)
    if m:
        return _resolve_lesson(row, course_id, subject, int(m.group(1)))

    row.reason = f"topic not recognised: {topic!r}"
    return row


# words that leak into the topic from adjacent field cells (activity/source)
_NOISE = ("ویدیو", "آموزشی", "سایت", "سکو", "سکّو", "تمرین", "حل", "تست", "باتک", "کتاب", "از", "مبحث", ".")


def _clean_topic(topic: str) -> str:
    """Strip field-noise glued onto the topic cell (e.g. 'مثلثات ویدیو سایت'
    -> 'مثلثات'). Keeps digits, سال/فصل/پارت/درس, and real topic words."""
    keep = []
    for tok in normalize(topic).split():
        base = tok.strip(".")
        if base in _NOISE:
            continue
        keep.append(tok)
    return normalize(" ".join(keep))


def MAKEUP_TOPIC(t: str) -> bool:
    return t == "جبرانی"


def _app_subject(subj_word: str) -> str:
    return SUBJECT_MAP.get(subj_word, ("", None))[0]


def _is_practice(cell, topic: str) -> bool:
    act = normalize(cell.activity)
    if "حل تمرین" in act or "حل تمرین" in topic or "تمرین" in topic:
        return True
    return "تست" in act


# ------------------------------------------------------------- resolvers
def _section_videos(course_id: int, section_id: int) -> list[VideoRef]:
    with db.connect() as con:
        rows = con.execute(
            "SELECT id,title,minutes,position FROM videos"
            " WHERE course_id=? AND section_id=? AND removed=0"
            " ORDER BY position",
            (course_id, section_id),
        ).fetchall()
    return [VideoRef(r["id"], r["title"], r["minutes"], r["position"]) for r in rows]


def _sections(course_id: int) -> list[dict]:
    with db.connect() as con:
        return [
            dict(r)
            for r in con.execute(
                "SELECT id,title,position,year FROM sections WHERE course_id=? ORDER BY position",
                (course_id,),
            ).fetchall()
        ]


def _resolve_ycf(row, course_id, subject, m) -> ResolvedRow:
    """Find the year's chapter, distinguishing no part list from a bad one."""
    y_token, chapter = m.group(1), m.group(2)
    year_key = _YEAR_NUM.get(y_token)
    if not year_key or len(chapter) > 4:
        row.reason = f"unsupported year or chapter: {y_token} / {chapter}"
        return row
    section = _section_by_year_chapter(course_id, year_key, int(chapter))
    if not section:
        row.reason = f"no section for {year_key} chapter {chapter} in {subject}"
        return row
    vids = _section_videos(course_id, section["id"])
    tail = m.string[m.end() :].strip()
    if tail:
        marker = _PART_MARKER_RE.match(tail)
        if not marker:
            row.reason = f"unexpected text after chapter {chapter}: {tail!r}"
            return row
        return _pick_parts(row, vids, tail[marker.end() :])
    row.videos = vids
    row.kind = "video" if vids else "unresolved"
    row.reason = "whole section (no parts) — trim in review" if vids else "Empty section — review mapping"
    return row


def _section_by_year_chapter(course_id: int, year_key: str, chapter: int):
    """chapter n = n-th section of that year in site order (SPEC §5).

    Special: Discrete 253 has no years — its sections carry '(گسسته)' (=Y12
    ch1..3 in order) or '(آمار و احتمال)' (=Y11)."""
    secs = _sections(course_id)
    if course_id == 253:  # Discrete special map
        return _discrete_section(secs, year_key, chapter)
    year_word = {"Y10": "دهم", "Y11": "یازدهم", "Y12": "دوازدهم"}.get(year_key)
    # 'دهم' is a substring of 'یازدهم'/'دوازدهم' — match the year EXACTLY via
    # the stored column or the '(دوازدهم)' parenthetical, never a substring.
    parens = re.compile(rf"\({year_word}\)")
    year_secs = [
        s
        for s in secs
        if (s.get("year") == year_word or parens.search(s["title"])) and "صفر کلوین" not in s["title"]
    ]
    if 0 < chapter <= len(year_secs):
        return year_secs[chapter - 1]
    return None


def _discrete_section(secs, year_key, chapter):
    if year_key == "Y12":
        pool = [s for s in secs if "(گسسته)" in normalize(s["title"])]
    elif year_key == "Y11":
        pool = [s for s in secs if "آمار و احتمال" in normalize(s["title"])]
    else:
        return None
    if 0 < chapter <= len(pool):
        return pool[chapter - 1]
    return None


def _parse_parts(text: str, limit: int) -> list[int]:
    """Parse the whole list, expanding only ranges bounded by the section."""
    text = normalize(text)
    parts: dict[int, None] = {}
    pos = 0
    while True:
        span = _PART_SPAN_RE.match(text, pos)
        if not span:
            raise ValueError(f"unclear part list {text!r}")
        start = int(span.group(1))
        end = int(span.group(2) or span.group(1))
        if not (1 <= start <= end <= limit):
            raise ValueError(f"part(s) beyond section ({limit} videos), zero or reversed range: {text!r}")
        parts.update(dict.fromkeys(range(start, end + 1)))
        if span.end() == len(text):
            return list(parts)
        sep = _PART_SEPARATOR_RE.match(text, span.end())
        if not sep:
            raise ValueError(f"unclear part list {text!r}")
        pos = sep.end()


def _pick_parts(row, vids, text):
    try:
        parts = _parse_parts(text, len(vids))
    except ValueError as exc:
        row.reason = str(exc)
        return row
    row.videos = [vids[p - 1] for p in parts]
    row.kind = "video"
    return row


def _resolve_topic_part(row, course_id, subject, topic, marker) -> ResolvedRow:
    topic_kw = normalize(topic[: marker.start()])
    sec = _section_by_topic(course_id, topic_kw)
    if not sec:
        row.reason = f"no section matching topic {topic_kw!r} in {subject}"
        return row
    return _pick_parts(row, _section_videos(course_id, sec["id"]), topic[marker.end() :])


def _section_by_topic(course_id: int, topic_kw: str):
    kw = normalize(topic_kw)
    if not kw:
        return None
    matches = [s for s in _sections(course_id) if kw in normalize(s["title"])]
    return matches[0] if len(matches) == 1 else None


def _resolve_etemam(row, course_id, subject, kw) -> ResolvedRow:
    """<topic> اتمام -> last video of that section (SPEC §5)."""
    sec = _section_by_topic(course_id, kw)
    if not sec:
        row.reason = f"no section matching {kw!r} (اتمام) in {subject}"
        return row
    vids = _section_videos(course_id, sec["id"])
    if not vids:
        row.reason = f"section {sec['title']!r} is empty"
        return row
    row.videos = [vids[-1]]
    row.kind = "video"
    return row


def _resolve_lesson(row, course_id, subject, n) -> ResolvedRow:
    """درس N -> the lesson whose section title numbers to N (not position —
    lessons are skipped, e.g. Persian has no درس چهارم)."""
    secs = _sections(course_id)
    target = _section_by_lesson_number(secs, n)
    if not target:
        row.reason = f"no lesson {n} in {subject} (manual-pick subject)"
        return row
    row.videos = _section_videos(course_id, target["id"])
    row.kind = "video" if row.videos else "unresolved"
    row.reason = f"lesson {n} — confirm in review" if row.videos else "Empty lesson — review mapping"
    return row


_ORDINALS = {
    "اول": 1,
    "دوم": 2,
    "سوم": 3,
    "چهارم": 4,
    "پنجم": 5,
    "ششم": 6,
    "هفتم": 7,
    "هشتم": 8,
    "نهم": 9,
    "دهم": 10,
    "یازدهم": 11,
    "دوازدهم": 12,
    "سیزدهم": 13,
    "چهاردهم": 14,
    "پانزدهم": 15,
    "شانزدهم": 16,
    "هفدهم": 17,
    "هجدهم": 18,
}
_ORD_EN = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
}


def _section_by_lesson_number(sections, n):
    for s in sections:
        t = normalize(s["title"])
        for word, num in _ORDINALS.items():
            if f"درس {word}" in t and num == n:
                return s
        m = re.search(r"درس\s*(\d+)", ascii_digits(t))
        if m and int(m.group(1)) == n:
            return s
        m = re.search(r"(?i)lesson\s+(\w+)", s["title"])
        if m and _ORD_EN.get(m.group(1).lower()) == n:
            return s
    return None
