"""Async database session factory.

Provides ``get_session()`` async generator for use as a FastAPI
dependency, and ``get_engine()`` for creating the engine singleton with
bounded pool settings and connection health checks.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.config import get_settings


@lru_cache(maxsize=1)
def get_engine():
    """Create and cache the async SQLAlchemy engine."""
    settings = get_settings()
    connect_args: dict = {}
    if settings.DATABASE_URL.startswith("postgresql+asyncpg://"):
        connect_args = {
            "timeout": settings.DB_POOL_TIMEOUT,
            "command_timeout": settings.DB_COMMAND_TIMEOUT,
        }

    return create_async_engine(
        settings.DATABASE_URL,
        echo=settings.DB_ECHO,
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_timeout=settings.DB_POOL_TIMEOUT,
        pool_recycle=settings.DB_POOL_RECYCLE,
        pool_pre_ping=True,
        connect_args=connect_args,
    )


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return a session factory bound to the cached engine."""
    return async_sessionmaker(
        get_engine(),
        class_=AsyncSession,
        expire_on_commit=False,
    )


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields a database session.

    The session commits on success; rolls back on exception.
    """
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
