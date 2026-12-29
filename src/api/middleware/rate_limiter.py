"""In-memory sliding-window rate limiter middleware.

Tracks request counts per client IP within a rolling window with bounded
client tracking to prevent unbounded memory growth. Suitable for
single-process deployments; replace with Redis-backed implementation for
multi-process / production.
"""

from __future__ import annotations

import time as _time
from collections import OrderedDict, deque

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp


class RateLimiterMiddleware(BaseHTTPMiddleware):
    """Bounded in-memory sliding-window rate limiter with LRU client eviction."""

    def __init__(
        self,
        app: ASGIApp,
        max_requests: int = 200,
        window_seconds: int = 60,
        max_clients: int = 10_000,
        exempt_paths: tuple[str, ...] = ("/api/health",),
    ) -> None:
        super().__init__(app)
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_clients = max(max_clients, 1)
        self.exempt_paths = exempt_paths
        self._requests: OrderedDict[str, deque[float]] = OrderedDict()

    def _client_ip(self, request: Request) -> str:
        """Extract the client IP from the request."""
        if request.client:
            return request.client.host
        return "unknown"

    def _prune_stale_clients(self, cutoff: float) -> None:
        """Drop expired client buckets and enforce max_clients bound via LRU."""
        stale = [
            ip for ip, timestamps in self._requests.items()
            if not timestamps or timestamps[-1] <= cutoff
        ]
        for ip in stale:
            del self._requests[ip]

        while len(self._requests) >= self.max_clients:
            self._requests.popitem(last=False)

    async def dispatch(self, request: Request, call_next) -> Response:
        """Check rate limit before forwarding the request."""
        if request.url.path in self.exempt_paths:
            return await call_next(request)

        client = self._client_ip(request)
        now = _time.monotonic()
        cutoff = now - self.window_seconds

        bucket = self._requests.get(client)
        if bucket is not None:
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                del self._requests[client]
                bucket = None
            else:
                self._requests.move_to_end(client)

        if bucket is not None and len(bucket) >= self.max_requests:
            retry_after = int(self.window_seconds - (now - bucket[0]))
            return JSONResponse(
                status_code=429,
                content={
                    "error": {
                        "code": "RATE_LIMITED",
                        "message": "Too many requests",
                        "details": [],
                    }
                },
                headers={"Retry-After": str(max(retry_after, 1))},
            )

        if bucket is None:
            if len(self._requests) >= self.max_clients:
                self._prune_stale_clients(cutoff)
            bucket = deque()
            self._requests[client] = bucket

        bucket.append(now)
        return await call_next(request)
