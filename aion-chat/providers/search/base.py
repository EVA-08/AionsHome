"""Search capability contract shared by every search adapter."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .types import ExtractResult, SearchResult

__all__ = ["SearchProvider"]


@runtime_checkable
class SearchProvider(Protocol):
    provider_id: str
    capability: str
    enabled: bool

    def readiness(self) -> tuple[bool, str]:
        """Return ``(ready, reason)``; the reason never contains a secret."""

    async def search(
        self,
        query: str,
        *,
        max_results: int = 5,
        timeout: float = 30.0,
        cancel_event: Any = None,
    ) -> SearchResult:
        ...

    async def extract(
        self,
        url: str,
        *,
        query: str = "",
        timeout: float = 30.0,
        cancel_event: Any = None,
    ) -> ExtractResult:
        ...
