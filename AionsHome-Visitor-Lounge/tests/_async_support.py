"""Shared helpers for async tests."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import TypeVar


T = TypeVar("T")

DEFAULT_TIMEOUT_SECONDS = 10.0


async def bounded(awaitable: Awaitable[T], timeout: float = DEFAULT_TIMEOUT_SECONDS) -> T:
    """Await a coordination event, failing fast if it never arrives.

    Normal test runs finish well under this bound; a regression that leaves an
    event unset becomes a reported failure instead of hanging the suite.
    """
    return await asyncio.wait_for(awaitable, timeout=timeout)
