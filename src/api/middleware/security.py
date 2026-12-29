"""ASGI security middleware: request body size cap and defensive headers."""

from __future__ import annotations

from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class _PayloadTooLargeError(Exception):
    """Internal signal raised when a streamed request exceeds max_bytes."""


class MaxBodySizeMiddleware:
    """Pure ASGI middleware enforcing an upper bound on HTTP request body size.

    Checks both the ``Content-Length`` header (fast rejection) and cumulative
    streamed body bytes (protects chunked / spoofed requests).
    """

    def __init__(self, app: ASGIApp, max_bytes: int = 1_048_576) -> None:
        self.app = app
        self.max_bytes = max(max_bytes, 1)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Fast-path header check
        for header_name, header_value in scope.get("headers", []):
            if header_name.lower() == b"content-length":
                try:
                    content_length = int(header_value.decode("ascii"))
                except (UnicodeDecodeError, ValueError):
                    response = self._invalid_content_length_response()
                    await response(scope, receive, send)
                    return

                if content_length < 0:
                    response = self._invalid_content_length_response()
                    await response(scope, receive, send)
                    return

                if content_length > self.max_bytes:
                    response = self._too_large_response()
                    await response(scope, receive, send)
                    return

        received_bytes = 0
        overflowed = False
        response_started = False

        async def _limited_receive() -> Message:
            nonlocal received_bytes, overflowed
            if overflowed:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                body = message.get("body", b"")
                received_bytes += len(body)
                if received_bytes > self.max_bytes:
                    overflowed = True
                    raise _PayloadTooLargeError()
            return message

        async def _guarded_send(message: Message) -> None:
            nonlocal response_started
            if overflowed:
                # Suppress any 400/500 response emitted after FastAPI catches
                # _PayloadTooLargeError so the middleware returns 413 cleanly.
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, _limited_receive, _guarded_send)
        except _PayloadTooLargeError:
            pass
        except Exception:
            if not overflowed:
                raise

        if overflowed and not response_started:
            response = self._too_large_response()
            await response(scope, receive, send)

    def _invalid_content_length_response(self) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Invalid Content-Length header",
                    "details": [],
                }
            },
        )

    def _too_large_response(self) -> JSONResponse:
        return JSONResponse(
            status_code=413,
            content={
                "error": {
                    "code": "PAYLOAD_TOO_LARGE",
                    "message": (
                        f"Request body exceeds maximum allowed size of "
                        f"{self.max_bytes} bytes"
                    ),
                    "details": [],
                }
            },
        )


class SecurityHeadersMiddleware:
    """Pure ASGI middleware attaching defensive HTTP response headers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")

        async def _send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {name.lower() for name, _ in headers}

                defaults = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                ]
                if path.startswith("/api/"):
                    defaults.append((b"cache-control", b"no-store"))

                for name, value in defaults:
                    if name not in existing:
                        headers.append((name, value))

                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send_with_headers)
