"""Integration regression tests for query batching, schedule bugfixes, and API bounds."""

from __future__ import annotations

import uuid
from datetime import date, time, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event

from src.booking.backfill import find_backfill_candidates
from src.db.models import (
    AppointmentType,
    Booking,
    Provider,
    ProviderAvailability,
    Room,
)
from src.jobs.no_show_marker import mark_no_shows
from src.jobs.stats_calculator import calculate_stats
from src.main import create_app
from src.optimizer.engine import availability_cache, find_available_slots

API_KEY = "dev-key-1"
HEADERS = {"X-API-Key": API_KEY}


def _next_weekday(dow: int = 0) -> date:
    today = date.today()
    days_ahead = dow - today.weekday()
    if days_ahead <= 0:
        days_ahead += 7
    return today + timedelta(days=days_ahead)


@pytest.fixture
def app():
    return create_app()


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


class _QueryCounter:
    """Context manager that counts SQL queries executed on a SQLAlchemy async engine."""

    def __init__(self, async_engine):
        self._sync_engine = async_engine.sync_engine
        self.count = 0

    def _on_execute(self, conn, cursor, statement, parameters, context, executemany):
        self.count += 1

    def __enter__(self):
        event.listen(self._sync_engine, "before_cursor_execute", self._on_execute)
        return self

    def __exit__(self, exc_type, exc, tb):
        event.remove(self._sync_engine, "before_cursor_execute", self._on_execute)


class TestQueryCountRegressions:
    """Ensure N+1 queries stay eliminated across optimizer, no-show marker, and stats."""

    async def test_find_available_slots_uses_constant_batched_queries(
        self, async_engine, async_session,
    ):
        availability_cache.invalidate_all()
        target = _next_weekday(0)

        appt_type = AppointmentType(
            name="BatchCheck",
            duration_minutes=30,
            required_room_type="consultation",
            required_equipment=[],
            enabled=True,
        )
        async_session.add(appt_type)

        providers = [
            Provider(
                name=f"Dr. Batch-{i}",
                specialty="General",
                max_daily_appointments=20,
                buffer_minutes=0,
                enabled=True,
            )
            for i in range(6)
        ]
        rooms = [
            Room(name=f"BatchRoom-{i}", room_type="consultation", equipment=[], enabled=True)
            for i in range(8)
        ]
        async_session.add_all(providers + rooms)
        await async_session.flush()

        for prov in providers:
            async_session.add(
                ProviderAvailability(
                    provider_id=prov.id,
                    day_of_week=0,
                    start_time=time(8, 0),
                    end_time=time(17, 0),
                )
            )
        await async_session.flush()

        # Seed a few bookings
        for i in range(3):
            async_session.add(
                Booking(
                    request_id=f"batch-bk-{i}",
                    patient_name=f"Patient {i}",
                    provider_id=providers[i].id,
                    room_id=rooms[i].id,
                    appointment_type_id=appt_type.id,
                    date=target,
                    start_time=time(9 + i, 0),
                    end_time=time(9 + i, 30),
                    status="confirmed",
                )
            )
        await async_session.flush()

        # Cold cache: old N+1 code ran 4 + 2*6 + 6*8 = 64 queries!
        # Batched code runs <=6 queries (type, providers, rooms, avail, overbook, bookings).
        with _QueryCounter(async_engine) as cold_counter:
            slots = await find_available_slots(
                session=async_session,
                target_date=target,
                appointment_type_id=appt_type.id,
            )
        assert len(slots) > 0
        assert cold_counter.count <= 6, f"Expected <=6 cold queries, got {cold_counter.count}"

        # Warm cache skips availability query (<= 5 queries)
        with _QueryCounter(async_engine) as warm_counter:
            slots_warm = await find_available_slots(
                session=async_session,
                target_date=target,
                appointment_type_id=appt_type.id,
            )
        assert len(slots_warm) == len(slots)
        assert warm_counter.count <= 5, f"Expected <=5 warm queries, got {warm_counter.count}"

    async def test_mark_no_shows_avoids_n_plus_one_refresh_queries(
        self, async_engine, async_session,
    ):
        provider = Provider(name="Dr. BulkNoShow", specialty="General", enabled=True)
        appt_type = AppointmentType(
            name="BulkCheck",
            duration_minutes=30,
            required_room_type="consultation",
            required_equipment=[],
            enabled=True,
        )
        rooms = [
            Room(name=f"BulkRoom-{i}", room_type="consultation", equipment=[], enabled=True)
            for i in range(6)
        ]
        async_session.add_all([provider, appt_type, *rooms])
        await async_session.flush()

        yesterday = date.today() - timedelta(days=1)
        bookings = []
        for idx, room in enumerate(rooms):
            b = Booking(
                request_id=f"bulk-ns-{idx}",
                patient_name=f"Patient {idx}",
                provider_id=provider.id,
                room_id=room.id,
                appointment_type_id=appt_type.id,
                date=yesterday,
                start_time=time(9 + idx, 0),
                end_time=time(9 + idx, 30),
                status="confirmed",
            )
            bookings.append(b)
        async_session.add_all(bookings)
        await async_session.flush()

        with _QueryCounter(async_engine) as counter:
            marked = await mark_no_shows(session=async_session)

        assert marked == 6
        # 1 SELECT overdue + 1 bulk UPDATE (with RETURNING via synchronize_session='fetch')
        assert counter.count <= 2, f"Expected <=2 queries, got {counter.count}"
        for b in bookings:
            assert b.status == "no_show"

    async def test_calculate_stats_uses_combined_aggregate_query(
        self, async_engine, async_session,
    ):
        provider = Provider(name="Dr. StatsQ", specialty="General", enabled=True)
        async_session.add(provider)
        await async_session.flush()
        async_session.add(
            ProviderAvailability(
                provider_id=provider.id,
                day_of_week=date.today().weekday(),
                start_time=time(8, 0),
                end_time=time(12, 0),
            )
        )
        await async_session.flush()

        with _QueryCounter(async_engine) as counter:
            snapshot = await calculate_stats(session=async_session)

        assert snapshot.bookings_today == 0
        # 1 conditional count query + 1 enabled provider IDs + 1 today's availability
        assert counter.count <= 3, f"Expected <=3 queries, got {counter.count}"


class TestScheduleMultiProviderAndBounds:
    """Regression tests for multi-provider schedule bug and input bounds."""

    async def test_schedule_does_not_skip_days_when_one_provider_unavailable(self, client):
        """Regression: missing availability on Provider A must not skip Provider B or dates."""
        p1 = (
            await client.post(
                "/api/providers",
                json={"name": "Dr. MonOnly", "specialty": "General"},
                headers=HEADERS,
            )
        ).json()
        p2 = (
            await client.post(
                "/api/providers",
                json={"name": "Dr. MonTue", "specialty": "General"},
                headers=HEADERS,
            )
        ).json()

        # Provider 1: Monday only (dow=0)
        assert (
            await client.post(
                "/api/availability",
                json={
                    "provider_id": p1["id"],
                    "day_of_week": 0,
                    "start_time": "09:00",
                    "end_time": "12:00",
                },
                headers=HEADERS,
            )
        ).status_code == 201

        # Provider 2: Monday (dow=0) AND Tuesday (dow=1)
        for dow in (0, 1):
            assert (
                await client.post(
                    "/api/availability",
                    json={
                        "provider_id": p2["id"],
                        "day_of_week": dow,
                        "start_time": "09:00",
                        "end_time": "12:00",
                    },
                    headers=HEADERS,
                )
            ).status_code == 201

        monday = _next_weekday(0)
        tuesday = monday + timedelta(days=1)

        resp = await client.get(
            "/api/schedule",
            params={"date_from": monday.isoformat(), "date_to": tuesday.isoformat()},
            headers=HEADERS,
        )
        assert resp.status_code == 200
        entries = resp.json()["schedule"]
        pairs = {(e["date"], e["provider_id"]) for e in entries}
        assert (monday.isoformat(), p1["id"]) in pairs
        assert (monday.isoformat(), p2["id"]) in pairs
        assert (tuesday.isoformat(), p2["id"]) in pairs
        assert (tuesday.isoformat(), p1["id"]) not in pairs

    async def test_schedule_rejects_excessive_date_range(self, client):
        resp = await client.get(
            "/api/schedule",
            params={"date_from": "2026-01-01", "date_to": "2027-01-01"},
            headers=HEADERS,
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"

    async def test_schedule_rejects_malformed_provider_uuid_with_422(self, client):
        target = _next_weekday(0).isoformat()
        resp = await client.get(
            "/api/schedule",
            params={"date_from": target, "date_to": target, "provider_id": "not-a-uuid"},
            headers=HEADERS,
        )
        assert resp.status_code == 422


class TestApiInputBoundsAndGuards:
    """Verify input validation, payload bounds, and backfill limits."""

    async def test_slots_rejects_malformed_uuid_and_inverted_preferred_window(self, client):
        bad_uuid = await client.get(
            "/api/slots",
            params={"target_date": "2026-03-23", "appointment_type_id": "not-a-uuid"},
            headers=HEADERS,
        )
        assert bad_uuid.status_code == 422

        inverted = await client.get(
            "/api/slots",
            params={
                "target_date": "2026-03-23",
                "appointment_type_id": str(uuid.uuid4()),
                "preferred_start": "14:00",
                "preferred_end": "10:00",
            },
            headers=HEADERS,
        )
        assert inverted.status_code == 400
        assert inverted.json()["error"]["code"] == "VALIDATION_ERROR"

    async def test_booking_midnight_overflow_returns_400_not_500(self, client):
        prov = (
            await client.post(
                "/api/providers",
                json={"name": "Dr. Late", "specialty": "General"},
                headers=HEADERS,
            )
        ).json()
        room = (
            await client.post(
                "/api/rooms",
                json={"name": "LateRoom", "room_type": "consultation"},
                headers=HEADERS,
            )
        ).json()
        appt = (
            await client.post(
                "/api/appointment-types",
                json={
                    "name": "LateCheck",
                    "duration_minutes": 30,
                    "required_room_type": "consultation",
                },
                headers=HEADERS,
            )
        ).json()
        await client.post(
            "/api/availability",
            json={
                "provider_id": prov["id"],
                "day_of_week": 0,
                "start_time": "20:00",
                "end_time": "23:59",
            },
            headers=HEADERS,
        )

        resp = await client.post(
            "/api/bookings",
            json={
                "request_id": "late-overflow",
                "patient_name": "Night Owl",
                "provider_id": prov["id"],
                "room_id": room["id"],
                "appointment_type_id": appt["id"],
                "date": _next_weekday(0).isoformat(),
                "start_time": "23:45",
            },
            headers=HEADERS,
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"

    async def test_config_and_booking_validation_bounds(self, client):
        # Zero duration rejected with 422 (prevents slot-generation infinite loop)
        resp_dur = await client.post(
            "/api/appointment-types",
            json={
                "name": "ZeroDur",
                "duration_minutes": 0,
                "required_room_type": "consultation",
            },
            headers=HEADERS,
        )
        assert resp_dur.status_code == 422

        # Unknown provider FK on overbooking rule returns 404 (not 500)
        resp_fk = await client.post(
            "/api/overbooking-rules",
            json={"provider_id": str(uuid.uuid4()), "max_overbook": 1},
            headers=HEADERS,
        )
        assert resp_fk.status_code == 404

        # Invalid status filter on list bookings returns 422
        resp_status = await client.get(
            "/api/bookings", params={"status": "not_a_real_status"}, headers=HEADERS,
        )
        assert resp_status.status_code == 422

        # Inverted date range on list bookings returns 400
        resp_dates = await client.get(
            "/api/bookings",
            params={"date_from": "2026-05-10", "date_to": "2026-05-01"},
            headers=HEADERS,
        )
        assert resp_dates.status_code == 400

        # Oversized payload rejected with 413
        resp_large = await client.post(
            "/api/providers",
            content=("{" + '"name":"' + ("A" * 1_100_000) + '","specialty":"x"}').encode(),
            headers={**HEADERS, "Content-Type": "application/json"},
        )
        assert resp_large.status_code == 413
        assert resp_large.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

    async def test_backfill_candidates_respects_limit(self, async_session):
        provider = Provider(name="Dr. BackfillCap", specialty="General", enabled=True)
        appt_type = AppointmentType(
            name="CapType",
            duration_minutes=30,
            required_room_type="consultation",
            required_equipment=[],
            enabled=True,
        )
        rooms = [
            Room(name=f"CapRoom-{i}", room_type="consultation", equipment=[], enabled=True)
            for i in range(6)
        ]
        async_session.add_all([provider, appt_type, *rooms])
        await async_session.flush()

        target = _next_weekday(0)
        trigger = Booking(
            request_id="cap-trigger",
            patient_name="Trigger",
            provider_id=provider.id,
            room_id=rooms[0].id,
            appointment_type_id=appt_type.id,
            date=target,
            start_time=time(9, 0),
            end_time=time(9, 30),
            status="cancelled",
        )
        async_session.add(trigger)

        for idx in range(1, 6):
            async_session.add(
                Booking(
                    request_id=f"cap-cand-{idx}",
                    patient_name=f"Cand {idx}",
                    provider_id=provider.id,
                    room_id=rooms[idx].id,
                    appointment_type_id=appt_type.id,
                    date=target + timedelta(days=idx - 1),
                    start_time=time(10 + idx, 0),
                    end_time=time(10 + idx, 30),
                    status="cancelled",
                )
            )
        await async_session.flush()

        candidates = await find_backfill_candidates(
            session=async_session,
            cancelled_booking=trigger,
            limit=3,
        )
        assert len(candidates) == 3
        scores = [c["time_proximity_score"] for c in candidates]
        assert scores == sorted(scores, reverse=True)
