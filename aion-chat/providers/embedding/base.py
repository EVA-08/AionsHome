"""Shared embedding-adapter helpers.

Adapters are protocol mappers only: they build the provider payload, call the
shared :class:`~providers.http.HttpJsonClient`, and validate that the response
has exactly one vector per input text.  Configuration, batching policy and
retry semantics live in the concrete adapters / composition layer.
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from ..errors import UpstreamError
from ..http import HttpJsonClient

__all__ = ["BaseEmbeddingProvider", "coerce_vectors", "coerce_vector"]


def coerce_vector(value: Any) -> list[float]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("embedding vector is not a list")
    return [float(item) for item in value]


def coerce_vectors(values: Any, expected: int, *, provider: str, model: str) -> list[list[float]]:
    """Validate ``expected`` vectors and return them in provider order."""
    if not isinstance(values, (list, tuple)):
        raise UpstreamError(
            "Embedding 响应格式无效",
            provider=provider,
            capability="embedding",
            model=model,
            detail="response vectors are not a list",
            code="invalid_embedding_response",
            retryable=False,
        )
    if len(values) != expected:
        raise UpstreamError(
            "Embedding 响应数量不匹配",
            provider=provider,
            capability="embedding",
            model=model,
            detail=f"expected {expected} vectors, got {len(values)}",
            code="embedding_count_mismatch",
            retryable=False,
        )
    try:
        return [coerce_vector(item) for item in values]
    except (TypeError, ValueError) as exc:
        raise UpstreamError(
            "Embedding 响应格式无效",
            provider=provider,
            capability="embedding",
            model=model,
            detail=str(exc)[:120],
            code="invalid_embedding_response",
            retryable=False,
        ) from None


class BaseEmbeddingProvider:
    capability = "embedding"
    provider_id = "embedding"

    def __init__(self, *, http: HttpJsonClient | None = None, model: str = "") -> None:
        self._http = http or HttpJsonClient()
        self._model = model

    @property
    def model(self) -> str:
        return self._model

    @staticmethod
    def _texts(texts: Iterable[str]) -> list[str]:
        return [str(text) for text in texts]

    @staticmethod
    def _ordered(entries: Sequence[Any], expected: int, *, provider: str, model: str) -> list[list[float]]:
        ordered: list[list[float] | None] = [None] * expected
        for position, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise UpstreamError(
                    "Embedding 响应格式无效",
                    provider=provider,
                    capability="embedding",
                    model=model,
                    detail="embedding entry is not an object",
                    code="invalid_embedding_response",
                    retryable=False,
                )
            index = entry.get("index", position)
            try:
                index = int(index)
            except (TypeError, ValueError):
                index = position
            if index < 0 or index >= expected:
                raise UpstreamError(
                    "Embedding 响应索引越界",
                    provider=provider,
                    capability="embedding",
                    model=model,
                    detail=f"index {index} outside 0..{expected - 1}",
                    code="invalid_embedding_response",
                    retryable=False,
                )
            try:
                ordered[index] = coerce_vector(entry.get("embedding"))
            except (TypeError, ValueError) as exc:
                raise UpstreamError(
                    "Embedding 响应格式无效",
                    provider=provider,
                    capability="embedding",
                    model=model,
                    detail=str(exc)[:120],
                    code="invalid_embedding_response",
                    retryable=False,
                ) from None
        if any(vector is None for vector in ordered):
            raise UpstreamError(
                "Embedding 响应数量不匹配",
                provider=provider,
                capability="embedding",
                model=model,
                detail="missing embedding entries",
                code="embedding_count_mismatch",
                retryable=False,
            )
        return [vector for vector in ordered if vector is not None]
