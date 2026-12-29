"""FastAPI application factory for ziva-api."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

from fastapi import FastAPI, Request, Response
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
