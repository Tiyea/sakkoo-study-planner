"""Sync routes use background state, truthful results and explicit scope.

All application imports happen after patching the database/backup paths:
app.main creates an app (and initializes SQLite) at import time.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app import db, paths


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "DB_PATH", tmp_path / "planner.db")
    monkeypatch.setattr(paths, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(paths, "COOKIE_FILE", tmp_path / "no-cookie.txt")
    db.init_db()

    from app.api import library_routes, sakkoo_routes
    from app.main import create_app

    library_routes._sync_thread = None
    library_routes._sync_result = None
    library_routes._sync_running = False
    library_routes._sync_lock = threading.Lock()
    # Never construct a real cookie-reading client, even for the preflight.
    monkeypatch.setattr(
        library_routes, "SakkooClient_for_sync", Mock(return_value=SimpleNamespace(has_cookie=True))
    )
    monkeypatch.setattr(library_routes.sync_mod, "sync_all", Mock())
    monkeypatch.setattr(sakkoo_routes, "SakkooClient", Mock())
    with TestClient(create_app()) as test_client:
        yield test_client
    worker = library_routes._sync_thread
    if worker is not None:
        worker.join(timeout=5)
        assert not worker.is_alive(), "Sync worker must finish before temp DB paths are restored"
    library_routes._sync_thread = None
    library_routes._sync_result = None
    library_routes._sync_running = False


def _routes():
    from app.api import library_routes

    return library_routes


def _result(*, course_ids=None, courses=None, **kwargs):
    from app.sakkoo.sync import SyncResult

    return SyncResult(
        started_at="2026-12-07T10:00:00+03:30",
        finished_at="2026-12-07T10:01:00+03:30",
        course_ids=course_ids,
        courses=courses or [],
        **kwargs,
    )


def _course(course_id=260, **kwargs):
    from app.sakkoo.sync import CourseSyncResult

    return CourseSyncResult(course_id=course_id, title=f"Course {course_id}", **kwargs)


def _done(client, path="/api/sync"):
    response = client.post(path)
    assert response.status_code == 200
    worker = _routes()._sync_thread
    assert worker is not None
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert not _routes()._sync_running
    response = client.get("/api/sync/status")
    assert response.status_code == 200
    return response


def test_top_level_failure_has_error_and_real_timestamps(client):
    from app.sakkoo.client import SakkooError

    routes = _routes()
    routes.sync_mod.sync_all.side_effect = SakkooError("Package layout not recognized.")
    response = _done(client)
    result = routes._sync_result
    assert "Sync failed" in response.text
    assert "Package layout not recognized." in response.text
    assert 'class="msg ok"' not in response.text
    assert result.error == "Package layout not recognized."
    start = datetime.fromisoformat(result.started_at)
    finish = datetime.fromisoformat(result.finished_at)
    assert finish >= start
    assert start.utcoffset().total_seconds() == 12600
    assert finish.utcoffset().total_seconds() == 12600
    assert db.get_setting("last_sync") is None


def test_top_level_expiry_prompts_for_cookie(client):
    from app.sakkoo.client import SessionExpired

    _routes().sync_mod.sync_all.side_effect = SessionExpired()
    response = _done(client, "/api/sync?course_id=260")
    assert "Sakkoo session expired" in response.text
    assert "fresh cookie" in response.text
    assert "selected course" in response.text
    assert "260 only" in response.text
    assert 'class="msg ok"' not in response.text
    assert _routes()._sync_result.session_expired
    assert _routes()._sync_result.error
    datetime.fromisoformat(_routes()._sync_result.finished_at)


def test_unexpected_failure_is_sanitized_and_worker_can_retry(client, caplog):
    routes = _routes()
    routes.sync_mod.sync_all.side_effect = RuntimeError("private server internals")
    response = _done(client)
    assert "unexpected error" in response.text
    assert "private server internals" not in response.text
    assert "Diagnostics" in response.text
    assert 'class="msg ok"' not in response.text
    assert any(r.exc_info for r in caplog.records if "Unexpected library sync" in r.message)
    routes.sync_mod.sync_all.side_effect = None
    routes.sync_mod.sync_all.return_value = _result(courses=[_course()])
    assert 'class="msg ok"' in _done(client).text


def test_partial_result_shows_course_error_not_green_success(client):
    _routes().sync_mod.sync_all.return_value = _result(
        courses=[_course(140), _course(error="Sidebar metadata did not match the course.")]
    )
    response = _done(client)
    assert "Sync partially completed" in response.text
    assert "Sidebar metadata did not match the course." in response.text
    assert "not confirmed up to date" in response.text
    assert 'class="msg ok"' not in response.text
    assert db.get_setting("last_sync") is None


def test_all_courses_failed_is_failure(client):
    _routes().sync_mod.sync_all.return_value = _result(courses=[_course(error="Course unavailable.")])
    response = _done(client)
    assert "Sync failed" in response.text
    assert "Course unavailable." in response.text
    assert 'class="msg ok"' not in response.text


def test_mid_sync_expiry_not_success(client):
    _routes().sync_mod.sync_all.return_value = _result(
        courses=[_course(140), _course(error="Session expired mid-sync.")], session_expired=True
    )
    response = _done(client)
    assert "Sakkoo session expired" in response.text
    assert "Session expired mid-sync." in response.text
    assert 'class="msg ok"' not in response.text


@pytest.mark.parametrize("course_id", [None, 260])
def test_successful_unchanged_sync_passes_scope_and_checked_client(client, course_id):
    routes = _routes()
    scope = [course_id] if course_id else None
    routes.sync_mod.sync_all.return_value = _result(course_ids=scope, courses=[_course()])
    response = _done(client, "/api/sync" + (f"?course_id={course_id}" if course_id else ""))
    routes.sync_mod.sync_all.assert_called_once_with(
        client=routes.SakkooClient_for_sync.return_value, course_ids=scope
    )
    assert 'class="msg ok"' in response.text
    assert "nothing new" in response.text
    if course_id:
        assert "260 only" in response.text
        assert "Other courses were not refreshed" in response.text
        assert "library is up to date" not in response.text
    else:
        assert "full library" in response.text
        assert "library" in response.text


def test_successful_new_videos(client):
    _routes().sync_mod.sync_all.return_value = _result(courses=[_course(new_videos=3)])
    response = _done(client)
    assert "<b>3</b> new videos added" in response.text
    assert 'class="msg ok"' in response.text


def test_zero_courses_cannot_be_green_success(client):
    _routes().sync_mod.sync_all.return_value = _result()
    response = _done(client)
    assert "no courses were synced" in response.text
    assert 'class="msg ok"' not in response.text


def test_cookie_missing_does_not_start_worker(client):
    routes = _routes()
    routes.SakkooClient_for_sync.return_value.has_cookie = False
    response = client.post("/api/sync?course_id=260")
    assert "No Sakkoo cookie saved" in response.text
    routes.sync_mod.sync_all.assert_not_called()
    assert routes._sync_thread is None
    assert not routes._sync_running


@pytest.mark.parametrize("course_id", ["0", "-1", "bad"])
def test_invalid_course_id_rejected(client, course_id):
    assert client.post(f"/api/sync?course_id={course_id}").status_code == 422
    _routes().sync_mod.sync_all.assert_not_called()


def test_only_one_sync_in_flight(client):
    routes = _routes()
    entered, release = threading.Event(), threading.Event()

    def wait_for_release(**kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return _result(course_ids=[260], courses=[_course()])

    routes.sync_mod.sync_all.side_effect = wait_for_release
    try:
        assert client.post("/api/sync?course_id=260").status_code == 200
        assert entered.wait(timeout=5)
        first_worker = routes._sync_thread
        response = client.post("/api/sync")
        assert "Sync in progress" in response.text
        assert routes._sync_thread is first_worker
        assert routes.sync_mod.sync_all.call_count == 1
        assert "Sync in progress" in client.get("/api/sync/status").text
    finally:
        release.set()
        routes._sync_thread.join(timeout=5)
    assert "260 only" in client.get("/api/sync/status").text


def test_idle_status_does_not_poll_forever(client):
    response = client.get("/api/sync/status")
    assert "No sync is running" in response.text
    assert "hx-trigger" not in response.text


@pytest.mark.parametrize(
    "metadata",
    [
        {"finished_at": "2026-12-07T12:00:00+03:30", "courses": 0},
        {"finished_at": "2026-12-07T12:00:00+03:30", "courses": 1, "successful": False},
        {"finished_at": "2026-12-07T12:00:00+03:30", "courses": 1, "error": "failure"},
    ],
)
def test_invalid_last_sync_hidden(client, metadata):
    db.set_setting("last_sync", json.dumps(metadata))
    assert "last successful sync" not in client.get("/library").text


def test_legacy_scoped_last_sync_is_not_library_freshness(client):
    db.set_setting(
        "last_sync",
        json.dumps(
            {
                "finished_at": "2026-12-07T12:00:00+03:30",
                "courses": 1,
                "course_ids": [260],
            }
        ),
    )
    response = client.get("/library")
    assert "last successful sync" not in response.text


def test_successful_library_last_sync_label(client):
    db.set_setting(
        "last_sync",
        json.dumps({"finished_at": "2026-12-07T12:00:00+03:30", "courses": 19, "course_ids": None}),
    )
    assert "last successful sync 2026-12-07 12:00" in client.get("/library").text


def test_library_exposes_separate_selected_course_button(client):
    with db.connect() as con:
        con.execute("INSERT INTO courses(id,title) VALUES(260,'Chemistry')")
        con.execute("INSERT INTO videos(id,course_id,position,title,minutes) VALUES(1,260,1,'Video',45)")
    soup = BeautifulSoup(client.get("/library?course=260").text, "html.parser")
    assert soup.select_one("#sync-btn")["hx-post"] == "/api/sync"
    selected_button = soup.select_one("#sync-course-btn")
    assert selected_button.get_text(strip=True) == "Sync selected course"
    assert "course_id=" in selected_button["hx-on::config-request"]
    assert soup.select_one("#fcourse option[selected]")["value"] == "260"


@pytest.mark.parametrize("empty", [False, True])
def test_package_preview_never_updates_saved_library(client, empty):
    from app.api import sakkoo_routes

    cards = [] if empty else [SimpleNamespace(id=260, title="Preview", teacher=None, listed_minutes=90)]
    sakkoo_routes.SakkooClient.return_value.fetch_package.return_value = cards
    before = paths.DB_PATH.read_bytes()
    response = client.get("/api/sakkoo/package")
    assert response.status_code == 200
    assert "No saved courses or videos were updated" in response.text
    assert paths.DB_PATH.read_bytes() == before
    assert not list(paths.BACKUP_DIR.glob("*.db"))
    _routes().sync_mod.sync_all.assert_not_called()
    if empty:
        assert 'class="msg ok"' not in response.text
        assert "found no courses" in response.text
    else:
        assert "Package preview" in response.text
        assert "1 courses found" in response.text
        assert "Library → Sync library" in response.text


def test_setup_labels_package_as_preview(client):
    from app.api import sakkoo_routes

    # Rendering Setup checks local Google status only; don't even read real secrets.
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(
            sakkoo_routes.gcal,
            "status",
            lambda: {"has_client_secret": False, "has_token": False, "calendar_id": None},
        )
        response = client.get("/setup")
    assert "Preview package courses" in response.text
    assert "Preview only" in response.text
    assert "19 courses" not in response.text
    assert "Library → Sync library" in response.text
