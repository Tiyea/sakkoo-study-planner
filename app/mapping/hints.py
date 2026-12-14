"""Read-only section hints from confirmed PDF reviews, never a resolution.

The review already saves the topic and the student's explicit picks. Reuse
those rows, not a second store of PDF text, and never return old part IDs.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .. import db
from ..sakkoo.queue import _effective_year
from ..text import normalize, slug_key
from .resolve import _PART_MARKER_RE, _YEAR_NUM, SUBJECT_MAP, _clean_topic, _parse_parts

COURSE_SUBJECTS = {cid: subject for subject, cid in SUBJECT_MAP.values()}
COURSE_SUBJECTS.update({141: "Chemistry", 249: "Calculus"})
_YEAR = re.compile(r"(?:سال|پایه)\s*(دهم|یازدهم|دوازدهم|[0-9]+)")


@dataclass(frozen=True)
class Topic:
    word: str
    title: str
    year: str | None


@dataclass(frozen=True)
class SectionHint:
    course_id: int
    course: str
    section_id: int
    section: str
    week: str


def topic_key(word: str, topic: str) -> Topic | None:
    """Same PDF subject and title, allowing Persian typography and a new part list.

    Never match on partial words or discard chapter, lesson or year numbers.
    A broken part expression or a bare 'part N' has too little context.
    """
    word = normalize(word)
    if word not in SUBJECT_MAP:
        return None
    title = _clean_topic(topic)
    marker = _PART_MARKER_RE.search(title)
    if marker:
        try:
            _parse_parts(title[marker.end() :], 9999)  # syntax only, never pick these videos
        except ValueError:
            return None
        title = title[: marker.start()]
    title = title.strip(" .،:–—-")
    if not any(c.isalpha() for c in title):
        return None
    years = _YEAR.findall(title)
    if len(years) > 1 or (years and years[0] not in _YEAR_NUM):
        return None
    year = _YEAR_NUM[years[0]] if years else None
    if year:
        title = _YEAR.sub(year, title)
        if title == year:
            return None
    return Topic(word, slug_key(title), year)


def _review_key(row, resolution):
    subject = row["subject"]
    if not isinstance(resolution, dict) or resolution.get("reason") != "manual fix":
        return None
    if resolution.get("subject") != subject:
        return None
    # Older reviews stored just the app subject. If several PDF subjects
    # collapse to it (e.g. Calculus), don't guess which one the student saw.
    words = [word for word, (name, _) in SUBJECT_MAP.items() if name == subject]
    word = resolution.get("pdf_subject", words[0] if len(words) == 1 else None)
    if word in words and isinstance(row["raw_topic"], str):
        return topic_key(word, row["raw_topic"])
    return None


def _validated_hint(con, row, key, picks, aliases, catalogue):
    if not isinstance(picks, list) or not picks or not isinstance(picks[0], dict):
        return None
    section_id = picks[0].get("section_id")
    if type(section_id) is not int or not 0 < section_id < 2**63:
        return None
    if section_id not in catalogue:
        catalogue[section_id] = {
            v["id"]: dict(v)
            for v in con.execute(
                "SELECT v.id,v.title,v.position,v.course_id,c.title AS course,s.title AS section,s.year "
                "FROM videos v JOIN sections s ON v.section_id=s.id AND s.course_id=v.course_id "
                "JOIN courses c ON c.id=v.course_id WHERE v.removed=0 AND s.id=?",
                (section_id,),
            )
        }
    active = catalogue[section_id]
    for pick in picks:
        if not isinstance(pick, dict) or type(pick.get("id")) is not int:
            return None
        v = active.get(pick["id"])
        if not v or pick.get("course_id") != v["course_id"] or pick.get("section_id") != section_id:
            return None
        if any(pick.get(k) != v[k] for k in ("position", "title", "course")):
            return None
        if any(k in pick and pick[k] != v[k] for k in ("section", "year")):
            return None

    course_id = v["course_id"]
    subject = row["subject"]
    # Don't suggest a different teacher after a change of course preference.
    if subject in aliases and aliases[subject] != course_id:
        return None
    if COURSE_SUBJECTS.get(course_id) != subject and (
        course_id in COURSE_SUBJECTS or aliases.get(subject) != course_id
    ):
        return None
    year = _effective_year({"year": v["year"], "title": v["section"]}, course_id)
    if key.year and year and key.year != _YEAR_NUM.get(normalize(year)):
        return None
    return SectionHint(course_id, v["course"], section_id, v["section"], row["j_start"])


def previous_sections(keys) -> dict[Topic, SectionHint]:
    """Batch one upload. Repeated picks in a single section agree; ties never win."""
    wanted = {k for k in keys if k is not None}
    if not wanted:
        return {}
    subjects = {SUBJECT_MAP[k.word][0] for k in wanted}
    candidates = {}
    catalogue = {}
    with db.connect() as con:
        aliases = dict(con.execute("SELECT subject,course_id FROM subject_course_map"))
        marks = ",".join("?" for _ in subjects)
        for row in con.execute(
            "SELECT r.subject,r.raw_topic,r.resolution,w.j_start FROM schedule_rows r "
            "JOIN schedule_weeks w ON w.id=r.week_id WHERE r.row_type='video' "
            f"AND r.subject IN ({marks}) AND instr(r.resolution,'manual fix')>0 ORDER BY r.id DESC",
            tuple(subjects),
        ):
            try:
                resolution = json.loads(row["resolution"])
            except (TypeError, ValueError, RecursionError):
                continue
            key = _review_key(row, resolution)
            if key not in wanted:
                continue
            hint = _validated_hint(con, row, key, resolution.get("videos"), aliases, catalogue)
            if hint:
                candidates.setdefault(key, {}).setdefault(hint.section_id, hint)
    return {key: next(iter(opts.values())) for key, opts in candidates.items() if len(opts) == 1}
