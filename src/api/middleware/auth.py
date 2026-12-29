"""API key authentication dependency.

Uses constant-time comparison (``hmac.compare_digest``) and fails closed
when no valid keys are configured.

Usage in a router::

    verify = create_api_key_dependency()  # reads current settings dynamically

    @router.get("/protected")
    async def protected(key=verify):
        ...
"""

from __future__ import annotations

import hmac
from collections.abc import Callable

from fastapi import Depends, Header, HTTPException

from src.config import get_settings


def _constant_time_match(candidate: str, valid_keys: list[str]) -> bool:
    """Compare *candidate* against every key in *valid_keys* in constant time."""
    if not candidate or not valid_keys:
        return False
    candidate_bytes = candidate.encode("utf-8")
    matched = False
    for key in valid_keys:
        if not key:
            continue
        if hmac.compare_digest(candidate_bytes, key.encode("utf-8")):
            matched = True
    return matched


def create_api_key_dependency(
    valid_keys: list[str] | Callable[[], list[str]] | None = None,
):
    """Return a FastAPI dependency that validates ``X-API-Key``.

    Args:
        valid_keys: Explicit list of allowed API keys, a zero-arg callable
            returning the list, or ``None`` to read ``get_settings().api_keys_list``
            dynamically on each request.
    """

    async def _verify_api_key(
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    ) -> str:
        if valid_keys is None:
            keys = get_settings().api_keys_list
        elif callable(valid_keys):
            keys = valid_keys()
        else:
            keys = valid_keys

        if x_api_key is None or not _constant_time_match(x_api_key, keys):
            raise HTTPException(
                status_code=401,
                detail={
                    "error": {
                        "code": "UNAUTHORIZED",
                        "message": "Invalid or missing API key",
                        "details": [],
                    }
                },
            )
        return x_api_key

    return Depends(_verify_api_key)
