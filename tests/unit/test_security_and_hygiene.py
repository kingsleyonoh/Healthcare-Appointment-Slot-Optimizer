"""Regression unit tests for security, reliability, and secret hygiene."""

from __future__ import annotations

import asyncio
import hmac
import json
import threading
import time as _time
from collections import deque
from datetime import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.api.middleware.auth import create_api_key_dependency
from src.api.middleware.rate_limiter import RateLimiterMiddleware
from src.api.middleware.security import (
    MaxBodySizeMiddleware,
    SecurityHeadersMiddleware,
)
from src.config import Settings, get_settings
from src.db.session import get_engine
from src.integrations.notification_hub import NotificationHubClient
from src.lib.cache import AvailabilityCache
from src.lib.errors import register_error_handlers
from src.lib.logger import sanitize_secrets
from src.lib.pagination import MAX_PAGE, PaginationParams
from src.lib.time_utils import generate_slots

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


class TestNotificationHubSecurity:
    """Verify Notification Hub defaults strictly disabled and enforces timeouts/redirects."""

    def test_settings_default_notification_hub_strictly_disabled(self, monkeypatch):
        for var in (
            "NOTIFICATION_HUB_ENABLED",
            "NOTIFICATION_HUB_URL",
            "NOTIFICATION_HUB_API_KEY",
        ):
            monkeypatch.delenv(var, raising=False)

        settings = Settings(_env_file=None)
        assert settings.NOTIFICATION_HUB_ENABLED is False
        assert settings.NOTIFICATION_HUB_URL == ""
        assert settings.NOTIFICATION_HUB_API_KEY == ""

    async def test_client_default_constructor_is_disabled(self):
        client = NotificationHubClient()
        assert client.is_enabled is False

        with patch("src.integrations.notification_hub.httpx.AsyncClient") as mock_cls:
            await client.emit("appointment.booked", {"booking_id": "1"})
            mock_cls.assert_not_called()

    async def test_client_rejects_non_http_url_schemes(self):
        client = NotificationHubClient(
            url="file:///etc/passwd", api_key="secret", enabled=True,
        )
        assert client.is_enabled is False

        with patch("src.integrations.notification_hub.httpx.AsyncClient") as mock_cls:
            await client.emit("appointment.booked", {"booking_id": "1"})
            mock_cls.assert_not_called()

    async def test_client_enforces_timeouts_and_disables_redirects(self):
        client = NotificationHubClient(
            url="https://hub.example.test",
            api_key="test-key",
            enabled=True,
            timeout=4.0,
            connect_timeout=1.5,
        )

        with patch("src.integrations.notification_hub.httpx.AsyncClient") as mock_cls:
            mock_http = AsyncMock()
            mock_resp = MagicMock(status_code=202)
            mock_http.post = AsyncMock(return_value=mock_resp)
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_http)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)

            await client.emit("appointment.booked", {"booking_id": "abc"})

            client_kwargs = mock_cls.call_args.kwargs
            assert client_kwargs["follow_redirects"] is False
            assert isinstance(client_kwargs["timeout"], httpx.Timeout)
            assert client_kwargs["timeout"].connect == 1.5
            assert client_kwargs["timeout"].read == 4.0

            post_kwargs = mock_http.post.call_args.kwargs
            assert post_kwargs["follow_redirects"] is False
            assert isinstance(post_kwargs["timeout"], httpx.Timeout)

    async def test_client_sanitizes_secrets_in_warning_logs(self, caplog):
        client = NotificationHubClient(
            url="https://hub.example.test",
            api_key="super-secret-hub-key",
            enabled=True,
        )

        with patch("src.integrations.notification_hub.httpx.AsyncClient") as mock_cls:
            mock_http = AsyncMock()
            mock_http.post = AsyncMock(
                side_effect=RuntimeError(
                    "failed with x-api-key=super-secret-hub-key and postgresql://u:pw@db/app"
                )
            )
            mock_cls.return_value.__aenter__ = AsyncMock(return_value=mock_http)
            mock_cls.return_value.__aexit__ = AsyncMock(return_value=False)

            with caplog.at_level("WARNING"):
                await client.emit("appointment.booked", {"booking_id": "abc"})

        assert "super-secret-hub-key" not in caplog.text
        assert "u:pw@" not in caplog.text


class TestAuthHygiene:
    """Verify constant-time key verification and fail-closed defaults."""

    def test_empty_valid_keys_fails_closed(self):
        app = FastAPI()
        register_error_handlers(app)
        verify = create_api_key_dependency([])

        @app.get("/protected")
        async def protected(key=verify):
            return {"ok": True}

        client = TestClient(app)
        assert client.get("/protected", headers={"X-API-Key": "anything"}).status_code == 401
        assert client.get("/protected", headers={"X-API-Key": ""}).status_code == 401

    def test_uses_constant_time_compare_digest(self):
        app = FastAPI()
        register_error_handlers(app)
        verify = create_api_key_dependency(["key-1", "key-2"])

        @app.get("/protected")
        async def protected(key=verify):
            return {"ok": True}

        client = TestClient(app)
        with patch("src.api.middleware.auth.hmac.compare_digest", wraps=hmac.compare_digest) as spy:
            resp = client.get("/protected", headers={"X-API-Key": "key-1"})
            assert resp.status_code == 200
            # Evaluates all configured keys to avoid position-leak timing
            assert spy.call_count == 2

    def test_dynamic_dependency_reads_current_settings(self, monkeypatch):
        app = FastAPI()
        register_error_handlers(app)
        verify = create_api_key_dependency()

        @app.get("/protected")
        async def protected(key=verify):
            return {"ok": True}

        client = TestClient(app)
        monkeypatch.setenv("API_KEYS", "rotated-key-999")
        get_settings.cache_clear()
        try:
            resp_old = client.get("/protected", headers={"X-API-Key": "dev-key-1"})
            resp_new = client.get("/protected", headers={"X-API-Key": "rotated-key-999"})
            assert resp_old.status_code == 401
            assert resp_new.status_code == 200
        finally:
            get_settings.cache_clear()


class TestMiddlewareSecurity:
    """Verify body size cap, security headers, CORS, and bounded rate limiter."""

    def test_max_body_size_rejects_large_content_length(self):
        app = FastAPI()
        app.add_middleware(MaxBodySizeMiddleware, max_bytes=64)

        @app.post("/echo")
        async def echo(body: dict):
            return body

        client = TestClient(app)
        resp = client.post("/echo", json={"data": "x" * 200})
        assert resp.status_code == 413
        body = resp.json()
        assert body["error"]["code"] == "PAYLOAD_TOO_LARGE"

    def test_max_body_size_rejects_streamed_oversized_body_without_content_length(self):
        app = FastAPI()
        app.add_middleware(MaxBodySizeMiddleware, max_bytes=32)

        @app.post("/raw")
        async def raw():
            return {"ok": True}

        async def _run():
            received = []

            async def receive():
                return {"type": "http.request", "body": b"a" * 64, "more_body": False}

            async def send(msg):
                received.append(msg)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/raw",
                "raw_path": b"/raw",
                "query_string": b"",
                "headers": [],
            }
            # Trigger reading the body inside the app
            async def reading_app(scope, receive, send):
                await receive()

            middleware = MaxBodySizeMiddleware(reading_app, max_bytes=32)
            await middleware(scope, receive, send)
            return received

        messages = asyncio.run(_run())
        assert messages[0]["status"] == 413

    def test_max_body_size_real_fastapi_json_endpoint_full_stack(self):
        """Spoofed small Content-Length, chunked overflow, and negative Content-Length."""
        app = FastAPI()
        register_error_handlers(app)
        app.add_middleware(RateLimiterMiddleware, max_requests=100, window_seconds=60)
        app.add_middleware(MaxBodySizeMiddleware, max_bytes=32)
        app.add_middleware(SecurityHeadersMiddleware)

        handler_called = False

        @app.post("/api/echo")
        async def echo(body: dict):
            nonlocal handler_called
            handler_called = True
            return body

        async def _send_raw_asgi(
            headers: list[tuple[bytes, bytes]],
            chunks: list[bytes],
        ) -> tuple[int, dict, dict[bytes, bytes]]:
            idx = 0

            async def receive():
                nonlocal idx
                if idx < len(chunks):
                    chunk = chunks[idx]
                    idx += 1
                    return {
                        "type": "http.request",
                        "body": chunk,
                        "more_body": idx < len(chunks),
                    }
                return {"type": "http.request", "body": b"", "more_body": False}

            sent: list[dict] = []

            async def send(msg):
                sent.append(msg)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/echo",
                "raw_path": b"/api/echo",
                "query_string": b"",
                "headers": headers,
                "client": ("127.0.0.1", 12345),
            }
            await app(scope, receive, send)
            start = next(m for m in sent if m["type"] == "http.response.start")
            body_bytes = b"".join(
                m.get("body", b"") for m in sent if m["type"] == "http.response.body"
            )
            resp_headers = {k.lower(): v for k, v in start.get("headers", [])}
            return start["status"], json.loads(body_bytes.decode("utf-8")), resp_headers

        # (a) Spoofed small Content-Length: 5 with 58-byte JSON body -> 413 (never 400)
        payload_58 = b'{"data":"' + (b"x" * 47) + b'"}'
        assert len(payload_58) == 58
        status_spoof, body_spoof, headers_spoof = asyncio.run(
            _send_raw_asgi(
                headers=[
                    (b"content-type", b"application/json"),
                    (b"content-length", b"5"),
                ],
                chunks=[payload_58],
            )
        )
        assert status_spoof == 413
        assert body_spoof["error"]["code"] == "PAYLOAD_TOO_LARGE"
        assert headers_spoof[b"x-content-type-options"] == b"nosniff"
        assert handler_called is False

        # (b) Multi-frame chunked JSON body > max_bytes (no Content-Length) -> 413
        chunked_payload = b'{"data":"' + (b"y" * 47) + b'"}'
        chunks = [chunked_payload[:15], chunked_payload[15:30], chunked_payload[30:]]
        status_chunked, body_chunked, _ = asyncio.run(
            _send_raw_asgi(
                headers=[
                    (b"content-type", b"application/json"),
                    (b"transfer-encoding", b"chunked"),
                ],
                chunks=chunks,
            )
        )
        assert status_chunked == 413
        assert body_chunked["error"]["code"] == "PAYLOAD_TOO_LARGE"
        assert handler_called is False

        # (c) Negative Content-Length: -1 -> 400 VALIDATION_ERROR
        status_neg, body_neg, _ = asyncio.run(
            _send_raw_asgi(
                headers=[
                    (b"content-type", b"application/json"),
                    (b"content-length", b"-1"),
                ],
                chunks=[b"{}"],
            )
        )
        assert status_neg == 400
        assert body_neg["error"]["code"] == "VALIDATION_ERROR"
        assert handler_called is False

        # (d) Valid small JSON body <= 32 bytes succeeds with 200
        status_ok, body_ok, _ = asyncio.run(
            _send_raw_asgi(
                headers=[
                    (b"content-type", b"application/json"),
                    (b"content-length", b"11"),
                ],
                chunks=[b'{"ok":true}'],
            )
        )
        assert status_ok == 200
        assert body_ok == {"ok": True}
        assert handler_called is True

    def test_security_headers_attached(self):
        app = FastAPI()
        app.add_middleware(SecurityHeadersMiddleware)

        @app.get("/api/ping")
        async def ping():
            return {"ok": True}

        client = TestClient(app)
        resp = client.get("/api/ping")
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["referrer-policy"] == "no-referrer"
        assert resp.headers["cache-control"] == "no-store"

    def test_cors_disabled_by_default_and_explicit_when_configured(self, monkeypatch):
        from src.main import create_app

        monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
        get_settings.cache_clear()
        try:
            app_default = create_app()
            client = TestClient(app_default)
            resp = client.options(
                "/api/health",
                headers={
                    "Origin": "https://evil.example",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert "access-control-allow-origin" not in resp.headers
        finally:
            get_settings.cache_clear()

        monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://clinic.example.com")
        get_settings.cache_clear()
        try:
            app_cors = create_app()
            client = TestClient(app_cors)
            allowed = client.options(
                "/api/health",
                headers={
                    "Origin": "https://clinic.example.com",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert allowed.headers.get("access-control-allow-origin") == "https://clinic.example.com"
            assert allowed.headers.get("access-control-allow-credentials") != "true"

            denied = client.options(
                "/api/health",
                headers={
                    "Origin": "https://evil.example",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert "access-control-allow-origin" not in denied.headers
        finally:
            get_settings.cache_clear()

    def test_cors_rejects_wildcard_origin_fail_closed(self, monkeypatch):
        from src.main import create_app

        monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "*")
        get_settings.cache_clear()
        try:
            assert get_settings().cors_origins_list == []
            app_wc = create_app()
            client = TestClient(app_wc)
            resp = client.options(
                "/api/health",
                headers={
                    "Origin": "https://evil.example",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert "access-control-allow-origin" not in resp.headers
        finally:
            get_settings.cache_clear()

        monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://clinic.example.com, *")
        get_settings.cache_clear()
        try:
            assert get_settings().cors_origins_list == ["https://clinic.example.com"]
        finally:
            get_settings.cache_clear()

    def test_rate_limiter_bounds_tracked_clients_and_exempts_health(self):
        app = FastAPI()
        limiter_ref: list[RateLimiterMiddleware] = []

        class InspectableLimiter(RateLimiterMiddleware):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                limiter_ref.append(self)

        app.add_middleware(InspectableLimiter, max_requests=2, window_seconds=60, max_clients=3)

        @app.get("/api/health")
        async def health():
            return {"status": "healthy"}

        @app.get("/ping")
        async def ping():
            return {"ok": True}

        client = TestClient(app)
        # Health is exempt even beyond max_requests
        for _ in range(5):
            assert client.get("/api/health").status_code == 200

        # Simulate distinct client IPs exceeding max_clients using real deques
        limiter = limiter_ref[0]
        now = _time.monotonic()
        for idx in range(10):
            limiter._requests[f"10.0.0.{idx}"] = deque([now])
        limiter._prune_stale_clients(cutoff=0.0)
        assert len(limiter._requests) <= 3

    def test_rate_limiter_uses_lru_eviction(self):
        app = FastAPI()
        limiter_ref: list[RateLimiterMiddleware] = []

        class InspectableLimiter(RateLimiterMiddleware):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                limiter_ref.append(self)

        app.add_middleware(InspectableLimiter, max_requests=5, window_seconds=60, max_clients=2)

        @app.get("/ping")
        async def ping():
            return {"ok": True}

        async def _hit(ip: str) -> int:
            sent: list[dict] = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(msg):
                sent.append(msg)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/ping",
                "raw_path": b"/ping",
                "query_string": b"",
                "headers": [],
                "client": (ip, 1234),
            }
            await app(scope, receive, send)
            return next(m for m in sent if m["type"] == "http.response.start")["status"]

        async def _scenario():
            # Insert client A, then client B, then access client A (becomes MRU)
            assert await _hit("10.0.0.1") == 200
            assert await _hit("10.0.0.2") == 200
            assert await _hit("10.0.0.1") == 200
            # Inserting client C must evict LRU client B, keeping client A
            assert await _hit("10.0.0.3") == 200

        asyncio.run(_scenario())
        limiter = limiter_ref[0]
        assert "10.0.0.1" in limiter._requests
        assert "10.0.0.3" in limiter._requests
        assert "10.0.0.2" not in limiter._requests


class TestSchedulerDispatchSafety:
    """Verify APScheduler _dispatch_coro timeout cancellation and shutdown race safety."""

    def test_dispatch_coro_cancels_timed_out_coroutine(self, monkeypatch):
        from src import main as main_mod

        monkeypatch.setattr(main_mod, "_JOB_TIMEOUT_SECONDS", 0.05)

        loop = asyncio.new_event_loop()
        loop_ready = threading.Event()

        def _run_loop():
            asyncio.set_event_loop(loop)
            loop.call_soon(loop_ready.set)
            loop.run_forever()

        thread = threading.Thread(target=_run_loop, daemon=True)
        thread.start()
        loop_ready.wait(timeout=2.0)

        cancelled = threading.Event()
        completed_after_sleep = threading.Event()

        async def _slow_job():
            try:
                await asyncio.sleep(5.0)
                completed_after_sleep.set()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        try:
            main_mod._dispatch_coro(_slow_job(), loop, "slow_test_job")
            assert cancelled.wait(timeout=2.0), "Timed-out coroutine was not cancelled"
            assert not completed_after_sleep.is_set()
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=2.0)
            loop.close()

    def test_dispatch_coro_skips_when_loop_closed_or_stopped_without_asyncio_run(self):
        from src import main as main_mod

        stopped_loop = asyncio.new_event_loop()
        ran = False

        async def _should_not_run():
            nonlocal ran
            ran = True

        coro1 = _should_not_run()
        with patch("src.main.asyncio.run") as mock_run:
            main_mod._dispatch_coro(coro1, stopped_loop, "stopped_loop_job")
            mock_run.assert_not_called()
        assert ran is False
        assert coro1.cr_frame is None  # coroutine was cleanly closed

        stopped_loop.close()
        coro2 = _should_not_run()
        with patch("src.main.asyncio.run") as mock_run:
            main_mod._dispatch_coro(coro2, stopped_loop, "closed_loop_job")
            mock_run.assert_not_called()
        assert ran is False
        assert coro2.cr_frame is None

    def test_dispatch_coro_runs_via_asyncio_run_only_when_loop_is_none(self):
        from src import main as main_mod

        ran = False

        async def _standalone_job():
            nonlocal ran
            ran = True

        main_mod._dispatch_coro(_standalone_job(), None, "standalone_job")
        assert ran is True

    async def test_lifespan_shutdown_cancels_active_job_before_engine_dispose(self):
        from src import main as main_mod

        events: list[str] = []
        started = asyncio.Event()

        async def _in_flight_job():
            started.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                events.append("job_cancelled")
                raise

        fake_engine = MagicMock()

        async def _dispose():
            events.append("engine_disposed")

        fake_engine.dispose = _dispose

        app = FastAPI()
        with patch("src.main.get_engine", return_value=fake_engine):
            async with main_mod._lifespan(app):
                loop = asyncio.get_running_loop()
                future = asyncio.run_coroutine_threadsafe(_in_flight_job(), loop)
                with main_mod._ACTIVE_JOB_FUTURES_LOCK:
                    main_mod._ACTIVE_JOB_FUTURES.add(future)
                future.add_done_callback(main_mod._discard_active_future)
                await asyncio.wait_for(started.wait(), timeout=2.0)

        assert events == ["job_cancelled", "engine_disposed"]


class TestSanitizationAndBounds:
    """Verify secret redaction, pool bounds, cache bounds, pagination & time guards."""

    def test_sanitize_secrets_redacts_urls_bearer_and_keys(self):
        raw = (
            "DB postgresql+asyncpg://admin:s3cr3tPass@db.internal:5432/prod "
            "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
            "X-API-Key: my-live-key password=topsecret"
        )
        cleaned = sanitize_secrets(raw)
        assert "s3cr3tPass" not in cleaned
        assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
        assert "my-live-key" not in cleaned
        assert "topsecret" not in cleaned
        assert "postgresql+asyncpg://***:***@db.internal:5432/prod" in cleaned

    def test_sanitize_secrets_handles_json_single_quotes_urls_at_plural_and_query(self):
        # Double-quoted JSON keys preserve valid JSON
        json_a = sanitize_secrets('{"api_key": "super-secret-value"}')
        assert "super-secret-value" not in json_a
        assert json.loads(json_a) == {"api_key": "[REDACTED]"}

        json_b = sanitize_secrets('{"X-API-Key":"abc"}')
        assert "abc" not in json_b
        assert json.loads(json_b) == {"X-API-Key": "[REDACTED]"}

        # Single-quoted dict keys
        py_dict = sanitize_secrets("{'X-API-Key': 'secretval'}")
        assert "secretval" not in py_dict
        assert py_dict == "{'X-API-Key': '[REDACTED]'}"

        # Password-only URL (empty username)
        pw_only = sanitize_secrets("postgresql://:onlypass@host/app")
        assert "onlypass" not in pw_only
        assert pw_only == "postgresql://***:***@host/app"

        # Password containing '@' characters
        at_pw = sanitize_secrets("postgresql://admin:p@ss@word@host/app")
        assert "p@ss" not in at_pw
        assert "word" not in at_pw
        assert at_pw == "postgresql://***:***@host/app"

        # Plural API_KEYS with comma-separated values
        plural = sanitize_secrets("API_KEYS=k1,k2")
        assert "k1" not in plural
        assert "k2" not in plural
        assert plural == "API_KEYS=[REDACTED]"

        # Query-string parameter must not consume trailing &foo=bar
        qs = sanitize_secrets("api_key=qsecret&foo=bar")
        assert "qsecret" not in qs
        assert qs == "api_key=[REDACTED]&foo=bar"

        # database_url and dsn keys
        db_kv = sanitize_secrets('{"database_url": "postgresql://u:p@host/db", "dsn": "pg://a:b@h/d"}')
        assert "postgresql://" not in db_kv
        assert "pg://" not in db_kv
        assert json.loads(db_kv) == {"database_url": "[REDACTED]", "dsn": "[REDACTED]"}

    def test_settings_repr_hides_secrets(self, monkeypatch):
        monkeypatch.setenv("API_KEYS", "live-secret-key")
        monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:supersecret@host:5432/db")
        monkeypatch.setenv("NOTIFICATION_HUB_API_KEY", "hub-secret-123")
        settings = Settings(_env_file=None)
        rendered = repr(settings)
        assert "live-secret-key" not in rendered
        assert "supersecret" not in rendered
        assert "hub-secret-123" not in rendered

    def test_5xx_http_exception_does_not_leak_internal_detail(self):
        app = FastAPI()
        register_error_handlers(app)

        @app.get("/boom")
        async def boom():
            raise HTTPException(
                status_code=502,
                detail="upstream postgresql://admin:secret@db/app failed",
            )

        client = TestClient(app)
        resp = client.get("/boom")
        assert resp.status_code == 502
        body = resp.json()
        assert body["error"]["code"] == "INTERNAL_ERROR"
        assert "secret" not in resp.text

    def test_db_engine_has_bounded_pool_and_pre_ping(self):
        get_engine.cache_clear()
        engine = get_engine()
        try:
            assert engine.echo is False
            assert engine.pool._pre_ping is True
            assert engine.pool.size() == get_settings().DB_POOL_SIZE
            assert engine.pool._max_overflow == get_settings().DB_MAX_OVERFLOW
            assert engine.pool._timeout == get_settings().DB_POOL_TIMEOUT
            assert engine.pool._recycle == get_settings().DB_POOL_RECYCLE
        finally:
            get_engine.cache_clear()

    def test_availability_cache_enforces_max_size(self):
        cache = AvailabilityCache(ttl_seconds=60.0, max_size=2)
        cache.set("k1", [1])
        cache.set("k2", [2])
        cache.set("k3", [3])
        assert len(cache._store) == 2
        assert cache.get("k1") is None
        assert cache.get("k2") == [2]
        assert cache.get("k3") == [3]

    def test_pagination_clamps_huge_page(self):
        params = PaginationParams(page=999_999, page_size=500)
        assert params.page == MAX_PAGE
        assert params.page_size == 100

    def test_generate_slots_rejects_non_positive_duration_or_increment(self):
        with pytest.raises(ValueError):
            generate_slots(time(9, 0), time(10, 0), duration_minutes=0)
        with pytest.raises(ValueError):
            generate_slots(time(9, 0), time(10, 0), duration_minutes=30, increment_minutes=0)
        with pytest.raises(ValueError):
            generate_slots(time(9, 0), time(10, 0), duration_minutes=30, buffer_minutes=-5)

    async def test_health_endpoint_times_out_stalled_database(self, monkeypatch):
        from src.api import health as health_mod

        async def _hang():
            await asyncio.sleep(5)

        monkeypatch.setattr(health_mod, "_ping_database", _hang)
        monkeypatch.setattr(health_mod, "_HEALTH_DB_TIMEOUT_SECONDS", 0.05)

        result = await health_mod.health_check()
        assert result["status"] == "degraded"
        assert result["database"] == "disconnected"


class TestRepoIgnoreHygiene:
    """Verify .gitignore and .dockerignore block secret files."""

    @pytest.mark.parametrize(
        "pattern",
        [".env*", "!.env.example", "**/credentials.json", "**/*.key", "**/*.pem"],
    )
    def test_gitignore_contains_secret_patterns(self, pattern: str):
        content = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        assert pattern in content.splitlines()

    @pytest.mark.parametrize(
        "pattern",
        [".env*", "**/credentials.json", "**/*.key", "**/*.pem"],
    )
    def test_dockerignore_contains_secret_patterns(self, pattern: str):
        content = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
        assert pattern in content.splitlines()
