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
]
