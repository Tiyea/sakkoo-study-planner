"""FastAPI application assembly. Run: uv run python -m app.main
(or ./run.sh). Serves the UI on http://localhost:8000."""

from __future__ import annotations

import webbrowser
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import db, paths
from .api import (
    calendar_routes,
    catchup_routes,
    diag_routes,
    gcal_routes,
    import_routes,
    library_routes,
    pdf_plan_routes,
    planner_routes,
    review_routes,
    sakkoo_routes,
)
from .logging_setup import setup_logging

WEB_DIR = Path(__file__).parent.parent / "app" / "web"


def create_app() -> FastAPI:
    setup_logging()
    db.init_db()
    app = FastAPI(title="Sakkoo Study Planner", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
    app.state.templates = templates
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")

    app.include_router(sakkoo_routes.router)
    app.include_router(gcal_routes.router)
    app.include_router(library_routes.router)
    app.include_router(import_routes.router)
    app.include_router(pdf_plan_routes.router)
    app.include_router(catchup_routes.router)
    app.include_router(planner_routes.router)
    app.include_router(calendar_routes.router)
    app.include_router(diag_routes.router)
    app.include_router(review_routes.router)

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        return RedirectResponse("/setup")

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        import logging

        logging.getLogger("app").exception("unhandled error on %s", request.url.path)
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "request": request,
                "title": "Something went wrong",
                "message": "An internal error occurred — details are in logs/app.log.",
                "hint": "Retry, or export a diagnostics bundle.",
            },
            status_code=500,
        )

    return app


app = create_app()


def main() -> None:
    import uvicorn

    paths.ensure_dirs()
    webbrowser.open("http://localhost:8000")
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, log_level="warning")


if __name__ == "__main__":
    main()
