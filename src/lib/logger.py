"""Structured logging setup using structlog.

Provides ``get_logger()`` for module-scoped loggers, ``configure_logging()``
to set the root level at startup, and ``sanitize_secrets()`` to redact
credentials from logs and error messages.
"""

from __future__ import annotations

import logging
import re
import sys
from typing import Any

import structlog

_SENSITIVE_KEY_NAMES = frozenset(
    {
        "api_key",
        "api_keys",
        "apikey",
        "apikeys",
        "x-api-key",
        "x_api_key",
        "authorization",
        "password",
        "passwd",
        "secret",
        "token",
        "database_url",
        "dsn",
        "credentials",
    }
)

_URL_CREDS_RE = re.compile(
    r"""([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]*):([^/\s?#"'<>]*)@"""
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+[^\s,;\"']+")
_SECRET_KEY_PATTERN = (
    r"(?:x[-_]api[-_]key|api[_-]?keys?|password|passwd|secret|token|"
    r"authorization|database[_-]?url|dsn)"
)
_KV_SECRET_RE = re.compile(
    rf"""(?i)(?P<prefix>(?P<kq>["']?)\b{_SECRET_KEY_PATTERN}\b(?P=kq)\s*[=:]\s*)"""
    r"""(?:"(?P<dqval>(?:\\.|[^"\\])*)"|'(?P<sqval>(?:\\.|[^'\\])*)'|"""
    r"""(?P<uval>[^\s,;&"'}\])]+(?:,[^\s,;&"'}\])=:]+(?=$|[\s,;&"'}\])]))*))"""
)


def _redact_kv(match: re.Match[str]) -> str:
    prefix = match.group("prefix")
    if match.group("dqval") is not None:
        return f'{prefix}"[REDACTED]"'
    if match.group("sqval") is not None:
        return f"{prefix}'[REDACTED]'"
    return f"{prefix}[REDACTED]"


def sanitize_secrets(text: str) -> str:
    """Redact credentials, tokens, and API keys from arbitrary text."""
    if not text:
        return text
    sanitized = _URL_CREDS_RE.sub(r"\1***:***@", text)
    sanitized = _BEARER_RE.sub(r"\1 [REDACTED]", sanitized)
    sanitized = _KV_SECRET_RE.sub(_redact_kv, sanitized)
    return sanitized


def _sanitize_value(value: Any) -> Any:
    """Recursively redact sensitive strings and dictionary entries."""
    if isinstance(value, str):
        return sanitize_secrets(value)
    if isinstance(value, dict):
        cleaned: dict[Any, Any] = {}
        for k, v in value.items():
            if isinstance(k, str) and k.lower() in _SENSITIVE_KEY_NAMES:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = _sanitize_value(v)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    return value


def _sanitize_event_dict(
    _logger: Any, _method_name: str, event_dict: dict[str, Any],
) -> dict[str, Any]:
    """Structlog processor that redacts credentials before rendering."""
    for key in list(event_dict.keys()):
        if isinstance(key, str) and key.lower() in _SENSITIVE_KEY_NAMES:
            event_dict[key] = "[REDACTED]"
        else:
            event_dict[key] = _sanitize_value(event_dict[key])
    return event_dict


def configure_logging(level: str = "INFO") -> None:
    """Configure stdlib + structlog at the given level.

    Args:
        level: Log level name (case-insensitive), e.g. ``"debug"``.
    """
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=numeric_level,
        force=True,
    )

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            _sanitize_event_dict,
            structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Return a structlog BoundLogger scoped to *name*.

    Args:
        name: Logical module name, e.g. ``"optimizer.engine"``.
    """
    return structlog.get_logger(name)
