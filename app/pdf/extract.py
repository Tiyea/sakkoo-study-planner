"""Extract the counselor's weekly schedule PDF into day×part rows.

The text layer is RTL-jumbled (SPEC §4): words come out in visual order
with glyph direction reversed, and numbers can wrap across a cell's lines
("پارت9و1" then "0"). So we rebuild by coordinates:

  - full-width rules locate the seven bands; the rightmost column (x897-961)
    holds each date;
  - part columns are the vertical bands left of it (x77..841); each holds one
    task whose fields stack top→bottom: subject, topic, activity, source,
    test count, and a time line that reads **end start**;
  - the label column (نام درس/مبحث/…) sits in the last band and is skipped.

Output: DayRow list; classification happens in app/mapping/.
"""

from __future__ import annotations

import collections
import re
from dataclasses import dataclass, field

import pdfplumber

# Geometry tuned to the exported-Excel template (1008×612 landscape).
META_COL_X0 = 841  # label column starts here; part cols are left of it
DAY_COL_X0 = 897  # day/date cell
YEAR_RE = re.compile(r"\b(1[34]\d\d)\b")  # Jalali year e.g. 1405
TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")
_WRAP_PART_TAIL = re.compile(r"پارت.*[0-9]و[0-9]$")

# Field-name constants (normalized/persian forms as they appear, jumbled or not)
SUBJECTS = (
    "حسابان",
    "فیزیک",
    "شیمی",
    "هندسه",
    "گسسته",
    "فارسی",
    "زبان",
    "سلامت",
    "هویت",
    "عربی",
    "دین",
    "مرور",
    "جبرانی",
    "دیفرانسیل",
    "معادله",
    "ریاضی",
)
MAKEUP = "جبرانی"
REVIEW = ("مرور", "مباحث خوانده شده")
ACTIVITY_WORDS = ("ویدیو آموزشی", "حل تمرین", "مرور", "تست", "آموزش")


@dataclass
class TaskCell:
    """One part-column cell = one task line."""

    part: int  # part index, 1-based (پارت اول = 1)
    subject: str = ""  # normalized subject word, e.g. 'فیزیک'
    topic: str = ""  # normalized topic string, e.g. 'سال 12 فصل 1 پارت 9'
    activity: str = ""  # 'ویدیو آموزشی' | 'حل تمرین' | 'مرور'
    source: str = ""  # 'سایت سکّو' | 'کتاب تست' | '.'
    tests: int | None = None
    start: str = ""  # 'HH:MM' (cell reads end-then-start)
    end: str = ""
    raw: str = ""  # joined raw text, for the review screen
    times_loose: list = field(default_factory=list)  # orphan clock times

    @property
    def slot_minutes(self) -> int | None:
        """end minus start. Uses the parsed pair, or the two loose times if
        the pair split across a column edge."""
        if self.start and self.end:
            try:
                times = [tuple(map(int, t.split(":"))) for t in (self.start, self.end)]
            except ValueError:
                return None
        elif len(self.times_loose) == 2:
            times = _ordered_clock_pair(self.times_loose)
        else:
            return None
        if any(len(t) != 2 or not (0 <= t[0] < 24 and 0 <= t[1] < 60 or t == (24, 0)) for t in times):
            return None
        start, end = (h * 60 + m for h, m in times)
        if end > start:
            return end - start
        if end < start and _near_midnight_pair(times[1], times[0]):
            return 24 * 60 - start + end
        return None


@dataclass
class DayRow:
    index: int  # 0=Sat .. 6=Fri
    date_jalali: str = ""  # '1405/08/18'
    tasks: list[TaskCell] = field(default_factory=list)


@dataclass
class WeekParse:
    days: list[DayRow] = field(default_factory=list)
    j_start: str = ""
    j_end: str = ""
    header: dict = field(default_factory=dict)
    total_rows: int = 0


# ---------------------------------------------------------------- helpers
def _near_midnight_pair(early, late) -> bool:
    # The template visually interleaves its clocks, so their display order
    # is not a reliable direction. Only recognize a narrow near-midnight
    # window as rollover; e.g. neither 19:00→08:00 nor 24:00→01:00.
    return early <= (3, 0) and (21, 0) <= late < (24, 0)


def _ordered_clock_pair(times):
    early, late = sorted(times)
    return [late, early] if _near_midnight_pair(early, late) else [early, late]


def _fix_rtl(word: str) -> str:
    """pdfplumber returns Persian with letter order reversed but digit runs
    left in place: '2لصف10لاس' -> 'سال10فصل2'. Split into runs of digits vs
    non-digits, reverse the run order, flip each non-digit run, keep digits.
    Times like '18:30' / '4:15:00' are pure digit+punct — leave them alone."""
    if not word:
        return word
    if re.fullmatch(r"\d+(?::\d+){1,2}", word):  # a clock time, unchanged
        return word
    parts = re.split(r"(\d+)", word)  # digit tokens stay verbatim
    parts = parts[::-1]  # reverse run order
    return "".join(seg if seg.isdigit() else seg[::-1] for seg in parts)


# ---------------------------------------------------------------- main
_DAY_NAMES = ("هبنش", "هبنشکی", "هبنشود", "هبنشهس", "هبنشهس", "هبنشما", "هعمج")


def _day_name(word: str) -> bool:
    """A day-name glyph (reversed) like شنبه/یکشنبه/دوشنبه/سه‌شنبه/چهارشنبه/
    پنج‌شنبه/جمعه."""
    return ("هبنش" in word or word == "هعمج") and len(word) <= 8


def parse_pdf(path: str) -> WeekParse:
    with pdfplumber.open(path) as pdf:
        page = pdf.pages[0]
        words = page.extract_words(x_tolerance=1.5, y_tolerance=1.5)

        # Day blocks are separated by full-width horizontal rules. Find the
        # y-positions of lines spanning most of the table width, merge the
        # 1-2px rendering bands, then take the last 7 day-sized gaps.
        hys = sorted(
            {round(e["top"]) for e in page.edges if e["orientation"] == "h" and e["x1"] - e["x0"] > 700}
        )
        merged: list[int] = []
        for y in hys:
            if not merged or y - merged[-1] > 3:
                merged.append(y)
        gaps = [(merged[i], merged[i + 1]) for i in range(len(merged) - 1)]
        day_gaps = [g for g in gaps if 35 <= (g[1] - g[0]) <= 90][-7:]
        if len(day_gaps) < 7:
            raise ValueError(
                f"Could not locate 7 day bands (got {len(day_gaps)}). "
                "Check that the PDF uses the supported weekly schedule layout."
            )

    x_edges = _part_edges()

    days: list[DayRow] = []
    for di, (top, bot) in enumerate(day_gaps):
        day = DayRow(index=di)
        day.date_jalali = _day_date(words, top, bot)
        for part, (left, right) in enumerate(reversed(list(zip(x_edges[:-1], x_edges[1:], strict=True))), 1):
            cell = _read_cell(words, left, right, top, bot, part)
            if cell and (cell.subject or cell.topic or cell.activity):
                day.tasks.append(cell)
        days.append(day)

    wp = WeekParse(days=days)
    wp.j_start = days[0].date_jalali if days else ""
    wp.j_end = days[6].date_jalali if len(days) >= 7 else ""
    wp.total_rows = sum(len(d.tasks) for d in days)
    return wp


def _part_edges() -> list[int]:
    """Measured boundaries of the merged Excel cells on the supported template.

    Widths vary. Equal pitch loses one time in several slots. Part 1 is on
    the right (the first clock pair); assign each word by its centre once.
    """
    return [77, 156, 227, 312, 382, 464, 543, 624, 698, 771, META_COL_X0]


def _day_date(words, top, bot) -> str:
    """Read the day cell (x>=897): 'شنبه | 18 | آبان | 1405' -> '1405/08/18'.

    Day-cell words are RTL-jumbled like every other cell ('نابآ' not 'آبان'),
    so flip glyphs before matching the month name."""
    ws = [w for w in words if top <= w["top"] < bot and w["x0"] >= DAY_COL_X0]
    txt = " ".join(_fix_rtl(w["text"]) for w in sorted(ws, key=lambda w: (w["top"], w["x0"])))
    from ..text import ascii_digits

    txt = ascii_digits(txt)
    m = YEAR_RE.search(txt)
    num = re.search(r"\b(\d{1,2})\b", txt)
    month = _jalali_month(txt)
    if m and num and month:
        return f"{m.group(1)}/{month:02d}/{int(num.group(1)):02d}"
    return ""


_MONTHS = {
    "فروردین": 1,
    "اردیبهشت": 2,
    "خرداد": 3,
    "تیر": 4,
    "مرداد": 5,
    "شهریور": 6,
    "مهر": 7,
    "آبان": 8,
    "آذر": 9,
    "دی": 10,
    "بهمن": 11,
    "اسفند": 12,
}


def _jalali_month(txt) -> int | None:
    from ..text import normalize

    n = normalize(txt)
    for name, num in _MONTHS.items():
        if name in n:
            return num
    return None


def _read_cell(words, x0, x2, top, bot, part) -> TaskCell | None:
    ws = [w for w in words if top <= w["top"] < bot and x0 <= (w["x0"] + w["x1"]) / 2 < x2]
    if not ws:
        return None
    rows: dict[int, list[str]] = collections.defaultdict(list)
    for w in sorted(ws, key=lambda w: (w["top"], -w["x0"])):
        rows[round(w["top"])].append(_fix_rtl(w["text"]))
    lines = [" ".join(r) for _, r in sorted(rows.items())]
    cell = TaskCell(part=part)
    cell.raw = " ".join(lines)
    _classify_lines(cell, lines)
    return cell


def _classify_lines(cell: TaskCell, lines: list[str]) -> None:
    """Assign each stacked line to a field by content. `lines` words are
    already glyph-fixed (caller did _fix_rtl), so we only normalize here."""
    from ..text import ascii_digits, normalize

    previous_wrappable_topic = False
    for line in lines:
        n = normalize(line)
        may_wrap, previous_wrappable_topic = previous_wrappable_topic, False
        if not n:
            continue
        times = [tuple(map(int, t)) for t in TIME_RE.findall(ascii_digits(n))]
        if len(times) == 2:
            pair = _ordered_clock_pair(times)
            cell.start = f"{pair[0][0]:02d}:{pair[0][1]:02d}"
            cell.end = f"{pair[1][0]:02d}:{pair[1][1]:02d}"
            leftover = normalize(TIME_RE.sub("", ascii_digits(n)))
            if leftover and not _is_activity(leftover) and not _is_source(leftover):
                cell.topic = " ".join(x for x in (cell.topic, leftover) if x).strip()
            continue
        if len(times) == 1 and re.fullmatch(r"\d+:\d+", ascii_digits(n)):
            # a lone clock time -> store; paired up later by slot
            cell.times_loose = getattr(cell, "times_loose", []) + [times[0]]
            continue
        if re.fullmatch(r"\d+", ascii_digits(n)):
            d = ascii_digits(n)
            # a lone digit right after a '...و<digit>' fragment is a wrapped
            # number tail ('9و1' + '0' = '9و10'), not a test count
            if may_wrap and len(d) == 1:
                cell.topic += d
            else:
                cell.tests = cell.tests if cell.tests is not None else int(d)
            continue
        if not cell.subject and _is_subject(n):
            cell.subject = _subject(n)
            continue
        if not cell.source and _is_source(n) and n != "تست":
            cell.source = n
            continue
        if not cell.activity and _is_activity(n):
            cell.activity = n
            continue
        if not cell.source and _is_source(n):
            cell.source = n
            continue
        cell.topic = " ".join(x for x in (cell.topic, n) if x).strip()
        previous_wrappable_topic = bool(_WRAP_PART_TAIL.search(cell.topic))


def _is_subject(n: str) -> bool:
    return any(s in n for s in SUBJECTS)


def _subject(n: str) -> str:
    for s in SUBJECTS:
        if s in n:
            return s
    return n


def _is_activity(n: str) -> bool:
    return any(a in n for a in ACTIVITY_WORDS)


def _is_source(n: str) -> bool:
    return n in ("سایت سکو", "کتاب تست", ".") or "سک" in n or n == "تست"
