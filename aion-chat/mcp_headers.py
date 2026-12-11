"""Shared MCP server identity rules (#44).

Both the runtime manager (``mcp_client``) and the one-time legacy import must
agree on which headers are secrets and how a stable server id is derived from
a display name, otherwise a migrated server cannot find its stored secrets.
"""

from __future__ import annotations

import re
from typing import Any

AUTH_HEADER_NAMES = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "auth",
        "token",
        "cookie",
        "set-cookie",
        "x-api-key",
        "api-key",
        "apikey",
        "x-auth-token",
        "x-access-token",
    }
)
AUTH_HEADER_MARKERS = (
    "auth",
    "token",
    "cookie",
    "secret",
    "api-key",
    "apikey",
    "api_key",
)


def is_secret_header(name: str) -> bool:
    """True for Authorization/Token/Cookie-like headers that belong in secrets."""
    lowered = name.strip().lower()
    if lowered in AUTH_HEADER_NAMES:
        return True
    return any(marker in lowered for marker in AUTH_HEADER_MARKERS)


def sanitize_server_id(raw: Any, index: int, used: set[str]) -> str:
    """Return a stable, secret-name-safe id that is unique within ``used``."""
    candidate = re.sub(r"[^A-Za-z0-9_-]", "_", str(raw or "").strip()).strip("_")
    if not candidate:
        candidate = f"server_{index}"
    base = candidate
    suffix = 2
    while candidate in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate
