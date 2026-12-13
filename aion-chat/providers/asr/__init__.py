"""ASR capability: one contract, OpenAI-compatible and DashScope adapters."""

from .base import AsrAdapterBase, to_pcm
from .dashscope import DashScopeAsrProvider
from .openai import OpenAIAsrProvider
from .types import AsrProvider, AsrRequest, AsrResult

__all__ = [
    "AsrAdapterBase",
    "AsrProvider",
    "AsrRequest",
    "AsrResult",
    "DashScopeAsrProvider",
    "OpenAIAsrProvider",
    "to_pcm",
]
