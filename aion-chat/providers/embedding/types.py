"""Provider-neutral embedding contracts.

An embedding provider maps a list of texts to an equal-length list of
vectors.  Batch sizing, provider limits and protocol quirks stay inside the
adapter; callers only see this contract.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

__all__ = ["EmbeddingRequest", "EmbeddingResult", "EmbeddingProvider"]


@dataclass(frozen=True)
class EmbeddingRequest:
    """One embedding call for one or more texts.

    ``timeout`` is an optional overall deadline (the legacy chat recall path
    passes four seconds); ``None`` means the transport's default timeout.
    """

    texts: tuple[str, ...]
    model: str = ""
    timeout: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EmbeddingResult:
    vectors: list[list[float]]
    model: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class EmbeddingProvider(Protocol):
    provider_id: str

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResult: ...
