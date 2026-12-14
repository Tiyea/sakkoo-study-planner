"""Parsers for the three Sakkoo page types (SPEC §3).

Logic taken from reference/sakkoo_probe.py (tested on the real site).
Changes: typed dicts, no side effects, shared normalization for matching.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from bs4 import BeautifulSoup

from ..text import ascii_digits, normalize

YEAR_RE = re.compile(r"\(\s*(دهم|یازدهم|دوازدهم)\s*\)")


def _norm(t: str | None) -> str:
    return re.sub(r"\s+", " ", t or "").strip()


@dataclass
class PackageCourse:
    id: int
    title: str
    teacher: str | None
    listed_minutes: int | None


@dataclass
class ParsedVideo:
    id: int
    title: str


@dataclass
class ParsedSection:
    title: str
    year: str | None
    videos: list[ParsedVideo] = field(default_factory=list)


@dataclass
class SidebarEntry:
    section: str
    minutes: int | None


# ----------------------------------------------------------------- package page
def parse_package(html: str) -> list[PackageCourse]:
    soup = BeautifulSoup(html, "html.parser")
    courses: list[PackageCourse] = []
    seen: set[int] = set()
    # Current enrolled-course tiles are anchors, not Bootstrap div.card blocks.
    # Scope them to the actual package body so recommendation links stay excluded.
    for card in soup.select(
        "div.card, .student-order-package-detail-page .opd-body a.seko-learning-card--course"
    ):
        current = card.name == "a"
        a = card if current else card.select_one('a[href*="/course/"]')
        if not a:
            continue
        m = re.search(r"/course/(\d+)/", ascii_digits(str(a.get("href", ""))))
        if not m:
            raise ValueError("Unrecognized course link on the package page.")
        cid = int(m.group(1))
        if cid in seen:
            continue
        seen.add(cid)
        title_el = card.select_one(".seko-learning-card-title") if current else a
        title = _norm(title_el.get_text()) if title_el else ""
        if not title:
            raise ValueError("Missing course title on the package page.")
        text = normalize(card.get_text(" ", strip=True))
        mins = re.search(r"(\d+)\s*دقیقه", text)
        teacher = card.select_one(".seko-learning-card-meta" if current else 'a[href*="/creator/"]')
        courses.append(
            PackageCourse(
                id=cid,
                title=title,
                teacher=_norm(teacher.get_text()) if teacher else None,
                listed_minutes=int(mins.group(1)) if mins else None,
            )
        )
    return courses


# ----------------------------------------------------------------- course page
def parse_course_page(html: str) -> tuple[str, list[ParsedSection]]:
    """Return (page_title, sections). Skips accordions without video links."""
    soup = BeautifulSoup(html, "html.parser")
    title = _norm(soup.title.get_text()) if soup.title else ""
    title = _norm(title.replace("سکّو |", ""))

    container = None
    for h in soup.find_all(["h3", "h4", "h5"]):
        if "سرفصل" in normalize(h.get_text()):
            container = h.find_next(class_="accordion")
            break
    items = (container or soup).select("div.accordion-item")

    sections: list[ParsedSection] = []
    seen_ids: set[int] = set()
    for item in items:
        links = item.select('a[href*="/video-detail/"]')
        btn = item.select_one(".accordion-button")
        spans = btn.find_all("span") if btn else []
        count_text = normalize(spans[1].get_text()) if len(spans) > 1 else ""
        declared = re.search(r"(\d+)\s*ویدیو", count_text)
        if not links:
            if declared and int(declared.group(1)) > 0:
                raise ValueError("Course section lists videos but none could be read.")
            continue  # attachments (جزوه) etc.
        if spans:
            sec_title = _norm(spans[0].get_text())
        elif btn:
            sec_title = _norm(re.sub(r"\(\d+\s*ویدیو\)", "", btn.get_text()))
        else:
            sec_title = "?"
        if sec_title == "?" or not sec_title:
            raise ValueError("Missing course section title.")
        ym = YEAR_RE.search(normalize(sec_title))
        videos: list[ParsedVideo] = []
        for a in links:
            vm = re.search(r"/video-detail/(\d+)/", ascii_digits(str(a.get("href", ""))))
            if not vm:
                raise ValueError("Unrecognized video link in course contents.")
            vid = int(vm.group(1))
            if vid in seen_ids:
                raise ValueError("Duplicate video ID in course contents.")
            seen_ids.add(vid)
            name_el = a.parent.select_one("span.d-inline-block") if a.parent else None
            name = _norm(name_el.get_text()) if name_el else ""
            if not name:
                raise ValueError("Missing video title in course contents.")
            videos.append(ParsedVideo(id=vid, title=name))
        if declared and len(videos) != int(declared.group(1)):
            raise ValueError("Course section video count does not match its contents.")
        sections.append(
            ParsedSection(title=sec_title or "?", year=ym.group(1) if ym else None, videos=videos)
        )
    return title, sections


# ----------------------------------------------------------------- player page
def parse_player_page(html: str) -> tuple[int | None, dict[int, SidebarEntry]]:
    """Return (exact_seconds_or_None, {video_id: SidebarEntry}).

    exact_seconds: from ld+json duration if present (usually absent).
    sidebar: 'جلسات دوره' list — integer minutes for every course video.
    """
    soup = BeautifulSoup(html, "html.parser")
    exact: int | None = None
    for sc in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(sc.string or "")
        except Exception:
            continue
        if isinstance(data, dict) and data.get("duration"):
            exact = _iso_to_seconds(data["duration"])
            break

    sidebar: dict[int, SidebarEntry] = {}
    for item in soup.select("div.accordion-item"):
        sec_el = item.select_one(".accordion-button span")
        sec_title = _norm(sec_el.get_text()) if sec_el else "?"
        for a in item.select('a[href*="/video-detail/"]'):
            vm = re.search(r"/video-detail/(\d+)/", a["href"])
            if not vm:
                continue
            row = a.find_parent("div", class_="justify-content-between")
            p = row.select_one("p") if row else None
            digits = re.search(r"\d+", p.get_text()) if p else None
            sidebar[int(vm.group(1))] = SidebarEntry(
                section=sec_title,
                minutes=int(digits.group(0)) if digits else None,
            )
    return exact, sidebar


def _iso_to_seconds(iso: str | None) -> int | None:
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", iso or "")
    if not m:
        return None
    h, mi, s = m.groups()
    return int(h or 0) * 3600 + int(mi or 0) * 60 + round(float(s or 0))


def is_logged_in(html: str) -> bool:
    """Logged-in pages contain a logout link; login redirect does not."""
    return "student/logout" in html
