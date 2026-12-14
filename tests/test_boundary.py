"""Boundary-chunk tests: videos split at window edge, leftover carries over
as a part-tracked QueueItem — no item lost, no time invented.
"""

from __future__ import annotations

from app.planner.engine import (
    QueueItem,
    build_day,
    build_day_windows,
)


def vid(i, minutes, subject="P", test_min=0):
    return QueueItem(
        kind="video", subject=subject, video_id=i, title=f"v{i}", minutes=minutes, test_min=test_min
    )


class TestBoundarySplit:
    def test_fills_window_exactly(self):
        # 3 videos: 65, 44, 90 — window 225m fits 65+15+44+15+86 (v3 splits)
        p = build_day("x", [vid(1, 65), vid(2, 44), vid(3, 90)], 900, 1125)
        used = p.study_min + p.rest_min
        assert used == 225  # every minute of the window used
        assert p.blocks[-1].end_min == 225  # ends exactly at window end

    def test_leftover_is_carry_item(self):
        p = build_day("x", [vid(1, 65), vid(2, 44), vid(3, 90)], 900, 1125)
        assert len(p.overflow) == 1
        lo = p.overflow[0]
        assert lo.video_id == 3
        assert lo.minutes == 4  # 90 - 86 placed
        assert lo.carry_from == "x"  # tracks which day it carried from
        assert "part" in lo.chunk_note

    def test_carry_item_leads_next_day(self):
        # day1 places v3 partly; day2 should start with its leftover
        its = [vid(1, 65), vid(2, 44), vid(3, 90)]
        p1 = build_day("d1", its, 900, 1125)
        assert len(p1.overflow) == 1
        # feed the carry into day 2
        p2 = build_day("d2", p1.overflow + [vid(4, 60)], 780, 900)
        assert p2.blocks[0].video_id == 3
        assert p2.blocks[0].length == 4  # resumes the leftover, not a fresh v3

    def test_no_time_invented(self):
        # sum of placed + leftover minutes == sum of input minutes
        items = [vid(1, 65), vid(2, 44), vid(3, 90)]
        total = sum(i.minutes for i in items)
        p = build_day("x", items, 900, 1125)
        placed = sum(b.length for b in p.blocks if b.kind != "rest")
        leftover = sum(i.minutes for i in p.overflow)
        assert placed + leftover == total

    def test_partial_chunk_not_double_counted(self):
        # a 44m video split across two days totals 44m, not more
        p1 = build_day("d1", [vid(1, 30), vid(2, 44), vid(3, 44)], 780, 900)
        # window 120m: v1 30+rest 15+v2 44 = 89; v3 44 can't fit -> 31 placed, 13 left
        lo = p1.overflow[0]
        placed_v3 = sum(b.length for b in p1.blocks if b.video_id == 3)
        assert placed_v3 + lo.minutes == 44  # no more, no less

    def test_nothing_fits_all_overflows(self):
        # window smaller than the first chunk -> a part of it still fits
        p = build_day("x", [vid(1, 200)], 780, 800)
        assert p.has_overflow
        # a 200m video splits into 3 chunks; the 20m window takes a 20m slice
        # of chunk 1, and chunk 2+3 carry whole
        assert len(p.blocks) == 1
        assert p.blocks[0].length == 20
        assert len(p.overflow) == 3
        # no time invented: 20 placed + 47+67+66 carried = 200
        assert 20 + sum(i.minutes for i in p.overflow) == 200

    def test_multiday_carry_chain(self):
        # the same video can carry across several days — chain links
        items = [vid(1, 300)]  # 300m video, windows 100m/day
        cur = items
        placed_total = 0
        for day in range(3):
            p = build_day(f"d{day}", cur, 0, 100)
            placed_total += sum(b.length for b in p.blocks if b.kind != "rest")
            cur = p.overflow
        # 300m split: each 100m day takes 85m study +15m rest; remainder carries
        assert cur  # still something left after 3 days
        assert placed_total + sum(i.minutes for i in cur) == 300

    def test_practice_and_test_never_split(self):
        # only VIDEO chunks may slice at the boundary. A practice/test block
        # is a fixed-duration activity — it must overflow whole, not become
        # a meaningless 'part ~Nm' fragment.
        items = [
            vid(1, 80),
            QueueItem(kind="practice", subject="P", title="solving tests", minutes=60),
        ]
        # 80 fits, rest 15 -> 95 used; practice 60 doesn't fit in remaining 25
        p = build_day("x", items, 0, 120)
        assert [b.kind for b in p.blocks] == ["video", "rest"]
        assert p.overflow and p.overflow[0].kind == "practice"
        assert p.overflow[0].minutes == 60  # whole, not a fragment

    def test_carried_test_block_never_splits(self):
        # a carried 'test' (drill) item overflowing the next window stays whole
        items = [
            vid(1, 100),
            QueueItem(kind="test", subject="P", video_id=1, title="solving tests", minutes=30),
        ]
        # 100m video -> 2 parts (50/50). window 130: p1 50+rest15+p2 50 =115,
        # test 30 won't fit -> must carry whole, not split 15/15
        p = build_day("x", items, 0, 130)
        assert all(b.kind != "test" for b in p.blocks)
        assert p.overflow and p.overflow[0].kind == "test"
        assert p.overflow[0].minutes == 30

    def test_practice_never_splits_multi_window(self):
        items = [
            vid(1, 90),
            QueueItem(kind="practice", subject="P", title="solving tests", minutes=60),
        ]
        # window1 90m: video 90 fills it exactly -> practice jumps to window2
        # window2 only 40m < practice 60 -> overflow whole, no fragment placed
        p = build_day_windows("x", items, [(0, 90), (200, 240)])
        practice_placed = [b for b in p.blocks if b.kind == "practice"]
        assert not practice_placed  # never a partial practice block
        assert p.overflow and p.overflow[0].kind == "practice"
        assert p.overflow[0].minutes == 60


class TestChunkLabels:
    """A slice of a 'part i/n' must NOT reuse the bare label — otherwise two
    different fragments of the same part (placed today + carried to tomorrow)
    show identical labels."""

    def test_slice_of_part_gets_size_suffix(self):
        # 200m video -> parts 67/67/66. Window 200: p1 67+rest15+p2 67 =149,
        # then part 3/3 (66) splits: 36 placed / 30 carried. The two pieces
        # must be distinguishable.
        p = build_day("x", [vid(1, 200)], 0, 185)
        placed_last = p.blocks[-1]
        carried = p.overflow[0]
        assert placed_last.chunk != carried.chunk_note  # never the same label twice
        assert "part 3/3" in placed_last.chunk
        assert "part 3/3" in carried.chunk_note

    def test_whole_part_keeps_bare_label(self):
        # a part that fits whole keeps 'part i/n' with no suffix
        p = build_day("x", [vid(1, 200)], 0, 90)
        assert p.blocks[0].chunk == "part 1/3"

    def test_resplit_slice_keeps_parent_label(self):
        # a carried slice re-split next day prefixes the parent label,
        # not a fresh 'part 1/n'
        carry = QueueItem(
            kind="video", subject="P", video_id=1, title="v", minutes=120, chunk_note="part 2/4 · 120m"
        )
        p = build_day("x", [carry], 0, 300)
        labels = [b.chunk for b in p.blocks if b.kind == "video"]
        assert all(lab.startswith("part 2/4") for lab in labels)
        assert all("part 1/" not in lab.split(" · ")[0] for lab in labels)


class TestMultiWindowBoundary:
    def test_second_window_gets_the_leftover(self):
        # v1 65, v2 44, v3 90 — window1 fills through v2, v3 to window2
        its = [vid(1, 65), vid(2, 44), vid(3, 90)]
        p = build_day_windows("x", its, [(900, 1125), (1320, 1440)])
        assert any(b.start_min >= 1320 - 900 for b in p.blocks)  # second window used

    def test_multi_window_boundary_split(self):
        # a video longer than the last window's leftover splits there
        its = [vid(1, 65), vid(2, 44), vid(3, 90), vid(4, 120)]
        p = build_day_windows("x", its, [(900, 1125), (1320, 1380)])
        # v3 splits at the multi-window boundary: 60 placed in window2's
        # leftover, 30 carried; v4 (120m) splits too: 60+60 carried
        assert p.has_overflow
        ovs = [o.video_id for o in p.overflow]
        assert ovs[:2] == [3, 4] or ovs[0] == 3
        assert any(i.minutes == 30 for i in p.overflow if i.video_id == 3)
