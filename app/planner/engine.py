"""The planning algorithm (SPEC §7). Pure logic — no I/O.

Inputs (per day):
  - the day's confirmed schedule_rows (in PDF order),
  - the library (video minutes/statuses for catch-up expansion),
  - window start/end (minutes since midnight),
  - speed & extra-time settings.

Output: a list of Blocks laid out from window start. Every study block <=
MAX_BLOCK min, a REST block after each study block (not after the last).
Anything that doesn't fit before window end is flagged and stays pending —
the caller carries it forward to the next planned day. When the next item
won't fit whole, it's split at the boundary: `remaining` lands today, the
`leftover` carries to the next day as a part-tracked QueueItem.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

MAX_BLOCK = 90  # max study block, minutes (SPEC §1)
REST_MIN = 15  # rest event length


@dataclass
class QueueItem:
    """One video or practice row to place. `kind` is 'video' | 'practice' | 'test'
    — 'test' is a per-video 'solving tests' block with its own duration."""

    kind: str  # 'video' | 'practice' | 'test'
    subject: str = ""
    video_id: int | None = None
    title: str = ""
    minutes: int = 0  # planned length (before splitting)
    # watchable minutes, no speed/extra padding — the cap splits on THIS so a
    # 135m video + 12m extra splits 90+45, not 74+73. Filled by the service.
    base_minutes: int = 0
    test_min: int = 0  # if this video gets a test block, its duration (else 0)
    chunk_note: str = ""  # 'part i/n' for splits
    carry_from: str = ""  # which day it carried over from
    source_row: int = 0  # schedule_rows.id for re-plan


@dataclass
class Block:
    kind: str  # 'video' | 'practice' | 'test' | 'rest'
    subject: str
    title: str
    start_min: int  # minutes since window start
    length: int
    video_id: int | None = None
    chunk: str = ""
    overflow: bool = False
    description: str = ""

    @property
    def end_min(self) -> int:
        return self.start_min + self.length


@dataclass
class DayPlan:
    date: str
    blocks: list[Block] = field(default_factory=list)
    overflow: list[QueueItem] = field(default_factory=list)
    study_min: int = 0
    rest_min: int = 0
    has_overflow: bool = False


def video_block_length(minutes: int, speed: float, extra: tuple[str, float]) -> int:
    """ceil(minutes/speed) + extra (flat minutes | percent)."""
    base = math.ceil(minutes / speed) if speed > 0 else minutes
    if extra[0] == "percent":
        return base + math.ceil(minutes * extra[1] / 100)
    return base + int(extra[1])


def _split(items: list[QueueItem]) -> list[QueueItem]:
    """Video blocks longer than MAX_BLOCK -> chunks of <= MAX_BLOCK (SPEC §7.4).
    Practice blocks stay whole — they are the PDF's own slot length.
    A video's test_min rides on its LAST chunk (you drill after finishing).

    The cap applies to the *watchable* minutes (`base_minutes`), not the total
    planned length: a video's `minutes` is base + speed/extra padding, and
    splitting the TOTAL gave a tiny sliver — a 135m video with +12m padding
    became 74+73, which a short window could only partially place, leaving a
    meaningless 'part 2/2 · 7m' block. Now the padding rides on the LAST
    chunk and the watchable minutes split evenly, so 135m is 90+45, not 74+73.

    An item that already carries a part label (a carried slice being re-split)
    keeps that label as a prefix, so 'part 2/4 · 120m' becomes
    'part 2/4 · 1/2'…'part 2/4 · 2/2' rather than a fresh 'part 1/2'."""
    out: list[QueueItem] = []
    for it in items:
        if it.kind != "video" or it.minutes <= MAX_BLOCK:
            out.append(it)
            continue
        # split the watchable minutes; the extra padding goes on the last chunk
        base = it.base_minutes or it.minutes
        extra = max(it.minutes - base, 0)
        n = max(math.ceil(base / MAX_BLOCK), 1)
        per = math.ceil(base / n)
        # keep only the 'part i/n' head of an existing label (drop any '· Nm'
        # size suffix, which no longer applies once re-split)
        head = it.chunk_note.split(" · ")[0]
        prefix = f"{head} · " if head else ""
        for i in range(n):
            last = i == n - 1
            chunk_min = min(per, base - i * per) + (extra if last else 0)
            out.append(
                QueueItem(
                    kind="video",
                    subject=it.subject,
                    video_id=it.video_id,
                    title=it.title,
                    minutes=chunk_min,
                    base_minutes=min(per, base - i * per) + (extra if last else 0),
                    test_min=it.test_min if last else 0,
                    chunk_note=f"{prefix}part {i + 1}/{n}",
                    carry_from=it.carry_from,
                    source_row=it.source_row,
                )
            )
    return out


def _expand_tests(items: list[QueueItem]) -> list[QueueItem]:
    """Turn each video's test_min into a 'test' item right after it."""
    out = []
    for it in items:
        out.append(it)
        if it.kind == "video" and it.test_min > 0:
            out.append(
                QueueItem(
                    kind="test",
                    subject=it.subject,
                    video_id=it.video_id,
                    title="solving tests",
                    minutes=it.test_min,
                )
            )
    return out


def _block_kind(it: QueueItem) -> str:
    return it.kind if it.kind in ("video", "practice", "test") else "practice"


def _chunk_for(it: QueueItem, minutes: int) -> str:
    """Label for a piece that is `minutes` of `it`.

    A whole 'part i/n' keeps its label. A *slice* of one (the item didn't fit
    at the window edge, or its remainder carries) is marked with the slice
    size — otherwise the same part split across two days shows two identical
    labels for two different amounts. Items that never went through `_split`
    (e.g. a short video cut at the edge) get a plain '~Nm' size label.
    """
    if it.chunk_note:
        return it.chunk_note if minutes >= it.minutes else f"{it.chunk_note} · {minutes}m"
    return f"part ~{minutes}m"


def _leftover(it: QueueItem, minutes: int, carry_from: str) -> QueueItem:
    """The part of an item that didn't fit — carried to the next day."""
    # keep the base/minutes ratio so a re-split slice still knows its watchable
    # size relative to the full item
    base = round((it.base_minutes or it.minutes) * minutes / it.minutes) if it.minutes else 0
    return QueueItem(
        kind=it.kind,
        subject=it.subject,
        video_id=it.video_id,
        title=it.title,
        minutes=minutes,
        base_minutes=min(base, minutes),
        chunk_note=_chunk_for(it, minutes),
        carry_from=carry_from,
        source_row=it.source_row,
    )


def build_day(date: str, items: list[QueueItem], window_start: int, window_end: int) -> DayPlan:
    """Lay `items` out from window_start, split >90 into <=90 chunks, insert a
    Rest after every study block (none after the last). Flag what doesn't fit.

    `items` should already be catch-up-expanded by the caller.
    window_* are minutes since midnight (e.g. 13:00 -> 780, 18:45 -> 1125).
    """
    plan = DayPlan(date=date)
    items = _expand_tests(_split(items))
    cursor = window_start
    limit = window_end

    placed: list[Block] = []
    pending = list(items)
    i = 0
    while i < len(pending):
        it = pending[i]
        need = it.minutes
        if cursor + need > limit:
            # the item is longer than the gap. Only a VIDEO may slice at the
            # boundary — a practice/test block is a fixed-duration slot and
            # must overflow whole (SPEC: practice blocks stay whole).
            leftover = cursor + need - limit
            if it.kind == "video" and leftover < need:
                place_min = need - leftover
                if place_min > 0:
                    placed.append(
                        Block(
                            kind=_block_kind(it),
                            subject=it.subject,
                            title=it.title,
                            start_min=cursor - window_start,
                            length=place_min,
                            video_id=it.video_id,
                            chunk=_chunk_for(it, place_min),
                            description=_describe(it),
                        )
                    )
                    cursor += place_min
                    plan.overflow = [_leftover(it, leftover, date)] + pending[i + 1 :]
                    plan.has_overflow = True
                    break
            # nothing fits at all -> the whole item overflows
            plan.overflow = pending[i:]
            plan.has_overflow = True
            break
        placed.append(
            Block(
                kind=_block_kind(it),
                subject=it.subject,
                title=it.title,
                start_min=cursor - window_start,
                length=need,
                video_id=it.video_id,
                chunk=it.chunk_note,
                description=_describe(it),
            )
        )
        cursor += need
        nxt = pending[i + 1] if i + 1 < len(pending) else None
        if nxt is not None and cursor + REST_MIN <= limit:
            placed.append(
                Block(kind="rest", subject="", title="Rest", start_min=cursor - window_start, length=REST_MIN)
            )
            cursor += REST_MIN
        elif nxt is not None:
            plan.overflow = pending[i + 1 :]
            plan.has_overflow = True
            break
        i += 1

    plan.blocks = placed
    plan.study_min = sum(b.length for b in placed if b.kind != "rest")
    plan.rest_min = sum(b.length for b in placed if b.kind == "rest")
    return plan


def build_day_windows(date: str, items: list[QueueItem], windows: list[tuple[int, int]]) -> DayPlan:
    """Same as build_day but across several [start,end) windows in order —
    e.g. 13:00-19:00 then 22:00-24:00. Study blocks continue seamlessly
    across the gap; a Rest still only sits between study blocks (never
    inside a gap and never as the day's last block).
    `windows` are (start,end) minute offsets from midnight, sorted.
    """
    plan = DayPlan(date=date)
    items = _expand_tests(_split(items))
    ws = sorted(windows)

    placed: list[Block] = []
    pending = list(items)
    wi = 0
    cursor = ws[0][0]
    first_start = ws[0][0]

    i = 0
    while i < len(pending):
        it = pending[i]
        placed_it = False
        # find a window that can hold the whole item
        while wi < len(ws):
            w_start, w_end = ws[wi]
            if cursor < w_start:
                cursor = w_start
            if cursor + it.minutes <= w_end:
                placed.append(
                    Block(
                        kind=_block_kind(it),
                        subject=it.subject,
                        title=it.title,
                        start_min=cursor - first_start,
                        length=it.minutes,
                        video_id=it.video_id,
                        chunk=it.chunk_note,
                        description=_describe(it),
                    )
                )
                cursor += it.minutes
                placed_it = True
                break
            wi += 1
        if not placed_it:
            # no window fits the whole item. Only a VIDEO may slice at the
            # last window's edge — a practice/test block overflows whole.
            leftover = cursor + it.minutes - ws[-1][1]
            if it.kind == "video" and leftover < it.minutes:
                place_min = it.minutes - leftover
                if place_min > 0:
                    placed.append(
                        Block(
                            kind=_block_kind(it),
                            subject=it.subject,
                            title=it.title,
                            start_min=cursor - first_start,
                            length=place_min,
                            video_id=it.video_id,
                            chunk=_chunk_for(it, place_min),
                            description=_describe(it),
                        )
                    )
                    cursor += place_min
                    plan.overflow = [_leftover(it, leftover, date)] + pending[i + 1 :]
                    plan.has_overflow = True
                    break
            plan.overflow = pending[i:]
            plan.has_overflow = True
            break
        # Rest after this block if there's a next item AND rest fits before w_end
        if i + 1 < len(pending):
            w_end = ws[wi][1]
            if cursor + REST_MIN <= w_end:
                placed.append(
                    Block(
                        kind="rest", subject="", title="Rest", start_min=cursor - first_start, length=REST_MIN
                    )
                )
                cursor += REST_MIN
        i += 1

    plan.blocks = placed
    plan.study_min = sum(b.length for b in placed if b.kind != "rest")
    plan.rest_min = sum(b.length for b in placed if b.kind == "rest")
    return plan


def _describe(it: QueueItem) -> str:
    if it.kind in ("practice", "test"):
        return "solving tests"
    d = it.title
    if it.chunk_note:
        d += f" ({it.chunk_note})"
    return d


# ------------------------------------------------------------- catch-up
def expand_with_catchup(
    scheduled_video_ids: list[int], track_videos: list[dict], statuses: dict[int, str]
) -> list[int]:
    """Given the scheduled video ids and the track's ordered videos, prepend
    the unwatched earlier videos of the same track (SPEC §7.2).

    `track_videos`: the track's videos in POSITION order (e.g. the section's
    videos). `statuses`: {video_id: 'watched'|'unwatched'|'skipped'}.
    'Earlier' means earlier in that position order — not by numeric id.
    Returns ordered ids: earlier unwatched first, then the still-unwatched
    scheduled ones (watched scheduled are shown, not planned).
    """
    order = {v["id"]: i for i, v in enumerate(track_videos)}
    sched = set(scheduled_video_ids)
    first_pos = min((order[v] for v in scheduled_video_ids if v in order), default=len(track_videos))
    earlier = [
        v["id"]
        for v in track_videos[:first_pos]
        if statuses.get(v["id"], "unwatched") == "unwatched" and v["id"] not in sched
    ]
    return earlier + [v for v in scheduled_video_ids if statuses.get(v, "unwatched") != "watched"]
