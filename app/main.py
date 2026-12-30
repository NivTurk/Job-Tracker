"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.ai.client import AiClient
from app.ai.connect import client_from
from app.config import PROJECT_ROOT, Config, get_config
from app.db import make_engine, make_session_factory
from app.services.auto_score import AutoScorer
from app.services.cv_generate import CvGenerator, fail_interrupted
from app.services.drive_save import saver_from
from app.services.drive_sync import is_connected, sync_drive
from app.services.job_scan import JobScanner
from app.services.scheduler import ScanScheduler
from app.services.telegram import notifier_from
from app.web.routes import applications, cvs, jobs, settings
from app.web.security import SameOriginMiddleware
from app.web.templating import templates

STATIC_DIR = Path(__file__).parent / "web" / "static"


def run_migrations(database_url: str) -> None:
    """Bring the database schema up to date (alembic upgrade head)."""
    alembic_config = AlembicConfig(str(PROJECT_ROOT / "alembic.ini"))
    alembic_config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    alembic_config.set_main_option("sqlalchemy.url", database_url)
    alembic_config.attributes["skip_logging_config"] = True
    command.upgrade(alembic_config, "head")


def create_app(config: Config | None = None, migrate: bool = True, ai_client: AiClient | None = None) -> FastAPI:
    """ai_client: inject a fake in tests. By default one is built if Claude is connected in .env."""
    config = config or get_config()
    config.ensure_dirs()
    if migrate:
        run_migrations(config.database_url)
    engine = make_engine(config.database_url)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        scheduler = ScanScheduler(app.state.session_factory, app.state.job_scanner) if config.job_scan_enabled else None
        if scheduler:
            scheduler.start()
        yield
        if scheduler:
            scheduler.stop()
        engine.dispose()

    app = FastAPI(title="Job tracker", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config
    app.state.session_factory = make_session_factory(engine)
    # None means AI scoring is off: the tracker works with deterministic scores only.
    if ai_client is None:
        ai_client = client_from(config)
    app.state.ai_client = ai_client
    app.state.auto_scorer = AutoScorer(app.state.session_factory, ai_client) if ai_client else None
    app.state.job_scanner = JobScanner(
        app.state.session_factory, ai_client, notifier_from(config), config.base_url,
        refresh_cvs=(lambda session: sync_drive(session, config)) if is_connected(config) else None,
    )

    app.state.cv_generator = CvGenerator(
        app.state.session_factory, ai_client, config, saver=lambda: saver_from(config),
    ) if ai_client else None
    with app.state.session_factory() as session:
        fail_interrupted(session)

    app.add_middleware(SameOriginMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.allowed_host_list)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(applications.router)
    app.include_router(cvs.router)
    app.include_router(jobs.router)
    app.include_router(settings.router)

    # Starlette's HTTPException also covers unknown URLs, not only errors raised in routes.
    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> Response:
        return templates.TemplateResponse(
            request,
            "error.html",
            {"title": f"Error {exc.status_code}", "message": exc.detail, "back_url": "/applications"},
            status_code=exc.status_code,
        )

    return app
