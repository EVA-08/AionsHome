"""OpenAI-compatible embedding adapter (``POST /embeddings``)."""

from __future__ import annotations

from typing import Any

from ..errors import ConfigError, UpstreamError
from ..http import HttpJsonClient, normalize_url
from .base import BaseEmbeddingProvider
from .types import EmbeddingRequest, EmbeddingResult

__all__ = ["OpenAIEmbeddingProvider"]


class OpenAIEmbeddingProvider(BaseEmbeddingProvider):
    # Matches the id used by custom OpenAI-compatible chat routes and by
    # ``homecoming.crypto`` for the embedding service.
    provider_id = "custom_openai"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "",
        model: str = "",
        http: HttpJsonClient | None = None,
    ) -> None:
        super().__init__(http=http, model=model)
        self._api_key = (api_key or "").strip()
        self._base_url = (base_url or "").strip()

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResult:
        model = request.model or self._model
        if not self._api_key:
            raise ConfigError(
                "缺少 Embedding 密钥",
                provider=self.provider_id,
                capability="embedding",
                model=model,
            )
        if not self._base_url:
            raise ConfigError(
                "缺少 Embedding Base URL",
                provider=self.provider_id,
                capability="embedding",
                model=model,
            )

        texts = self._texts(request.texts)
        if not texts:
            return EmbeddingResult(vectors=[], model=model)

        payload: dict[str, Any] = {
            "model": model,
            # Legacy single-text requests sent a bare string; keep that exact
            # shape and only use a list for real batches.
            "input": texts[0] if len(texts) == 1 else texts,
        }
        data = await self._http.post_json(
            normalize_url(self._base_url, "/embeddings"),
            json=payload,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            timeout=request.timeout,
            provider=self.provider_id,
            capability="embedding",
            model=model,
            secret=self._api_key,
            retryable=False,
        )
        entries = data.get("data") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise UpstreamError(
                "Embedding 响应格式无效",
                provider=self.provider_id,
                capability="embedding",
                model=model,
                detail="missing data list",
                code="invalid_embedding_response",
                retryable=False,
            )
        vectors = self._ordered(entries, len(texts), provider=self.provider_id, model=model)
        return EmbeddingResult(
            vectors=vectors,
            model=model,
            raw=data if isinstance(data, dict) else {},
        )
