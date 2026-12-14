"""Planner engine tests — SPEC §7: 90-min cap, Rest events, overflow, carryover."""

from __future__ import annotations

from app.planner.engine import (
    QueueItem,
    build_day,
    build_day_windows,
    expand_with_catchup,
    video_block_length,
)


def vid(i, title, minutes, subject="Physics"):
    return QueueItem(kind="video", subject=subject, video_id=i, title=title, minutes=minutes)


def prac(subject, minutes):
    return QueueItem(kind="practice", subject=subject, title="solving tests", minutes=minutes)


class TestBlockLength:
    def test_speed_and_flat_extra(self):
        # ceil(120/1.5)=80 + 12 = 92
        assert video_block_length(120, 1.5, ("flat", 12)) == 92

    def test_percent_extra(self):
        assert video_block_length(100, 1.0, ("percent", 20)) == 100 + 20

    def test_zero_speed_safe(self):
        assert video_block_length(60, 0, ("flat", 0)) == 60


class TestBuildDay:
    def test_blocks_fit_in_window(self):
        items = [vid(1, "a", 60), vid(2, "b", 40)]
        # window 13:00-15:00 = 120 min study; 60+15+40 = 115 fits
        p = build_day("2026-11-07", items, 13 * 60, 15 * 60)
        kinds = [b.kind for b in p.blocks]
        assert kinds == ["video", "rest", "video"]
        assert not p.has_overflow
        assert p.rest_min == 15

    def test_no_trailing_rest(self):
        items = [vid(1, "a", 60)]
        p = build_day("x", items, 0, 120)
        assert [b.kind for b in p.blocks] == ["video"]  # no rest after last

    def test_rest_between_every_block(self):
        items = [vid(1, "a", 30), vid(2, "b", 30), vid(3, "c", 30)]
        p = build_day("x", items, 0, 200)
        rests = [b for b in p.blocks if b.kind == "rest"]
        assert len(rests) == 2  # between 3 blocks

    def test_split_over_90(self):
        items = [vid(1, "long", 200)]
        p = build_day("x", items, 0, 400)
        chunks = [b for b in p.blocks if b.kind == "video"]
        assert all(b.length <= 90 for b in chunks)
        assert [b.chunk for b in chunks] == ["part 1/3", "part 2/3", "part 3/3"]

    def test_overflow_flagged(self):
        items = [vid(1, "a", 60), vid(2, "b", 60), vid(3, "c", 60)]
        # window 130: a(60)+rest(15)+b(60)=135>130 -> only a fits; b,c overflow
        p = build_day("x", items, 0, 130)
        assert p.has_overflow
        assert [it.video_id for it in p.overflow] == [2, 3]
        # but a slightly wider window lets b through
        p2 = build_day("x", items, 0, 200)
        assert [it.video_id for it in p2.overflow] == [3]

    def test_carry_order_preserved(self):
        # catch-up: earlier unwatched then scheduled — order kept
        items = [vid(9, "p9", 30), vid(10, "p10", 30), vid(11, "p11", 30)]
        p = build_day("x", items, 0, 200)
        assert [b.video_id for b in p.blocks if b.kind == "video"] == [9, 10, 11]

    def test_practice_not_split(self):
        items = [prac("Physics", 150)]  # long PDF slot stays whole
        p = build_day("x", items, 0, 300)
        assert len([b for b in p.blocks if b.kind == "practice"]) == 1

    def test_slot_positions(self):
        items = [vid(1, "a", 45), vid(2, "b", 45)]
        p = build_day("x", items, 13 * 60, 16 * 60)
        blocks = [b for b in p.blocks if b.kind == "video"]
        assert blocks[0].start_min == 0
        assert blocks[1].start_min == 45 + 15  # after a + rest


class TestCatchup:
    def test_prepends_earlier_unwatched(self):
        # p9,p10 unwatched, schedule says p11,p12 -> p9,p10,p11,p12
        track = [{"id": i} for i in (9, 10, 11, 12, 13)]
        statuses = {9: "unwatched", 10: "unwatched", 11: "unwatched", 12: "unwatched"}
        got = expand_with_catchup([11, 12], track, statuses)
        assert got == [9, 10, 11, 12]

    def test_watched_scheduled_not_planned(self):
        track = [{"id": i} for i in (9, 10, 11)]
        statuses = {9: "watched", 10: "watched", 11: "watched"}
        got = expand_with_catchup([11], track, statuses)
        assert got == []  # scheduled already watched -> nothing planned

    def test_skipped_not_behind(self):
        track = [{"id": i} for i in (9, 10, 11)]
        statuses = {9: "skipped", 10: "unwatched", 11: "unwatched"}
        got = expand_with_catchup([11], track, statuses)
        assert 9 not in got  # skipped never counts as behind


class TestMultiWindow:
    def test_blocks_continue_across_gap(self):
        items = [vid(1, "a", 120), vid(2, "b", 60)]
        p = build_day_windows("x", items, [(13 * 60, 16 * 60), (22 * 60, 24 * 60)])
        vids = [b for b in p.blocks if b.kind == "video"]
        assert all(b.length <= 90 for b in vids)
        assert p.study_min == 180

    def test_overflow_when_both_windows_full(self):
        items = [vid(1, "a", 100), vid(2, "b", 100), vid(3, "c", 100)]
        p = build_day_windows("x", items, [(13 * 60, 14 * 60), (15 * 60, 16 * 60)])
        assert p.has_overflow
        assert len(p.overflow) >= 1

    def test_no_rest_across_gap(self):
        items = [vid(1, "a", 45), vid(2, "b", 30)]
        p = build_day_windows("x", items, [(13 * 60, 14 * 60), (15 * 60, 16 * 60)])
        rests = [b for b in p.blocks if b.kind == "rest"]
        for r in rests:
            assert r.start_min + r.length <= 60


class TestPreviewClock:
    """The item table's end clock must come from the placed BLOCK, not the
    item's full unsplit minutes. A boundary slice ('part ~14m') otherwise
    displays an end past the window (the 19:10-for-18:45 bug)."""

    def test_end_uses_placed_block_length(self, monkeypatch):
        from app.api import planner_routes as pr
        from app.planner.engine import Block, DayPlan

        p = DayPlan(date="2026-11-13")
        p.blocks = [
            Block(kind="video", subject="Physics", title="v1", start_min=0, length=60, video_id=1),
            Block(kind="rest", subject="", title="Rest", start_min=60, length=15),
            Block(kind="video", subject="Physics", title="v2", start_min=75, length=14, video_id=2),
        ]
        p.day_items = [vid(1, "v1", 60), vid(2, "v2", 120)]  # v2 only 14m placed

        monkeypatch.setattr(pr, "_course_of", lambda b: 140)
        monkeypatch.setattr(pr.service, "video_label", lambda course, v: "")

        rows = pr._day_items_ctx(p)
        assert rows[1]["start"] == 75
        assert rows[1]["block_end"] == 89  # 75 + 14 placed, not 75 + 120
        assert rows[1]["block_end"] < rows[1]["start"] + rows[1]["minutes"]
        # base 780 (13:00) -> 13:00-14:00 and 14:15-14:29, well inside 18:45
        assert 780 + rows[1]["block_end"] == 14 * 60 + 29

    def test_whole_item_end_matches_minutes(self, monkeypatch):
        from app.api import planner_routes as pr
        from app.planner.engine import Block, DayPlan

        p = DayPlan(date="2026-11-13")
        p.blocks = [Block(kind="video", subject="P", title="v", start_min=0, length=45, video_id=1)]
        p.day_items = [vid(1, "v", 45)]
        monkeypatch.setattr(pr, "_course_of", lambda b: 0)
        monkeypatch.setattr(pr.service, "video_label", lambda course, v: "")

        row = pr._day_items_ctx(p)[0]
        assert row["block_end"] == row["start"] + row["minutes"] == 45

    def test_row_spans_all_of_the_items_blocks(self, monkeypatch):
        """An item split into parts owns several blocks. The row must span all
        of them, or a day that ends on 'part 2/2 · 7m' shows its last item
        ending at the end of 'part 1/2' — the missing 18:45 (live: a 270m
        window ran 14:15-18:45 while the last row read ...-18:23)."""
        from app.api import planner_routes as pr
        from app.planner.engine import Block, DayPlan

        p = DayPlan(date="2026-11-14")
        p.blocks = [
            Block(
                kind="video",
                subject="Physics",
                title="پلاس",
                start_min=174,
                length=74,
                video_id=3460,
                chunk="part 1/2",
            ),
            Block(kind="rest", subject="", title="Rest", start_min=248, length=15),
            Block(
                kind="video",
                subject="Physics",
                title="پلاس",
                start_min=263,
                length=7,
                video_id=3460,
                chunk="part 2/2 · 7m",
            ),
        ]
        p.day_items = [vid(3460, "پلاس", 147)]
        monkeypatch.setattr(pr, "_course_of", lambda b: 140)
        monkeypatch.setattr(pr.service, "video_label", lambda course, v: "")

        row = pr._day_items_ctx(p)[0]
        assert row["start"] == 174
        assert row["block_end"] == 270  # 263 + 7, the day's real end
        assert row["block_end"] == p.blocks[-1].start_min + p.blocks[-1].length
        assert [pt["chunk"] for pt in row["parts"]] == ["part 1/2", "part 2/2 · 7m"]
        # 270 offset from 14:15 -> 18:45, so the table now matches the day
        assert 14 * 60 + 15 + row["block_end"] == 18 * 60 + 45

    def test_resume_from_reports_the_watch_credit(self, monkeypatch, tmp_path):
        """A partially-watched video queues only its remainder, so the row
        says where to resume (the 8m-of-32m 'Garma' case)."""
        from app import db
        from app.api import planner_routes as pr
        from app.planner.engine import Block, DayPlan

        monkeypatch.setattr("app.paths.DB_PATH", tmp_path / "t.db")
        db.init_db(tmp_path / "t.db")
        db.set_setting("vwatched_2183", "8")

        p = DayPlan(date="2026-11-14")
        p.blocks = [
            Block(kind="video", subject="Physics", title="گرما", start_min=0, length=44, video_id=2183)
        ]
        p.day_items = [vid(2183, "گرما", 44)]
        monkeypatch.setattr(pr, "_course_of", lambda b: 140)
        monkeypatch.setattr(pr.service, "video_label", lambda course, v: "")

        row = pr._day_items_ctx(p)[0]
        assert row["resume_from"] == 8  # start the video at 8:00
        # a fresh video carries no resume hint
        p2 = DayPlan(date="2026-11-14")
        p2.blocks = [Block(kind="video", subject="P", title="v", start_min=0, length=45, video_id=1)]
        p2.day_items = [vid(1, "v", 45)]
        assert pr._day_items_ctx(p2)[0]["resume_from"] == 0


class TestPlanTotals:
    def test_totals_sum_days(self, monkeypatch):
        from app.api import planner_routes as pr

        items = [vid(1, "a", 120), vid(2, "b", 60)]
        plans = []
        for i, d in enumerate(("d1", "d2")):
            p = build_day(d, items[: i + 1], 780, 900)
            plans.append((i, p))
        win = [(780, 900)]
        ctx = pr._plan_ctx(plans, win)
        totals = pr._plan_totals(plans, win)
        assert totals["days"] == 2
        assert totals["windows"] == 2
        assert totals["win_min"] == 240
        assert totals["study_min"] == sum(p.study_min for _, p in plans)
        assert ctx[0]["win_min"] == 120
        assert ctx[0]["win_label"] == "13:00–15:00"

    def test_multi_window_label_and_len(self):
        from app.api import planner_routes as pr

        plans = [(0, build_day_windows("d", [vid(1, "a", 60)], [(780, 1020), (1320, 1440)]))]
        ctx = pr._plan_ctx(plans, [(780, 1020), (1320, 1440)])
        assert ctx[0]["win_min"] == 360
        assert ctx[0]["win_label"] == "13:00–17:00 + 22:00–24:00"


class TestSplitRespectsBaseMinutes:
    """The 90-min cap applies to the WATCHABLE minutes, not planned minutes.
    Planned = base + speed/extra padding; splitting the total put padding into
    both halves and left a 7m 'part 2/2' sliver when the window ran out
    (live: 135m video +12m -> 74+73 -> 74 + slice 7). Padding rides the last
    chunk, so 135+12 = 68+79."""

    def test_padding_rides_last_chunk(self):
        from app.planner.engine import QueueItem, _split

        it = QueueItem(kind="video", subject="P", video_id=1, title="v", minutes=147, base_minutes=135)
        chunks = _split([it])
        assert [c.minutes for c in chunks] == [68, 79]  # 68+67 watchable +12 on last
        assert sum(c.minutes for c in chunks) == 147

    def test_no_base_minutes_falls_back_to_total(self):
        # callers that don't set base_minutes split as before
        from app.planner.engine import QueueItem, _split

        it = QueueItem(kind="video", subject="P", video_id=1, title="v", minutes=150)
        chunks = _split([it])
        assert sum(c.minutes for c in chunks) == 150
        assert all(c.minutes <= 90 for c in chunks)

    def test_undersized_window_no_sliver(self):
        # 147m in a 270m day: part 1 (68) + rest + part 2 (79) both fit whole
        from app.planner.engine import QueueItem, build_day

        it = QueueItem(kind="video", subject="P", video_id=1, title="v", minutes=147, base_minutes=135)
        p = build_day("d", [it], 0, 270)
        vids = [b for b in p.blocks if b.kind == "video"]
        assert [b.length for b in vids] == [68, 79]
        assert not p.has_overflow

    def test_leftover_keeps_base_proportion(self):
        # a sliced item's carry keeps a scaled base so a re-split stays sane
        from app.planner.engine import QueueItem, build_day

        it = QueueItem(kind="video", subject="P", video_id=1, title="v", minutes=147, base_minutes=135)
        p = build_day("d", [it], 0, 100)  # 68 + rest 15 + 17 slice = 100
        lo = p.overflow[0]
        assert lo.minutes == 62  # the rest of part 2/2
        assert lo.base_minutes == 62  # 79m chunk was 67 watchable + 12 padding
        # placed + carried still equals the planned total
        placed = sum(b.length for b in p.blocks if b.kind != "rest")
        assert placed + lo.minutes == 147
