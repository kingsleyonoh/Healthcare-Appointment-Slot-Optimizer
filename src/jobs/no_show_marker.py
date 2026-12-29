"""No-Show Marker background job.

Finds confirmed bookings whose appointment end time has passed and
marks them as ``no_show``. Optionally emits ``appointment.no_show``
events to the Notification Hub.

Runs on a schedule via APScheduler (configured in ``src/main.py``).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Booking
from src.integrations.notification_hub import NotificationHubClient

logger = logging.getLogger(__name__)


async def mark_overdue_no_shows(session: AsyncSession) -> list[uuid.UUID]:
    """Atomically mark overdue confirmed bookings as no_show.

    Uses a guarded ``UPDATE ... WHERE status = 'confirmed' ... RETURNING id``
    so concurrent cancellations are never overwritten and only actually updated
    booking IDs are returned.
    """
    now = datetime.now(timezone.utc)
    today = now.date()
    current_time = now.time()

    stmt = (
        update(Booking)
        .where(Booking.status == "confirmed")
        .where(
            # Past date OR (today AND end_time already passed)
            (Booking.date < today)
            | ((Booking.date == today) & (Booking.end_time <= current_time))
        )
        .values(status="no_show", updated_at=func.now())
        .returning(Booking.id)
        .execution_options(synchronize_session="fetch")
    )

    result = await session.execute(stmt)
    updated_ids = list(result.scalars().all())

    if not updated_ids:
        logger.info("No-show marker: 0 overdue bookings found")
        return []

    await session.flush()
    logger.info("No-show marker: marked %d bookings as no_show", len(updated_ids))
    return updated_ids


async def emit_no_show_events(
    hub: NotificationHubClient | None,
    booking_ids: Sequence[uuid.UUID],
) -> None:
    """Emit ``appointment.no_show`` notifications for marked booking IDs."""
    if hub is None or not booking_ids:
        return
    for booking_id in booking_ids:
        await hub.emit(
            "appointment.no_show",
            {"booking_id": str(booking_id)},
        )


async def mark_no_shows(
    *,
    session: AsyncSession,
    hub: NotificationHubClient | None = None,
) -> int:
    """Mark overdue confirmed bookings as no_show.

    A booking is overdue when ``date + end_time < now(UTC)``.

    Returns the number of bookings marked.
    """
    updated_ids = await mark_overdue_no_shows(session)
    await emit_no_show_events(hub, updated_ids)
    return len(updated_ids)
