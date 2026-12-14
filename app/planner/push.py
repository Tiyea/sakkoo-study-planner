"""Push confirmed plans to the 'Sakkoo Study' Google Calendar (SPEC §8, Phase 5).

Hard rules:
- only create/update/delete events carrying extendedProperties.private
  .sakkooPlanner='1' AND whose id is in gcal_events — never touch others;
- before first push: a dry-run summary the student confirms;
- events: title '<Subject> -s' (Rest for rest blocks), description = video
  title (+part i/n) prefixed with the video's 'Y10 ch3 p4' label, or
  'solving tests', popup reminder at 0 min, stable per-event colorId; ids stored
  in gcal_events for the re-plan delete.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from .. import db
from ..gcal import client as gcal
from ..logging_setup import get
from ..paths import TIMEZONE
from . import service

log = get("gcal.push")

TZ = ZoneInfo(TIMEZONE)
PREVIEW_KEY = secrets.token_bytes(32)


def block_dt(date_iso: str, window_start_min: int, offset_min: int) -> datetime:
    d = datetime.fromisoformat(date_iso)
    base = d.replace(tzinfo=TZ) + timedelta(minutes=window_start_min)
    return base + timedelta(minutes=offset_min)


def event_payload(block: dict, date_iso: str, ws_min: int):
    """Return (kwargs, start, end) for one plan block."""
    start = block_dt(date_iso, ws_min, block["start_min"])
    end = block_dt(date_iso, ws_min, block["start_min"] + block["length_min"])
    if block["block_type"] == "rest":
        kw = dict(summary="Rest", description="", reminder=False, color_id=None)
    else:
        desc = "solving tests" if block["block_type"] == "practice" else (block["description"] or "")
        # video blocks carry their 'Y10 ch3 p4' label as a description prefix
        # so the calendar row is identifiable at a glance (title stays
        # '<Subject> -s' — labels never go in the summary).
        if block["block_type"] == "video":
            label = _video_label(block)
            if label:
                desc = f"{label} — {desc}" if desc else label
        kw = dict(
            summary=f"{block['subject']} -s",
            description=desc,
            reminder=True,
            color_id=block.get("color_id"),
        )
    return kw, start, end


def _video_label(block: dict) -> str:
    vid = block.get("video_id")
    return service.video_label_for(vid) if vid else ""


def color_for(_subject=None):
    return str(secrets.randbelow(11) + 1)


def prepared(day_id):
    """Reserve a retry-safe ID and an independent, stable color locally."""
    blocks = _day_blocks(day_id)
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        day = con.execute("SELECT status FROM plan_days WHERE id=?", (day_id,)).fetchone()
        if not day or day[0] not in ("confirmed", "pushed"):
            raise gcal.GCalError("Confirm this plan before previewing events.")
        pdf = con.execute("SELECT * FROM pdf_plans WHERE day_id=?", (day_id,)).fetchone()
        if pdf and not pdf["active"]:
            raise gcal.GCalError("This revision is archived. Open the current plan.")
        if (
            pdf
            and con.execute(
                "SELECT 1 FROM pdf_plans p JOIN plan_blocks b ON b.plan_day_id=p.day_id "
                "LEFT JOIN gcal_events e ON e.plan_block_id=b.id LEFT JOIN calendar_blocks c ON c.block_id=b.id "
                "JOIN plan_days prior ON prior.id=p.day_id "
                "WHERE prior.plan_date=(SELECT plan_date FROM plan_days WHERE id=?) "
                "AND p.day_id!=? AND (e.id IS NOT NULL OR c.attempted=1)",
                (day_id, day_id),
            ).fetchone()
        ):
            raise gcal.GCalError(
                "Clear the archived revision's Google events before pushing its replacement."
            )
        snapshot = json.loads(pdf["snapshot"]) if pdf else None
        for b in blocks:
            color = None
            if b["block_type"] != "rest":
                logical = f"block:{b['id']}"
                if snapshot:
                    task = snapshot["blocks"][b["position"]]
                    logical = json.dumps([pdf["week_id"], pdf["day"], task["key"], b["video_id"], b["chunk"]])
                con.execute("INSERT OR IGNORE INTO calendar_colors VALUES(?,?)", (logical, color_for()))
                color = con.execute(
                    "SELECT color_id FROM calendar_colors WHERE logical_key=?", (logical,)
                ).fetchone()[0]
            con.execute(
                "INSERT OR IGNORE INTO calendar_blocks(block_id,remote_id,color_id) VALUES(?,?,?)",
                (b["id"], uuid4().hex, color),
            )
            data = con.execute(
                "SELECT c.remote_id,c.color_id,(SELECT event_id FROM gcal_events WHERE "
                "plan_block_id=c.block_id LIMIT 1) AS synced FROM calendar_blocks c WHERE block_id=?",
                (b["id"],),
            ).fetchone()
            b.update(dict(data))
    return blocks


def dry_run(plan_day_id):
    all_blocks = prepared(plan_day_id)
    blocks = [b for b in all_blocks if not b["overflow"]]
    ref = json.dumps(
        [plan_day_id, [(b["id"], b["start_min"], b["length_min"], b["remote_id"]) for b in blocks]]
    )
    token = hmac.new(PREVIEW_KEY, ref.encode(), hashlib.sha256).hexdigest()
    return dict(
        count=len(blocks),
        skipped=len(all_blocks) - len(blocks),
        token=token,
        blocks=blocks,
        date=_day_date(plan_day_id),
        existing=sum(bool(b["synced"]) for b in blocks),
    )


def owned(event, block_id):
    tag = event.get("extendedProperties", {}).get("private", {})
    return tag.get("sakkooPlanner") == "1" and tag.get("block") == str(block_id)


def push_plan_day(plan_day_id, token):
    preview = dry_run(plan_day_id)
    if not token or not hmac.compare_digest(preview["token"], token):
        raise gcal.GCalError("Preview the dry-run before confirming this push.")
    if not preview["count"]:
        raise gcal.GCalError("No in-window events to push.")
    cal = gcal.ensure_calendar()
    created = failed = 0
    for b in preview["blocks"]:
        if b["synced"]:
            continue
        kw, start, end = event_payload(b, preview["date"], _day_ws(plan_day_id))
        with db.connect() as con:
            con.execute("UPDATE calendar_blocks SET attempted=1 WHERE block_id=?", (b["id"],))
        try:
            try:
                ev = gcal.create_event(
                    cal,
                    kw["summary"],
                    kw["description"],
                    start.isoformat(),
                    end.isoformat(),
                    reminder=kw["reminder"],
                    color_id=kw["color_id"],
                    event_id=b["remote_id"],
                    block_id=str(b["id"]),
                )
            except gcal.Conflict:
                ev = gcal.api("GET", f"/calendars/{cal}/events/{b['remote_id']}")
            if ev.get("id") != b["remote_id"] or not owned(ev, b["id"]):
                raise gcal.GCalError("Event identity or planner tag mismatch.")
            _store_event(plan_day_id, b["id"], ev["id"], start, end, kw["summary"])
            created += 1
        except gcal.GCalError as exc:
            failed += 1
            log.warning("Calendar push failed for block %s: %s", b["id"], exc)
    return dict(created=created, existing=preview["existing"], failed=failed, calendar_id=cal)


def _store_event(plan_day_id, block_id, event_id, start, end, summary):
    now = datetime.now(TZ).isoformat(timespec="seconds")
    with db.connect() as con:
        con.execute(
            "INSERT INTO gcal_events(event_id,plan_block_id,plan_day_id,start,end,"
            "summary,pushed_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE"
            " SET plan_block_id=excluded.plan_block_id,plan_day_id=excluded.plan_day_id,"
            " start=excluded.start,end=excluded.end,summary=excluded.summary,"
            " pushed_at=excluded.pushed_at",
            (event_id, block_id, plan_day_id, start.isoformat(), end.isoformat(), summary, now),
        )


def delete_plan_day_events(plan_day_id: int, calendar_id: str) -> int:
    """Re-plan: delete only OUR tagged events for this day (SPEC §8)."""
    with db.connect() as con:
        rows = con.execute(
            "SELECT event_id,plan_block_id FROM gcal_events WHERE plan_day_id=? UNION "
            "SELECT c.remote_id,c.block_id FROM calendar_blocks c JOIN plan_blocks b "
            "ON b.id=c.block_id WHERE b.plan_day_id=? AND c.attempted=1",
            (plan_day_id, plan_day_id),
        ).fetchall()
    n = 0
    for eid, bid in rows:
        try:
            event = gcal.api("GET", f"/calendars/{calendar_id}/events/{eid}")
            if event.get("id") != eid or not owned(event, bid):
                raise gcal.GCalError("Ownership check failed. Calendar event and local records retained.")
            gcal.delete_event(calendar_id, eid)
            n += 1
        except gcal.Missing:
            pass
        with db.connect() as con:
            con.execute("DELETE FROM gcal_events WHERE event_id=? AND plan_day_id=?", (eid, plan_day_id))
            con.execute("DELETE FROM calendar_blocks WHERE block_id=? AND remote_id=?", (bid, eid))
    return n


def read_back(plan_day_id: int, calendar_id: str) -> list[dict]:
    """Fetch this day's events now on Google (read-back view, SPEC §8)."""
    with db.connect() as con:
        rows = con.execute("SELECT event_id FROM gcal_events WHERE plan_day_id=?", (plan_day_id,)).fetchall()
    out = []
    for r in rows:
        try:
            ev = gcal.api("GET", f"/calendars/{calendar_id}/events/{r['event_id']}")
            out.append(
                {
                    "id": r["event_id"],
                    "summary": ev.get("summary"),
                    "start": ev.get("start", {}).get("dateTime"),
                    "html": ev.get("htmlLink"),
                }
            )
        except gcal.GCalError:
            out.append({"id": r["event_id"], "summary": "(gone)", "start": None, "html": None})
    return out


def _day_blocks(plan_day_id: int) -> list[dict]:
    with db.connect() as con:
        return [
            dict(r)
            for r in con.execute(
                "SELECT * FROM plan_blocks WHERE plan_day_id=? ORDER BY position", (plan_day_id,)
            ).fetchall()
        ]


def _day_date(plan_day_id: int) -> str:
    with db.connect() as con:
        r = con.execute("SELECT plan_date FROM plan_days WHERE id=?", (plan_day_id,)).fetchone()
    return r["plan_date"] if r else datetime.now(TZ).date().isoformat()


def _day_ws(plan_day_id: int) -> int:
    with db.connect() as con:
        r = con.execute("SELECT window_start FROM plan_days WHERE id=?", (plan_day_id,)).fetchone()
    if not r:
        return 13 * 60
    h, m = r["window_start"].split(":")[:2]
    return int(h) * 60 + int(m)
