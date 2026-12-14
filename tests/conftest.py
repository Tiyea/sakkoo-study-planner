"""Shared tiny synthetic HTML snippets for parser tests.

Built from the parser's expected structure — NOT from saved real Sakkoo
pages (those hold the student's phone/CSRF and are banned as fixtures).
"""

import pytest


@pytest.fixture(scope="session", autouse=True)
def isolated_application_paths(tmp_path_factory):
    """Application imports initialize SQLite. Never use the student's runtime paths."""
    from app import db, paths

    root = tmp_path_factory.mktemp("planner-runtime")
    with pytest.MonkeyPatch.context() as patch:
        for name, relative in {
            "DATA_DIR": "data",
            "DB_PATH": "data/planner.db",
            "BACKUP_DIR": "data/backups",
            "LOG_DIR": "logs",
            "LOG_PATH": "logs/app.log",
            "SECRETS_DIR": "secrets",
            "COOKIE_FILE": "secrets/no-cookie",
            "TOKEN_FILE": "secrets/no-token",
            "CLIENT_SECRET_FILE": "secrets/no-client",
        }.items():
            patch.setattr(paths, name, root / relative)
        db.init_db()
        yield


PACKAGE_HTML = """
<div class="card">
  <a href="/course/140/"><h5>فیزیک دوازدهم و یازدهم</h5></a>
  <a href="/creator/8/">استاد یکم</a>
  <p>4912 دقیقه</p>
</div>
<div class="card">
  <a href="/course/260/"><h5>شیمی هادی</h5></a>
  <a href="/creator/9/">استاد دوم</a>
  <p>9972 دقیقه</p>
</div>
<div class="card"><a href="/course/140/"><h5>duplicate card same id</h5></a></div>
<div class="card"><a href="/other/5/">no course link</a></div>
"""

CURRENT_PACKAGE_HTML = """
<section class="student-order-package-detail-page"><div class="opd-body">
  <a class="seko-learning-card seko-learning-card--course" href="/course/260/">
    <h3 class="seko-learning-card-title">شیمی هادی</h3>
    <div class="seko-learning-card-meta"><i></i><span>استاد دوم</span></div>
    <div class="seko-learning-card-stats"><span>143 ویدیو</span><span>۱۱۹۵۳ دقیقه</span></div>
    <span class="seko-learning-card-cta">مشاهده دوره</span>
  </a>
  <a class="seko-learning-card--course" href="/course/140/">
    <h3 class="seko-learning-card-title">فیزیک</h3>
    <div class="seko-learning-card-stats">0 دقیقه</div>
  </a>
</div></section>
<a class="seko-learning-card--course" href="/course/999/">
  <h3 class="seko-learning-card-title">unrelated recommendation</h3>
</a>
"""

COURSE_HTML = """
<html><head><title>سکّو | فیزیک دوازدهم</title></head><body>
<h3>سرفصل ها</h3>
<div class="accordion">
  <div class="accordion-item">
    <button class="accordion-button"><span>حرکت شناسی (دوازدهم)</span><span>(۲ ویدیو)</span></button>
    <div class="justify-content-between">
      <a href="/video-detail/101/"><span class="d-inline-block">جلسه ۱</span></a>
      <p class="text-truncate"></p>
    </div>
    <div class="justify-content-between">
      <a href="/video-detail/102/"><span class="d-inline-block">جلسه ۲</span></a>
    </div>
  </div>
  <div class="accordion-item">
    <button class="accordion-button"><span>جزوه و فایل</span></button>
    <a href="/files/attach1.pdf">attachment only</a>
  </div>
  <div class="accordion-item">
    <button class="accordion-button"><span>کار و انرژی (دهم)</span><span>(۱ ویدیو)</span></button>
    <div class="justify-content-between"><a href="/video-detail/201/"><span class="d-inline-block">جلسه ۱</span></a></div>
  </div>
</div>
</body></html>
"""

PLAYER_HTML = """
<html><body>
<script type="application/ld+json">{"@type":"VideoObject","duration":"PT0H52M30S"}</script>
<div class="accordion">
  <div class="accordion-item">
    <button class="accordion-button"><span>حرکت شناسی (دوازدهم)</span></button>
    <div class="justify-content-between"><a href="/video-detail/101/">v1</a><p>52 دقیقه</p></div>
    <div class="justify-content-between"><a href="/video-detail/102/">v2</a><p>47 دقیقه</p></div>
  </div>
</div>
<div class="accordion">
  <div class="accordion-item">
    <button class="accordion-button"><span>کار و انرژی (دهم)</span></button>
    <div class="justify-content-between"><a href="/video-detail/201/">v3</a><p>61 دقیقه</p></div>
  </div>
</div>
</body></html>
"""

LOGGED_IN_SUFFIX = '<a href="/student/logout">خروج</a>'
LOGGED_OUT_HTML = "<html><body>login form</body></html>"
