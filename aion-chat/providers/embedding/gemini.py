"""Gemini native embedding adapter.

Single texts use ``:embedContent`` (the legacy URL and payload).  Real batches
use ``:batchEmbedContents`` so one call still yields one equal-length result.
The API key travels only in the query string, never in a header.
"""

from __future__ import annotations

from typing import Any

from ..errors import ConfigError, UpstreamError
from ..http import HttpJsonClient
from .base import BaseEmbeddingProvider, coerce_vectors
from .types import EmbeddingRequest, EmbeddingResult

__all__ = ["GeminiEmbeddingProvider", "DEFAULT_GEMINI_EMBEDDING_URL"]

DEFAULT_GEMINI_EMBEDDING_URL = "https://generativelanguage.googleapis.com/v1beta"


class GeminiEmbeddingProvider(BaseEmbeddingProvider):
    provider_id = "gemini"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "",
        base_url: str = DEFAULT_GEMINI_EMBEDDING_URL,
        http: HttpJsonClient | None = None,
    ) -> None:
        super().__init__(http=http, model=model)
        self._api_key = (api_key or "").strip()
        self._base_url = (base_url or DEFAULT_GEMINI_EMBEDDING_URL).rstrip("/")

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResult:
        model = request.model or self._model
        if not self._api_key:
            raise ConfigError(
                "缺少 Gemini Embedding 密钥",
                provider=self.provider_id,
                capability="embedding",
                model=model,
            )

        texts = self._texts(request.texts)
        if not texts:
            return EmbeddingResult(vectors=[], model=model)

        if len(texts) == 1:
            url = f"{self._base_url}/models/{model}:embedContent?key={self._api_key}"
            payload: dict[str, Any] = {"content": {"parts": [{"text": texts[0]}]}}
            data = await self._http.post_json(
                url,
                json=payload,
                headers={},
                timeout=request.timeout,
                provider=self.provider_id,
                capability="embedding",
                model=model,
                secret=self._api_key,
                retryable=False,
            )
            embedding = data.get("embedding") if isinstance(data, dict) else None
            values = embedding.get("values") if isinstance(embedding, dict) else None
            vectors = coerce_vectors(
                [values], 1, provider=self.provider_id, model=model
            )
            return EmbeddingResult(
                vectors=vectors,
                model=model,
                raw=data if isinstance(data, dict) else {},
            )

        url = f"{self._base_url}/models/{model}:batchEmbedContents?key={self._api_key}"
        payload = {
            "requests": [
                {
                    "model": f"models/{model}",
                    "content": {"parts": [{"text": text}]},
                }
                for text in texts
            ]
        }
        data = await self._http.post_json(
            url,
            json=payload,
            headers={},
            timeout=request.timeout,
            provider=self.provider_id,
            capability="embedding",
            model=model,
            secret=self._api_key,
            retryable=False,
        )
        embeddings = data.get("embeddings") if isinstance(data, dict) else None
        if not isinstance(embeddings, list):
            raise UpstreamError(
                "Embedding 响应格式无效",
                provider=self.provider_id,
                capability="embedding",
                model=model,
                detail="missing embeddings list",
                code="invalid_embedding_response",
                retryable=False,
            )
        values = [
            entry.get("values") if isinstance(entry, dict) else None
            for entry in embeddings
        ]
        vectors = coerce_vectors(values, len(texts), provider=self.provider_id, model=model)
        return EmbeddingResult(
            vectors=vectors,
            model=model,
            raw=data if isinstance(data, dict) else {},
        )
