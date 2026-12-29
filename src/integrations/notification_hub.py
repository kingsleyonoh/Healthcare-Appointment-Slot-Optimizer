"""Notification Hub client — fire-and-forget event emitter.

Sends events to the Event-Driven Notification Hub over HTTP.
Strictly disabled by default unless ``enabled=True`` and a valid HTTP(S)
``url`` is configured. Enforces bounded connect/read/write/pool timeouts
and disables HTTP redirects so API keys are never forwarded off-origin.
All errors are swallowed so booking operations are never blocked.

Hub expects: ``{"event_type": "...", "event_id": "...", "payload": {...}}``
"""

from __future__ import annotations

import logging
import uuid
from urllib.parse import urlsplit

import httpx

from src.lib.logger import sanitize_secrets

logger = logging.getLogger(__name__)

_ALLOWED_SCHEMES = frozenset({"http", "https"})


def _normalize_url(url: str) -> str:
    """Validate and normalize an HTTP(S) base URL; return '' if invalid."""
    raw = (url or "").strip().rstrip("/")
    if not raw:
        return ""
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES or not parsed.netloc:
        logger.warning("Notification Hub disabled: invalid URL scheme or host")
        return ""
    return raw


class NotificationHubClient:
    """Async HTTP client for the Notification Hub."""

    def __init__(
        self,
        *,
        url: str = "",
        api_key: str = "",
        enabled: bool = False,
        timeout: float = 5.0,
        connect_timeout: float = 2.0,
    ) -> None:
        self._url = _normalize_url(url)
        self._api_key = (api_key or "").strip()
        self._enabled = bool(enabled) and bool(self._url)
        self._timeout = httpx.Timeout(
            connect=connect_timeout,
            read=timeout,
            write=timeout,
            pool=connect_timeout,
        )

    @property
    def is_enabled(self) -> bool:
        """Return ``True`` only when explicitly enabled with a valid URL."""
        return self._enabled

    async def emit(self, event_type: str, data: dict) -> None:
        """Fire-and-forget: POST an event to the hub. Never raises."""
        if not self._enabled or not self._url:
            return

        body = {
            "event_type": event_type,
            "event_id": f"{event_type}-{uuid.uuid4()}",
            "payload": data,
        }

        try:
            async with httpx.AsyncClient(
                timeout=self._timeout,
                follow_redirects=False,
            ) as client:
                response = await client.post(
                    f"{self._url}/api/events",
                    json=body,
                    headers={"X-API-Key": self._api_key},
                    timeout=self._timeout,
                    follow_redirects=False,
                )
                status_code = getattr(response, "status_code", None)
                if isinstance(status_code, int) and status_code >= 300:
                    logger.warning(
                        "Notification Hub returned HTTP %d for %s (redirects blocked)",
                        status_code,
                        event_type,
                    )
        except Exception as exc:
            logger.warning(
                "Notification Hub emit failed for %s (%s: %s)",
                event_type,
                type(exc).__name__,
                sanitize_secrets(str(exc)),
            )
