"""Stats Calculator background job.

Computes daily stats (utilization, booking count, no-show count) from
the database. Results are returned as a ``StatsSnapshot`` and can be
cached in-memory by the caller for the stats API endpoint.

Runs on a schedule via APScheduler (configured in ``src/main.py``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, time

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.db.models import Booking, Provider, ProviderAvailability
from src.lib.time_utils import time_to_minutes
from src.optimizer.constraints import get_availability_windows

logger = logging.getLogger(__name__)


@dataclass
class StatsSnapshot:
    """Current stats snapshot for GET /api/stats."""

    utilization_today: float
    bookings_today: int
    no_shows: int


def _count_available_slots(
    windows: list[tuple[time, time]],
    slot_minutes: int,
) -> int:
    """Count how many slots of *slot_minutes* fit in availability windows."""
    total = 0
    for start, end in windows:
        available = time_to_minutes(end) - time_to_minutes(start)
        total += max(available // slot_minutes, 0)
    return total


async def calculate_stats(*, session: AsyncSession) -> StatsSnapshot:
    """Calculate current stats snapshot.

    - **utilization_today**: slots_used / slots_available across all providers
    - **bookings_today**: count of non-cancelled bookings on today's date
    - **no_shows**: count of no_show bookings on today's date
    """
    today = date.today()
    settings = get_settings()
    slot_minutes = settings.SLOT_INCREMENT_MINUTES

    # --- Single conditional aggregate for today's bookings and no-shows ---
    counts_row = (
        await session.execute(
            select(
                func.count(Booking.id)
                .filter(Booking.status != "cancelled")
                .label("bookings_today"),
                func.count(Booking.id)
                .filter(Booking.status == "no_show")
                .label("no_shows"),
            ).where(Booking.date == today)
        )
    ).one()
    bookings_today = int(counts_row.bookings_today or 0)
    no_shows = int(counts_row.no_shows or 0)

    # --- utilization_today: slots_used / slots_available ---
    provider_ids = (
        await session.execute(
            select(Provider.id).where(Provider.enabled.is_(True))
        )
    ).scalars().all()

    if not provider_ids:
        return StatsSnapshot(
            utilization_today=0.0,
            bookings_today=bookings_today,
            no_shows=no_shows,
        )

    # Load only today's active availability rows for enabled providers
    avail_rows = (
        await session.execute(
            select(ProviderAvailability).where(
                ProviderAvailability.provider_id.in_(provider_ids),
                ProviderAvailability.day_of_week == today.weekday(),
                ProviderAvailability.valid_from <= today,
                ProviderAvailability.valid_until >= today,
            )
        )
    ).scalars().all()

    avail_by_provider: dict = {}
    for row in avail_rows:
        avail_by_provider.setdefault(row.provider_id, []).append(row)

    # Count total available slots across all providers
    total_available = 0
    for provider_id in provider_ids:
        p_avail = avail_by_provider.get(provider_id, [])
        windows = get_availability_windows(p_avail, today)
        total_available += _count_available_slots(windows, slot_minutes)

    if total_available == 0:
        return StatsSnapshot(
            utilization_today=0.0,
            bookings_today=bookings_today,
            no_shows=no_shows,
        )

    # Count non-cancelled bookings today as "slots used"
    utilization = min(bookings_today / total_available, 1.0)

    logger.debug(
        "Stats calculated: utilization=%.4f, bookings=%d, no_shows=%d, "
        "total_slots=%d, providers=%d",
        utilization, bookings_today, no_shows, total_available, len(provider_ids),
    )

    return StatsSnapshot(
        utilization_today=round(utilization, 4),
        bookings_today=bookings_today,
        no_shows=no_shows,
    )
