"""Chat capability: contracts and provider adapters."""

from .contracts import (
    ActivityChunk,
    ChatChunk,
    ChatMessage,
    ChatPart,
    ChatProvider,
    ChatRequest,
    ChatResult,
    ReasoningChunk,
    StatusChunk,
    TextChunk,
    ToolCallChunk,
    UsageChunk,
    aggregate_events,
    complete,
)
from .gemini import GeminiChatProvider
from .openai import OpenAICompatibleChatProvider
from .vertex import VertexChatProvider

__all__ = [
    "ActivityChunk",
    "ChatChunk",
    "ChatMessage",
    "ChatPart",
    "ChatProvider",
    "ChatRequest",
    "ChatResult",
    "ReasoningChunk",
    "StatusChunk",
    "TextChunk",
    "ToolCallChunk",
    "UsageChunk",
    "aggregate_events",
    "complete",
    "GeminiChatProvider",
    "OpenAICompatibleChatProvider",
    "VertexChatProvider",
]
