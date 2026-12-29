"""Public health-check endpoint.

Returns application status, version, and database connectivity.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter
from sqlalchemy import text

from src.db.session import get_engine
from src.lib.logger import sanitize_secrets

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

_HEALTH_DB_TIMEOUT_SECONDS = 3.0


async def _ping_database() -> None:
    """Execute a lightweight connectivity probe against PostgreSQL."""
    engine = get_engine()
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


@router.get("/api/health")
async def health_check() -> dict:
    """Return application health including database connectivity.

    Always returns HTTP 200 — the body indicates degraded state.
    """
    db_status = "disconnected"
    try:
        await asyncio.wait_for(_ping_database(), timeout=_HEALTH_DB_TIMEOUT_SECONDS)
        db_status = "connected"
    except Exception as exc:
        logger.warning(
            "Health check: database unreachable (%s: %s)",
            type(exc).__name__,
            sanitize_secrets(str(exc)),
        )

    return {
        "status": "healthy" if db_status == "connected" else "degraded",
        "version": "0.1.0",
        "database": db_status,
    }
