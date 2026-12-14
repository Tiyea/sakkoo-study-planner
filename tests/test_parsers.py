"""Parser unit tests on synthetic HTML (conftest.py fixtures)."""

from __future__ import annotations

import pytest

from app.sakkoo.parsers import (
    is_logged_in,
    parse_course_page,
    parse_package,
    parse_player_page,
)
from tests.conftest import (
    COURSE_HTML,
    CURRENT_PACKAGE_HTML,
    LOGGED_IN_SUFFIX,
    LOGGED_OUT_HTML,
    PACKAGE_HTML,
    PLAYER_HTML,
)


class TestParsePackage:
    def test_extracts_unique_courses(self):
        courses = parse_package(PACKAGE_HTML)
        assert [c.id for c in courses] == [140, 260]

    def test_fields(self):
        c = {c.id: c for c in parse_package(PACKAGE_HTML)}[140]
        assert c.listed_minutes == 4912
        assert c.teacher == "استاد یکم"
        assert "فیزیک" in c.title

    def test_empty_page(self):
        assert parse_package("<div></div>") == []

    def test_current_enrolled_tiles_keep_order_and_metadata(self):
        courses = parse_package(CURRENT_PACKAGE_HTML)
        assert [c.id for c in courses] == [260, 140]
        assert courses[0].title == "شیمی هادی"
        assert courses[0].teacher == "استاد دوم"
        assert courses[0].listed_minutes == 11953
        assert courses[1].listed_minutes == 0

    def test_current_and_legacy_duplicates(self):
        assert [c.id for c in parse_package(CURRENT_PACKAGE_HTML + PACKAGE_HTML)] == [260, 140]

    def test_malformed_tile_not_silently_ignored(self):
        with pytest.raises(ValueError):
            parse_package(CURRENT_PACKAGE_HTML.replace("/course/260/", "/course/broken/"))

    def test_current_missing_title_rejected(self):
        with pytest.raises(ValueError):
            parse_package(CURRENT_PACKAGE_HTML.replace("شیمی هادی", ""))


class TestParseCoursePage:
    def test_title_and_section_count(self):
        title, sections = parse_course_page(COURSE_HTML)
        assert "فیزیک" in title
        assert len(sections) == 2  # attachment accordion skipped

    def test_year_and_videos(self):
        _, sections = parse_course_page(COURSE_HTML)
        kin, work = sections
        assert kin.title.startswith("حرکت شناسی")
        assert kin.year == "دوازدهم"
        assert [v.id for v in kin.videos] == [101, 102]
        assert work.year == "دهم"
        assert work.videos[0].id == 201

    @pytest.mark.parametrize(
        "html",
        [
            COURSE_HTML.replace("/video-detail/102/", "/video-detail/broken/"),
            COURSE_HTML.replace("/video-detail/102/", "/video-detail/101/"),
            COURSE_HTML.replace("(۲ ویدیو)", "(۳ ویدیو)"),
            COURSE_HTML.replace('class="d-inline-block">جلسه ۲', 'class="unknown">جلسه ۲'),
            COURSE_HTML.replace("/video-detail/101/", "/unknown/101/").replace(
                "/video-detail/102/", "/unknown/102/"
            ),
        ],
    )
    def test_incomplete_extraction_rejected(self, html):
        with pytest.raises(ValueError):
            parse_course_page(html)

    def test_source_order_not_numeric_id_order(self):
        html = COURSE_HTML.replace("/video-detail/101/", "/video-detail/999/")
        assert [v.id for v in parse_course_page(html)[1][0].videos] == [999, 102]

    def test_spaced_year(self):
        html = COURSE_HTML.replace("(دوازدهم)", "( دوازدهم )")
        assert parse_course_page(html)[1][0].year == "دوازدهم"


class TestParsePlayerPage:
    def test_exact_seconds(self):
        exact, _ = parse_player_page(PLAYER_HTML)
        assert exact == 52 * 60 + 30

    def test_sidebar_minutes(self):
        _, sidebar = parse_player_page(PLAYER_HTML)
        assert sidebar[101].minutes == 52
        assert sidebar[102].minutes == 47
        assert sidebar[201].minutes == 61
        assert sidebar[201].section.startswith("کار و انرژی")

    def test_no_ldjson(self):
        exact, _ = parse_player_page("<html><body></body></html>")
        assert exact is None


class TestLoggedIn:
    def test_detects_logout_link(self):
        assert is_logged_in("<body>" + LOGGED_IN_SUFFIX) is True
        assert is_logged_in(LOGGED_OUT_HTML) is False
