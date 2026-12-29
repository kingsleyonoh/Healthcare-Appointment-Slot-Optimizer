"""Slot computation engine — main orchestrator for the Slot Optimizer.

Queries the database in constant batched queries for providers,
availability, bookings, rooms, and overbooking rules, then delegates
to constraints and scorer modules to produce a sorted list of candidate
appointment slots.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, time, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.db.models import (
    AppointmentType,
    Booking,
    OverbookingRule,
    Provider,
    ProviderAvailability,
    Room,
)
from src.lib.cache import AvailabilityCache
from src.lib.time_utils import generate_slots
from src.optimizer.constraints import (
    apply_buffer,
    check_max_daily,
    check_room_availability,
    filter_compatible_rooms,
    get_availability_windows,
    subtract_bookings,
)
from src.optimizer.scorer import score_slot

logger = logging.getLogger(__name__)

# Module-level availability cache (TTL 60s per PRD §10b)
availability_cache = AvailabilityCache(ttl_seconds=60)

MAX_NEXT_AVAILABLE_LOOKAHEAD_DAYS = 30


async def find_available_slots(
    session: AsyncSession,
    target_date: date,
    appointment_type_id: str | uuid.UUID,
    provider_id: str | uuid.UUID | None = None,
    preferred_start: time | None = None,
    preferred_end: time | None = None,
) -> list[dict]:
    """Compute available appointment slots for a given date and type.

    Uses batched database queries (O(1) queries independent of provider
    and room count) and returns slot dicts sorted by quality_score descending.
    """
    settings = get_settings()

    # 1. Load appointment type
    appt_type = await session.get(AppointmentType, appointment_type_id)
    if appt_type is None or not appt_type.enabled:
        return []

    duration = appt_type.duration_minutes
    required_type = appt_type.required_room_type
    required_equip = appt_type.required_equipment or []

    # 2. Load applicable providers
    provider_q = select(Provider).where(Provider.enabled.is_(True))
    if provider_id is not None:
        provider_q = provider_q.where(Provider.id == provider_id)
    providers = (await session.execute(provider_q)).scalars().all()
    if not providers:
        return []

    # 3. Load compatible rooms
    all_rooms = (
        await session.execute(
            select(Room).where(
                Room.enabled.is_(True),
                Room.room_type == required_type,
            )
        )
    ).scalars().all()
    compatible_rooms = filter_compatible_rooms(
        all_rooms, required_type, required_equip
    )
    if not compatible_rooms:
        return []

    # 4. Batch-load availability windows for uncached providers (1 query)
    windows_by_provider: dict[uuid.UUID, list[tuple[time, time]]] = {}
    uncached_provider_ids: list[uuid.UUID] = []
    date_iso = target_date.isoformat()

    for provider in providers:
        cache_key = f"{provider.id}:{date_iso}"
        cached = availability_cache.get(cache_key)
        if cached is not None:
            windows_by_provider[provider.id] = cached
        else:
            uncached_provider_ids.append(provider.id)

    if uncached_provider_ids:
        avail_rows = (
            await session.execute(
                select(ProviderAvailability).where(
                    ProviderAvailability.provider_id.in_(uncached_provider_ids),
                    ProviderAvailability.day_of_week == target_date.weekday(),
                    ProviderAvailability.valid_from <= target_date,
                    ProviderAvailability.valid_until >= target_date,
                )
            )
        ).scalars().all()

        avail_by_provider: dict[uuid.UUID, list[ProviderAvailability]] = {}
        for row in avail_rows:
            avail_by_provider.setdefault(row.provider_id, []).append(row)

        for pid in uncached_provider_ids:
            p_windows = get_availability_windows(
                avail_by_provider.get(pid, []), target_date,
            )
            availability_cache.set(f"{pid}:{date_iso}", p_windows)
            windows_by_provider[pid] = p_windows

    active_providers = [p for p in providers if windows_by_provider.get(p.id)]
    if not active_providers:
        return []

    # 5. Load overbooking rules (1 query)
    overbook_rules = (
        await session.execute(
            select(OverbookingRule).where(OverbookingRule.enabled.is_(True))
        )
    ).scalars().all()

    # 6. Batch-load all bookings for active providers & compatible rooms (1 query)
    active_provider_ids = [p.id for p in active_providers]
    compatible_room_ids = [r.id for r in compatible_rooms]
    day_bookings = (
        await session.execute(
            select(Booking).where(
                Booking.date == target_date,
                Booking.status != "cancelled",
                or_(
                    Booking.provider_id.in_(active_provider_ids),
                    Booking.room_id.in_(compatible_room_ids),
                ),
            )
        )
    ).scalars().all()

    bookings_by_provider: dict[uuid.UUID, list[Booking]] = {}
    bookings_by_room: dict[uuid.UUID, list[Booking]] = {}
    for booking in day_bookings:
        bookings_by_provider.setdefault(booking.provider_id, []).append(booking)
        bookings_by_room.setdefault(booking.room_id, []).append(booking)

    slots: list[dict] = []
    seen_slot_keys: set[tuple[str, str, str]] = set()
    appt_type_str = str(appointment_type_id)

    for provider in active_providers:
        windows = windows_by_provider[provider.id]
        provider_bookings = bookings_by_provider.get(provider.id, [])

        # Check max daily limit
        booking_count = len(provider_bookings)
        is_maxed = check_max_daily(
            booking_count, provider.max_daily_appointments
        )

        # Subtract bookings from windows and apply buffer
        open_intervals = subtract_bookings(windows, provider_bookings)
        open_intervals = apply_buffer(open_intervals, provider.buffer_minutes)

        max_overbook = _get_max_overbook(
            overbook_rules, provider.id, appt_type_str
        )
        if not open_intervals and not max_overbook:
            continue

        # Track rooms used by this provider today
        provider_rooms_used = list(
            {str(b.room_id) for b in provider_bookings}
        )
        provider_id_str = str(provider.id)

        # Generate normal candidate slots per room (skip loop entirely when maxed)
        if not is_maxed and open_intervals:
            for room in compatible_rooms:
                room_bookings = bookings_by_room.get(room.id, [])
                room_id_str = str(room.id)

                for window in open_intervals:
                    room_free = check_room_availability(window, room_bookings)
                    for free_interval in room_free:
                        candidates = generate_slots(
                            start=free_interval[0],
                            end=free_interval[1],
                            duration_minutes=duration,
                            increment_minutes=settings.SLOT_INCREMENT_MINUTES,
                        )
                        for slot_start, slot_end in candidates:
                            start_iso = slot_start.isoformat()
                            slot_key = (start_iso, provider_id_str, room_id_str)
                            if slot_key in seen_slot_keys:
                                continue
                            seen_slot_keys.add(slot_key)

                            quality = score_slot(
                                slot_start=slot_start,
                                slot_end=slot_end,
                                provider_bookings=provider_bookings,
                                preferred_start=preferred_start,
                                preferred_end=preferred_end,
                                provider_rooms_used=provider_rooms_used,
                                room_id=room_id_str,
                                is_overbooked=False,
                            )
                            slots.append({
                                "start": start_iso,
                                "end": slot_end.isoformat(),
                                "provider_id": provider_id_str,
                                "provider_name": provider.name,
                                "room_id": room_id_str,
                                "room_name": room.name,
                                "quality_score": quality,
                                "is_overbooked": False,
                            })

        # Overbooking slots
        if max_overbook > 0 and booking_count < (
            provider.max_daily_appointments + max_overbook
        ):
            overbook_windows = open_intervals if open_intervals else windows
            for room in compatible_rooms:
                room_id_str = str(room.id)
                for window in overbook_windows:
                    candidates = generate_slots(
                        start=window[0],
                        end=window[1],
                        duration_minutes=duration,
                        increment_minutes=settings.SLOT_INCREMENT_MINUTES,
                    )
                    for slot_start, slot_end in candidates:
                        start_iso = slot_start.isoformat()
                        slot_key = (start_iso, provider_id_str, room_id_str)
                        if slot_key in seen_slot_keys:
                            continue
                        seen_slot_keys.add(slot_key)

                        quality = score_slot(
                            slot_start=slot_start,
                            slot_end=slot_end,
                            provider_bookings=provider_bookings,
                            preferred_start=preferred_start,
                            preferred_end=preferred_end,
                            provider_rooms_used=provider_rooms_used,
                            room_id=room_id_str,
                            is_overbooked=True,
                        )
                        slots.append({
                            "start": start_iso,
                            "end": slot_end.isoformat(),
                            "provider_id": provider_id_str,
                            "provider_name": provider.name,
                            "room_id": room_id_str,
                            "room_name": room.name,
                            "quality_score": quality,
                            "is_overbooked": True,
                        })

    # 7. Sort by quality score descending
    slots.sort(key=lambda s: s["quality_score"], reverse=True)
    return slots


async def find_next_available_date(
    session: AsyncSession,
    appointment_type_id: str | uuid.UUID,
    start_date: date,
    max_days: int = 14,
    provider_id: str | uuid.UUID | None = None,
) -> date | None:
    """Scan forward up to *max_days* to find the next date with slots."""
    appt_type = await session.get(AppointmentType, appointment_type_id)
    if appt_type is None or not appt_type.enabled:
        return None

    capped_days = max(1, min(max_days, MAX_NEXT_AVAILABLE_LOOKAHEAD_DAYS))
    for offset in range(1, capped_days + 1):
        check_date = start_date + timedelta(days=offset)
        result = await find_available_slots(
            session,
            check_date,
            appointment_type_id,
            provider_id=provider_id,
        )
        if result:
            return check_date
    return None


def _get_max_overbook(
    rules: list,
    provider_id: str | uuid.UUID,
    appointment_type_id: str | uuid.UUID,
) -> int:
    """Find applicable max_overbook value from overbooking rules.

    Priority: provider+type specific > provider-only > global.
    """
    provider_str = str(provider_id)
    appt_str = str(appointment_type_id)
    provider_only_best = 0
    global_best = 0
    has_provider_only = False

    for rule in rules:
        # Provider + type specific
        if (
            rule.provider_id
            and str(rule.provider_id) == provider_str
            and rule.appointment_type_id
            and str(rule.appointment_type_id) == appt_str
        ):
            return rule.max_overbook
        # Provider-only
        if (
            rule.provider_id
            and str(rule.provider_id) == provider_str
            and not rule.appointment_type_id
        ):
            has_provider_only = True
            provider_only_best = max(provider_only_best, rule.max_overbook)
        # Global
        if not rule.provider_id and not rule.appointment_type_id:
            global_best = max(global_best, rule.max_overbook)

    return provider_only_best if has_provider_only else global_best
