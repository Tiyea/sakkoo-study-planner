"""Diagnostics page + Export/Import JSON + .ics export (SPEC §12, Phase 6)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, Response

from .. import db, paths
from ..logging_setup import get, redact

log = get("diag")
router = APIRouter()


@router.get("/diagnostics", response_class=HTMLResponse)
def diagnostics(request: Request):
    return request.app.state.templates.TemplateResponse(
        request,
        "diagnostics.html",
        {
            "request": request,
            "errors": _recent_errors(),
            "log_size": _log_size(),
            "log_path": str(paths.LOG_PATH),
        },
    )


@router.get("/api/diagnostics/bundle")
def log_bundle() -> Response:
    """Export a redacted log bundle (no cookie/tokens/secret/phone)."""
    text = (
        paths.LOG_PATH.read_text(encoding="utf-8", errors="ignore")
        if paths.LOG_PATH.exists()
        else "(no log yet)"
    )
    redacted = redact(text)
    return Response(
        content=redacted.encode("utf-8"),
        media_type="text/plain",
        headers={"Content-Disposition": "attachment; filename=sakkoo-planner-log.txt"},
    )


def _recent_errors(n: int = 40) -> list[str]:
    if not paths.LOG_PATH.exists():
        return []
    out = []
    for line in paths.LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
        if " ERROR " in line or " WARNING " in line:
            out.append(redact(line))
    return out[-n:][::-1]


def _log_size() -> str:
    try:
        k = paths.LOG_PATH.stat().st_size // 1024
        return f"{k} KB"
    except OSError:
        return "0 KB"


# ------------------------------------------------------------- export/import
@router.get("/api/export")
def export_json() -> Response:
    """Statuses + settings + section maps — the student's manual work."""
    data = {"format_version": 2, "exported_at": datetime.now(ZoneInfo(paths.TIMEZONE)).isoformat()}
    with db.connect() as con:
        data["videos"] = [
            dict(r) for r in con.execute("SELECT id,course_id,status,note FROM videos").fetchall()
        ]
        data["settings"] = [
            dict(r)
            for r in con.execute("SELECT key,value FROM settings").fetchall()
            if _portable_key(r["key"])
        ]
        data["subject_course_map"] = [
            dict(r) for r in con.execute("SELECT * FROM subject_course_map").fetchall()
        ]
        data["section_map"] = [dict(r) for r in con.execute("SELECT * FROM section_map").fetchall()]
    return Response(
        content=json.dumps(data, ensure_ascii=False, indent=1),
        media_type="application/json",
        headers={"Content-Disposition": "attachment; filename=planner-export.json"},
    )


def _portable_key(key):
    return "token" not in key.lower() and not key.startswith(
        ("done_block_", "pdf_order_", "pdf_exercises_", "pdf_sha256_")
    )


@router.get("/api/export-database")
def export_database() -> Response:
    """Full validated SQLite snapshot. Keep private; includes study history."""
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / "backup.db"
        with db.connect() as current, db.connect(file) as backup:
            current.backup(backup)
            if backup.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Database integrity check failed.")
        return Response(
            file.read_bytes(),
            media_type="application/vnd.sqlite3",
            headers={"Content-Disposition": "attachment; filename=sakkoo-planner-backup.db"},
        )


@router.post("/api/import-json")
async def import_json(request: Request, file: UploadFile = File(...)):
    try:
        data = json.loads(await file.read())
        if not isinstance(data, dict) or data.get("format_version", 1) not in (1, 2):
            raise ValueError("Use a supported planner JSON export.")
        for table in ("videos", "settings", "subject_course_map", "section_map"):
            if not isinstance(data.get(table, []), list) or not all(
                isinstance(item, dict) for item in data.get(table, [])
            ):
                raise ValueError(f"Invalid {table} in backup.")
        db.backup_db()
        videos = settings = mappings = skipped = 0
        with db.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            for v in data.get("videos", []):
                vid, status = v["id"], v.get("status", "unwatched")
                if type(vid) is not int or status not in ("unwatched", "watched", "skipped"):
                    raise ValueError("Invalid video status in backup.")
                current = con.execute("SELECT course_id FROM videos WHERE id=?", (vid,)).fetchone()
                if not current or (v.get("course_id") is not None and v["course_id"] != current[0]):
                    skipped += 1
                    continue
                con.execute("UPDATE videos SET status=?,note=? WHERE id=?", (status, v.get("note"), vid))
                db.clear_watch_credit(vid, con)
                videos += 1
            for setting in data.get("settings", []):
                key, value = setting["key"], setting["value"]
                if not isinstance(key, str) or not isinstance(value, str):
                    raise ValueError("Invalid setting in backup.")
                if not _portable_key(key):
                    skipped += 1
                    continue
                if key.startswith(("vwatched_", "vwatch_content_")):
                    vid = int(key.rsplit("_", 1)[-1])
                    if not con.execute("SELECT 1 FROM videos WHERE id=?", (vid,)).fetchone():
                        skipped += 1
                        continue
                    if key.startswith("vwatched_") and int(value) < 0:
                        raise ValueError("Invalid watch credit in backup.")
                    if key.startswith("vwatch_content_"):
                        from ..planner import progress

                        if progress.read(value) is None:
                            raise ValueError("Invalid content-time credit in backup.")
                con.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key)"
                    " DO UPDATE SET value=excluded.value",
                    (key, value),
                )
                settings += 1
            for item in data.get("subject_course_map", []):
                if not con.execute("SELECT 1 FROM courses WHERE id=?", (item["course_id"],)).fetchone():
                    skipped += 1
                    continue
                con.execute(
                    "INSERT INTO subject_course_map(subject,course_id,manual) VALUES(?,?,?) "
                    "ON CONFLICT(subject) DO UPDATE SET course_id=excluded.course_id,manual=excluded.manual",
                    (item["subject"], item["course_id"], item.get("manual", 0)),
                )
                mappings += 1
            for item in data.get("section_map", []):
                if not con.execute(
                    "SELECT 1 FROM sections WHERE id=? AND course_id=?",
                    (item["section_id"], item["course_id"]),
                ).fetchone():
                    skipped += 1
                    continue
                con.execute(
                    "INSERT INTO section_map(course_id,map_type,pattern,section_id) VALUES(?,?,?,?) "
                    "ON CONFLICT(course_id,map_type,pattern) DO UPDATE SET section_id=excluded.section_id",
                    (item["course_id"], item["map_type"], item["pattern"], item["section_id"]),
                )
                mappings += 1
    except (ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        log.warning("JSON import rolled back: %s", type(exc).__name__)
        return _msg(request, "error", "JSON import failed. No progress or settings changed.")
    return _msg(
        request,
        "ok",
        f"Imported {videos} statuses, {settings} settings and {mappings} mappings. "
        f"Skipped {skipped} nonportable or unmatched records.",
    )


# ------------------------------------------------------------- .ics export
@router.post("/api/plan/ics")
def export_ics(request: Request, plan_day_id: int = Form(...)):
    """Manual escape hatch: write the plan to an .ics file (does NOT sync)."""
    from ..planner import push as pm

    blocks = [b for b in pm._day_blocks(plan_day_id) if not b["overflow"]]
    with db.connect() as con:
        plan = con.execute(
            "SELECT d.status,p.active FROM plan_days d LEFT JOIN pdf_plans p ON p.day_id=d.id WHERE d.id=?",
            (plan_day_id,),
        ).fetchone()
    if not plan or plan["status"] not in ("confirmed", "pushed") or plan["active"] == 0:
        return _msg(request, "error", "Open the current confirmed plan to export it.")
    date_iso, ws = pm._day_date(plan_day_id), pm._day_ws(plan_day_id)
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Sakkoo Planner//EN", "CALSCALE:GREGORIAN"]
    for b in blocks:
        kw, start, end = pm.event_payload(b, date_iso, ws)
        # TZID keeps the wall-clock time in Asia/Tehran when imported elsewhere
        lines += [
            "BEGIN:VEVENT",
            f"UID:{plan_day_id}-{b.get('id', 0)}@sakkoo-planner",
            f"SUMMARY:{kw['summary']}",
            f"DESCRIPTION:{kw['description'].replace(chr(10), ' ')}",
            f"DTSTART;TZID={paths.TIMEZONE}:{start.strftime('%Y%m%dT%H%M%S')}",
            f"DTEND;TZID={paths.TIMEZONE}:{end.strftime('%Y%m%dT%H%M%S')}",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return Response(
        content="\r\n".join(lines).encode("utf-8"),
        media_type="text/calendar",
        headers={"Content-Disposition": f"attachment; filename=plan-{date_iso}.ics"},
    )


def _msg(request, kind, message):
    return request.app.state.templates.TemplateResponse(
        request, "partials/message.html", {"request": request, "kind": kind, "message": message}
    )
