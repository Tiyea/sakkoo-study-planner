# Sakkoo Study Planner

A local web app that turns a Persian counselor's weekly PDF into a day-by-day study plan. It uses lesson lengths from your Sakkoo library, keeps your place in videos, and shows what's overdue before you change your schedule.

Built for a single student using a desktop browser, with visible focus for Tab and Shift+Tab navigation. Dates are shown in the Jalali calendar; the study week runs Saturday to Friday in Tehran time.

## Quick start

Install Python 3.12+ and [uv](https://docs.astral.sh/uv/getting-started/installation/). From the project folder:

```sh
uv sync --locked
uv run --locked python -m app.main
```

The checked-in lockfile uses a PyPI mirror; the initial install needs access to that registry.

Open [localhost:8000](http://localhost:8000). No Google account is needed to start the app. The server listens only on `127.0.0.1`; keep it local.

## From PDF to study session

1. **Setup → Sakkoo session.** In your own Sakkoo account, open your enrolled package page. Set `SAKKOO_PACKAGE_ID` to the number in its `/student/order-package/<id>/` URL when you start the app (for example, `SAKKOO_PACKAGE_ID=12345 uv run --locked python -m app.main`, using your actual number instead of `12345`). Follow the on-screen instructions to add the session cookie only in your local instance. Preview the package courses, then go to **Library → Sync library**. The PDF mapper includes default course mappings; review the suggested matches if your package differs.
2. **Week import.** Upload a supported single-page, landscape Persian weekly schedule. Review the extracted subjects, times and lesson matches before confirming. Check suggested chapters and resolve flagged rows yourself. This is a template-based import; arbitrary PDFs and scans aren’t supported.
3. **Planner.** Enter 24-hour **Study windows**, with a comma between separate ranges: `09:00-12:00,14:00-18:00`. Preview a day, a range, or the full week, then accept the plan you want. The planner keeps the PDF’s subjects on their assigned days, shows required work that won’t fit, and leaves decisions about extending your time to you.
4. **Track what you actually did.** Save the player time (for example, `27:35`) in an accepted plan to record your place and recalculate remaining watch time. Mark lessons and practice separately. Open **Backlog & catch-up** to compare options without changing your accepted plan.

## Optional: Google Calendar

Create your own Google Cloud project, enable the Calendar API, and create a **Desktop app** OAuth client. Follow the [Google Calendar setup guide](https://developers.google.com/workspace/calendar/api/quickstart/python#set_up_your_environment) for those steps. In **Setup → Google Calendar**, upload your desktop client JSON and choose **Connect / sign in**.

Once a plan is accepted, go to **Calendar → Dry-run → Confirm manual push** to send the in-window events to the dedicated **Sakkoo Study** calendar. Previewing, replanning and marking work complete do not push changes automatically. To use another calendar app, download the `.ics` file instead.

## Backups and privacy

- **Full backup:** **Diagnostics → Download full database backup (.db)** makes a SQLite snapshot including plans and study history. Keep it private. To restore it, stop the app, move the current `data/planner.db` and its `-wal` or `-shm` files (if present) together into a separate private folder, then copy the snapshot to the now-empty `data/planner.db` path. Start the app and check the restored history. The Diagnostics upload accepts the portable JSON format, not a `.db` file.
- **Portable export:** The JSON export covers statuses, notes, portable settings and mappings. It applies to matching entries in an existing library; it isn’t a full restore.
- **Private inputs:** PDF parsing runs locally. Imported rows and filenames can be in the database. Sakkoo requests read lesson metadata; the app doesn’t download videos or change remote watch history. Do not publish PDFs, databases, backups, logs, session cookies, or OAuth files. Sample PDFs and credentials are not included.

## Development

FastAPI, Jinja, HTMX and SQLite. Application code lives in [`app/`](app/) and tests in [`tests/`](tests/). Run the offline tests. Schedule PDFs and provider responses in tests are synthetic:

```sh
uv run --locked pytest -q
```

## License

No project-wide license is declared. See [third-party notices](THIRD_PARTY_NOTICES.md) for bundled fonts and HTMX.
