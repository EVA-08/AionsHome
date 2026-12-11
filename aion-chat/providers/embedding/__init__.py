"""Embedding capability: contracts and provider adapters."""

from .base import BaseEmbeddingProvider
from .gemini import DEFAULT_GEMINI_EMBEDDING_URL, GeminiEmbeddingProvider
from .openai import OpenAIEmbeddingProvider
from .types import EmbeddingProvider, EmbeddingRequest, EmbeddingResult

__all__ = [
    "BaseEmbeddingProvider",
    "DEFAULT_GEMINI_EMBEDDING_URL",
    "GeminiEmbeddingProvider",
    "OpenAIEmbeddingProvider",
    "EmbeddingProvider",
    "EmbeddingRequest",
    "EmbeddingResult",
]
