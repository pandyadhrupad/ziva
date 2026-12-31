"""FastAPI application factory for ziva-api."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select

from app import __version__
from app.api.admin import router as admin_router
from app.api.connect_routes import router as connect_router
from app.api.flow_webhooks import router as flow_webhooks_router
from app.api.health import router as health_router
from app.api.webhooks import router as webhooks_router
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging, request_id_var
from app.db.models import ApiKey
from app.db.session import DatabaseManager, get_db_manager, set_db_manager
from app.worker.runner import DurableWorker

logger = logging.getLogger(__name__)


async def _has_active_platform_key(db: DatabaseManager) -> bool:
    try:
        async with db.session_factory() as session:
            count = (
                await session.execute(
                    select(func.count())
                    .select_from(ApiKey)
                    .where(ApiKey.scope == "platform_admin", ApiKey.revoked_at.is_(None))
                )
            ).scalar_one()
            return bool(count and count > 0)
    except Exception:
        # Table may not exist yet before Alembic runs; fail closed by requiring ADMIN_API_KEY.
        return False


def create_app(
    settings: Settings | None = None, db_manager: DatabaseManager | None = None
) -> FastAPI:
    """Create and configure the ziva-api FastAPI application."""
    cfg = settings or get_settings()
    configure_logging(cfg.log_level)

    docs_url = "/docs" if cfg.effective_docs_enabled else None
    redoc_url = "/redoc" if cfg.effective_docs_enabled else None
    openapi_url = "/openapi.json" if cfg.effective_docs_enabled else None

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if db_manager is not None:
            set_db_manager(db_manager)
        active_db = get_db_manager()
        has_platform_key = await _has_active_platform_key(active_db) if not cfg.is_test else True
        cfg.validate_startup_secrets(has_platform_key_in_db=has_platform_key)

        stop_event: asyncio.Event | None = None
        worker_task: asyncio.Task[None] | None = None
        if cfg.run_inline_worker:
            stop_event = asyncio.Event()
            worker = DurableWorker(db=active_db, settings=cfg)
            worker_task = asyncio.create_task(worker.run_loop(stop_event))
            logger.info("Inline durable worker enabled inside FastAPI lifespan")
        try:
            yield
        finally:
            if stop_event is not None and worker_task is not None:
                stop_event.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await worker_task

    app = FastAPI(
        title="Ziva API",
        version=__version__,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        lifespan=lifespan,
    )
    app.state.settings = cfg

    @app.middleware("http")
    async def request_id_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        req_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        token = request_id_var.set(req_id)
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = req_id
            return response
        finally:
            request_id_var.reset(token)

    register_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(webhooks_router)
    app.include_router(flow_webhooks_router)
    app.include_router(admin_router)
    app.include_router(connect_router)
    return app


app = create_app()


@app.api_route("/privacy", methods=["GET", "HEAD"], include_in_schema=False)
async def privacy_policy() -> HTMLResponse:
    html = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Privacy Policy — Ziva by Kushlav Technologies</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    body {
      font-family: system-ui, sans-serif;
      max-width: 720px;
      margin: 40px auto;
      padding: 0 20px;
      line-height: 1.6;
      color: #1a1a1a;
      background: #fffcfa;
    }
    h1, h2 { line-height: 1.25; }
  </style>
</head>
<body>
  <h1>Privacy Policy</h1>
  <p><strong>Effective Date:</strong> December 29, 2026</p>
  <p>
    This Privacy Policy explains how <strong>Kushlav Technologies</strong> collects, uses,
    and protects information through <strong>Ziva</strong>, our WhatsApp Business Platform
    automation and support application.
  </p>

  <h2>1. Information We Process</h2>
  <p>
    When a user messages a business powered by Ziva on WhatsApp, we process the phone number,
    WhatsApp profile name, message content, timestamps, and any details voluntarily submitted
    during a lead-capture flow (such as name, company, and inquiry notes).
  </p>

  <h2>2. How We Use Information</h2>
  <ul>
    <li>Delivering automated menu replies, grounded AI responses, and human handoff support.</li>
    <li>Saving inquiry and lead details to the business's configured database or Google Sheet.</li>
    <li>Monitoring delivery status, preventing abuse, and maintaining system reliability.</li>
  </ul>

  <h2>3. Data Sharing &amp; Third Parties</h2>
  <p>
    Messages are transmitted via Meta's WhatsApp Cloud API. We do not sell personal data.
    Data is shared only with the specific business client being messaged and infrastructure
    providers needed to run the service.
  </p>

  <h2>4. Retention &amp; Data Deletion Requests</h2>
  <p>
    Data is retained only as long as necessary to provide messaging and support services or
    meet legal obligations. To request access or deletion of your data, email
    <a href="mailto:hi@dhrupad.dev">hi@dhrupad.dev</a> with your WhatsApp phone number and
    the business you contacted.
  </p>

  <h2>5. Contact</h2>
  <p>
    Kushlav Technologies — Vadodara, Gujarat, India<br>
    Email: <a href="mailto:hi@dhrupad.dev">hi@dhrupad.dev</a>
  </p>
</body>
</html>"""
    return HTMLResponse(content=html)
