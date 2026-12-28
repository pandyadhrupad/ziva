"""Async SQLAlchemy 2.0 engine/session factory with SQLite PRAGMA parity."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.core.config import Settings, get_settings


def _configure_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


def create_engine_for_url(
    database_url: str,
    *,
    echo: bool = False,
    pool_size: int = 5,
    max_overflow: int = 10,
) -> AsyncEngine:
    """Create an async engine configured appropriately for SQLite or PostgreSQL."""
    is_sqlite = database_url.startswith("sqlite")
    kwargs: dict[str, Any] = {
        "echo": echo,
        "future": True,
    }
    if is_sqlite:
        kwargs["connect_args"] = {"timeout": 30}
        if ":memory:" in database_url:
            kwargs["poolclass"] = NullPool
    else:
        kwargs["pool_pre_ping"] = True
        kwargs["pool_size"] = pool_size
        kwargs["max_overflow"] = max_overflow

    engine = create_async_engine(database_url, **kwargs)
    if is_sqlite:
        event.listen(engine.sync_engine, "connect", _configure_sqlite_pragmas)
    return engine


class DatabaseManager:
    """Holds the active AsyncEngine and sessionmaker for app/worker lifecycle."""

    def __init__(self, settings: Settings | None = None) -> None:
        cfg = settings or get_settings()
        self.database_url = cfg.database_url
        self.engine = create_engine_for_url(
            cfg.database_url,
            echo=cfg.db_echo,
            pool_size=cfg.db_pool_size,
            max_overflow=cfg.db_max_overflow,
        )
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )

    @property
    def dialect_name(self) -> str:
        return self.engine.dialect.name

    async def dispose(self) -> None:
        await self.engine.dispose()


_default_db: DatabaseManager | None = None


def get_db_manager() -> DatabaseManager:
    """Return process-wide DatabaseManager, creating it lazily."""
    global _default_db
    if _default_db is None:
        _default_db = DatabaseManager()
    return _default_db


def set_db_manager(manager: DatabaseManager | None) -> None:
    """Override the process-wide DatabaseManager (used in tests and lifespan)."""
    global _default_db
    _default_db = manager


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a fresh AsyncSession per request."""
    manager = get_db_manager()
    async with manager.session_factory() as session:
        yield session
