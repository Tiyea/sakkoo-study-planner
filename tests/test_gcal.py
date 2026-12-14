"""Google event payload + connection-test result (mocked, no network)."""

from __future__ import annotations

from unittest.mock import patch

from app.gcal import client as gcal


class TestEventPayload:
    def _created_body(self, **over):
        captured = {}

        def fake_api(method, path, *, body=None, params=None, _retry=True):
            captured.update(body or {})
            return {"id": "evt1"}

        with patch.object(gcal, "api", side_effect=fake_api):
            gcal.create_event(
                "cal",
                "Physics -s",
                "جلسه ۱",
                "2026-11-07T13:00:00+03:30",
                "2026-11-07T14:00:00+03:30",
                **over,
            )
        return captured

    def test_title_exact_and_tagged(self):
        b = self._created_body()
        assert b["summary"] == "Physics -s"
        assert b["extendedProperties"]["private"]["sakkooPlanner"] == "1"
        assert b["reminders"]["overrides"] == [{"method": "popup", "minutes": 0}]
        assert b["reminders"]["useDefault"] is False
        assert "test" not in b["description"].lower()  # never write test counts

    def test_rest_event_no_reminder(self):
        captured = {}
        with patch.object(
            gcal, "api", side_effect=lambda m, p, **kw: captured.update(kw.get("body") or {}) or {"id": "e"}
        ):
            gcal.create_event(
                "cal", "Rest", "", "2026-11-07T14:00:00+03:30", "2026-11-07T14:15:00+03:30", reminder=False
            )
        assert captured["reminders"]["overrides"] == []
        assert captured["summary"] == "Rest"


class TestConnTest:
    def test_all_ok(self):
        from app.gcal import test_conn

        with patch.object(test_conn, "_check") as chk:
            chk.return_value = test_conn.StepResult("x", "h", True, "ok", 5)
            res = test_conn.test_connection()
        assert res.ok
        assert len(res.steps) == 3

    def test_stops_at_first_failure(self):
        from app.gcal import test_conn

        calls = iter(
            [
                test_conn.StepResult("a", "accounts.google.com", True, "ok", 5),
                test_conn.StepResult("b", "oauth2.googleapis.com", False, "timeout", 10),
            ]
        )
        with patch.object(test_conn, "_check", side_effect=lambda *a, **k: next(calls)):
            res = test_conn.test_connection()
        assert not res.ok
        assert res.failed_at and "oauth2.googleapis.com" in res.failed_at
        assert len(res.steps) == 2  # third host never probed


class TestVideoLabelInDescription:
    """The preview's grey 'vlabel' ('Y10 ch3 p4') must reach the calendar as a
    description PREFIX. The summary stays exactly '<Subject> -s'."""

    @staticmethod
    def _payload(monkeypatch, label, **over):
        from app.planner import push

        monkeypatch.setattr(push, "color_for", lambda s: "1")
        monkeypatch.setattr(push.service, "video_label_for", lambda vid: label)
        block = {
            "block_type": "video",
            "subject": "Physics",
            "description": "جلسه ۱ (part 1/2)",
            "video_id": 7,
            "start_min": 0,
            "length_min": 60,
        }
        block.update(over)
        kw, _start, _end = push.event_payload(block, "2026-11-13", 780)
        return kw

    def test_label_prefixes_description(self, monkeypatch):
        kw = self._payload(monkeypatch, "Y10 ch3 p4")
        assert kw["summary"] == "Physics -s"
        assert kw["description"] == "Y10 ch3 p4 — جلسه ۱ (part 1/2)"

    def test_no_label_keeps_description(self, monkeypatch):
        kw = self._payload(monkeypatch, "")
        assert kw["description"] == "جلسه ۱ (part 1/2)"

    def test_practice_gets_no_label(self, monkeypatch):
        kw = self._payload(monkeypatch, "Y10 ch3 p4", block_type="practice", description="solving tests")
        assert kw["description"] == "solving tests"

    def test_rest_stays_empty(self, monkeypatch):
        kw = self._payload(monkeypatch, "Y10 ch3 p4", block_type="rest")
        assert kw["summary"] == "Rest"
        assert kw["description"] == ""
