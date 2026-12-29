"""FastAPI application factory.

``create_app()`` builds and returns the fully configured FastAPI
instance with middleware, error handlers, and routes registered.

Lifespan handles APScheduler start/stop and database engine disposal.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.api.booking_routes import router as booking_router
from src.api.config_routes import router as config_router
from src.api.health import router as health_router
from src.api.middleware.rate_limiter import RateLimiterMiddleware
from src.api.middleware.security import (
    MaxBodySizeMiddleware,
    SecurityHeadersMiddleware,
)
from src.api.schedule import router as schedule_router
from src.api.slots import router as slots_router
from src.api.stats import router as stats_router
from src.db.session import get_engine, get_session_factory
from src.integrations.notification_hub import NotificationHubClient
from src.jobs.no_show_marker import emit_no_show_events, mark_overdue_no_shows
from src.jobs.stats_calculator import calculate_stats
from src.lib.errors import register_error_handlers
from src.lib.logger import configure_logging, sanitize_secrets
from src.lib.scheduler import create_scheduler

logger = logging.getLogger(__name__)

_JOB_TIMEOUT_SECONDS = 60.0
_SHUTDOWN_CANCEL_TIMEOUT_SECONDS = 5.0
_ACTIVE_JOB_FUTURES_LOCK = threading.Lock()
_ACTIVE_JOB_FUTURES: set[concurrent.futures.Future] = set()


def _discard_active_future(future: concurrent.futures.Future) -> None:
    with _ACTIVE_JOB_FUTURES_LOCK:
        _ACTIVE_JOB_FUTURES.discard(future)


async def _cancel_active_job_futures(
    timeout: float = _SHUTDOWN_CANCEL_TIMEOUT_SECONDS,
) -> None:
    """Cancel and briefly await any in-flight scheduled job futures before DB disposal."""
    with _ACTIVE_JOB_FUTURES_LOCK:
        pending = [f for f in _ACTIVE_JOB_FUTURES if not f.done()]

    if not pending:
        return

    for fut in pending:
        fut.cancel()

    wrapped = [asyncio.wrap_future(fut) for fut in pending]
    try:
        await asyncio.wait_for(
            asyncio.gather(*wrapped, return_exceptions=True),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "Timed out waiting %.1fs for %d scheduled job(s) to cancel during shutdown",
            timeout,
            sum(1 for f in pending if not f.done()),
        )


def _dispatch_coro(coro, loop: asyncio.AbstractEventLoop | None, job_name: str) -> None:
    """Safely run an async background job on the main event loop without pool mismatch."""
    if loop is None:
        try:
            asyncio.run(coro)
        except Exception as exc:
            coro.close()
            logger.error(
                "Scheduled job '%s' failed (%s: %s)",
                job_name,
                type(exc).__name__,
                sanitize_secrets(str(exc)),
            )
        return

    if loop.is_closed() or not loop.is_running():
        coro.close()
        logger.warning(
            "Skipping scheduled job '%s': event loop is not running",
            job_name,
        )
        return

    try:
        future = asyncio.run_coroutine_threadsafe(coro, loop)
    except RuntimeError as exc:
        coro.close()
        logger.warning(
            "Skipping scheduled job '%s': event loop unavailable (%s)",
            job_name,
            sanitize_secrets(str(exc)),
        )
        return

    with _ACTIVE_JOB_FUTURES_LOCK:
        _ACTIVE_JOB_FUTURES.add(future)
    future.add_done_callback(_discard_active_future)

    try:
        future.result(timeout=_JOB_TIMEOUT_SECONDS)
    except TimeoutError:
        future.cancel()
        logger.error(
            "Scheduled job '%s' timed out after %.1fs and was cancelled",
            job_name,
            _JOB_TIMEOUT_SECONDS,
        )
    except concurrent.futures.CancelledError:
        logger.info("Scheduled job '%s' was cancelled", job_name)
    except Exception as exc:
        future.cancel()
        logger.error(
            "Scheduled job '%s' failed (%s: %s)",
            job_name,
            type(exc).__name__,
            sanitize_secrets(str(exc)),
        )


def _run_no_show_marker(
    hub: NotificationHubClient,
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Sync wrapper to run the async no-show marker from APScheduler."""

    async def _inner() -> None:
        session_factory = get_session_factory()
        async with session_factory() as session:
            async with session.begin():
                updated_ids = await mark_overdue_no_shows(session)
        # Emit Hub notifications strictly after DB commit so slow/failing HTTP
        # calls never hold DB locks or roll back marked bookings.
        await emit_no_show_events(hub, updated_ids)
        logger.info("Scheduled no-show marker: marked %d", len(updated_ids))

    _dispatch_coro(_inner(), loop, "no_show_marker")


def _run_stats_calculator(
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Sync wrapper to run the async stats calculator from APScheduler."""

    async def _inner() -> None:
        session_factory = get_session_factory()
        async with session_factory() as session:
            snapshot = await calculate_stats(session=session)
            logger.info(
                "Stats calculated: util=%.4f bookings=%d no_shows=%d",
                snapshot.utilization_today,
                snapshot.bookings_today,
                snapshot.no_shows,
            )

    _dispatch_coro(_inner(), loop, "stats_calculator")


def _build_notification_hub(settings) -> NotificationHubClient:
    """Instantiate NotificationHubClient from settings (disabled when unset)."""
    return NotificationHubClient(
        url=settings.NOTIFICATION_HUB_URL,
        api_key=settings.NOTIFICATION_HUB_API_KEY,
        enabled=settings.NOTIFICATION_HUB_ENABLED,
        timeout=settings.NOTIFICATION_HUB_TIMEOUT_SECONDS,
        connect_timeout=settings.NOTIFICATION_HUB_CONNECT_TIMEOUT_SECONDS,
    )


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """Manage startup and shutdown resources."""
    from src.config import get_settings

    settings = get_settings()
    loop = asyncio.get_running_loop()

    # --- Startup ---
    hub = _build_notification_hub(settings)
    app.state.notification_hub = hub

    if settings.ENV == "production" and not settings.api_keys_list:
        logger.warning(
            "API_KEYS is empty in production; all authenticated endpoints will fail closed (401)"
        )

    scheduler = create_scheduler()
    app.state.scheduler = scheduler

    # Register background jobs on the main loop so asyncpg pools stay loop-safe
    scheduler.add_job(
        _run_no_show_marker,
        "interval",
        hours=1,
        args=[hub, loop],
        id="no_show_marker",
        name="No-Show Marker",
        max_instances=1,
        coalesce=True,
    )

    scheduler.add_job(
        _run_stats_calculator,
        "interval",
        hours=1,
        args=[loop],
        id="stats_calculator",
        name="Stats Calculator",
        max_instances=1,
        coalesce=True,
    )

    scheduler.start()
    logger.info("APScheduler started with no-show marker + stats calculator jobs (every 1h)")

    yield

    # --- Shutdown ---
    scheduler.shutdown(wait=False)
    logger.info("APScheduler stopped")

    await _cancel_active_job_futures()

    engine = get_engine()
    await engine.dispose()
    logger.info("Database engine disposed")


def create_app() -> FastAPI:
    """Build and return the configured FastAPI application."""
    from src.config import get_settings

    settings = get_settings()
    configure_logging(settings.LOG_LEVEL)

    app = FastAPI(
        title="Healthcare Appointment Slot Optimizer",
        version="0.1.0",
        lifespan=_lifespan,
        docs_url="/docs" if settings.ENV != "production" else None,
        redoc_url=None,
    )

    app.state.notification_hub = _build_notification_hub(settings)

    # --- Middleware (last added = outermost) ---
    app.add_middleware(
        RateLimiterMiddleware,
        max_requests=settings.RATE_LIMIT_MAX_REQUESTS,
        window_seconds=settings.RATE_LIMIT_WINDOW_SECONDS,
    )
    app.add_middleware(
        MaxBodySizeMiddleware,
        max_bytes=settings.MAX_REQUEST_BODY_BYTES,
    )
    raw_cors = [o.strip() for o in settings.CORS_ALLOWED_ORIGINS.split(",") if o.strip()]
    if "*" in raw_cors:
        logger.warning(
            "Wildcard '*' in CORS_ALLOWED_ORIGINS is rejected; ignoring wildcard origin"
        )
    explicit_origins = [o for o in settings.cors_origins_list if o != "*"]
    if explicit_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=explicit_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["X-API-Key", "Content-Type"],
        )
    app.add_middleware(SecurityHeadersMiddleware)

    # --- Error handlers ---
    register_error_handlers(app)

    # --- Routers ---
    app.include_router(health_router)
    app.include_router(config_router)
    app.include_router(slots_router)
    app.include_router(booking_router)
    app.include_router(schedule_router)
    app.include_router(stats_router)

    return app


# Uvicorn entry point
app = create_app()
