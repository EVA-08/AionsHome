"""Provider-neutral chat request and stream-event contracts.

Adapters map these normalized messages/events to their own protocol.  The
business layer owns prompts, attachment resolution, status strings and the
``meta`` compatibility dict; it only sees these structured events.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Mapping, Protocol, runtime_checkable

__all__ = [
    "ChatPart",
    "ChatMessage",
    "ChatRequest",
    "ChatChunk",
    "TextChunk",
    "ReasoningChunk",
    "UsageChunk",
    "StatusChunk",
    "ActivityChunk",
    "ToolCallChunk",
    "ChatResult",
    "ChatProvider",
    "aggregate_events",
    "complete",
]


@dataclass(frozen=True)
class ChatPart:
    """One normalized piece of a chat message.

    ``kind == "text"`` carries ``text``; any media kind carries raw ``data``
    and a ``mime_type`` so adapters stay independent of local file paths.
    """

    kind: str
    text: str = ""
    data: bytes | None = None
    mime_type: str = ""


@dataclass(frozen=True)
class ChatMessage:
    role: str  # "user" | "assistant" | "system" | "tool"
    content: str | None = ""
    parts: tuple[ChatPart, ...] = ()
    # Tool-loop fields used by non-streaming OpenAI-compatible completions.
    tool_call_id: str = ""
    name: str = ""
    tool_calls: tuple[Mapping[str, Any], ...] = ()


@dataclass
class ChatRequest:
    model: str
    messages: tuple[ChatMessage, ...]
    system_instruction: tuple[str, ...] = ()
    model_key: str = ""
    tools: tuple[Mapping[str, Any], ...] = ()
    max_tokens: int | None = None
    temperature: float | None = None  # accepted for compatibility; adapters ignore it
    include_thoughts: bool = False
    thinking_level: str | None = None
    timeout: float | None = None
    cancel_event: Any = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChatChunk:
    """Base stream event."""


@dataclass(frozen=True)
class TextChunk(ChatChunk):
    text: str


@dataclass(frozen=True)
class ReasoningChunk(ChatChunk):
    text: str


@dataclass(frozen=True)
class UsageChunk(ChatChunk):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StatusChunk(ChatChunk):
    text: str


@dataclass(frozen=True)
class ActivityChunk(ChatChunk):
    """Upstream progress with no visible text (refreshes idle time)."""


@dataclass(frozen=True)
class ToolCallChunk(ChatChunk):
    id: str = ""
    name: str = ""
    arguments: Mapping[str, Any] = field(default_factory=dict)
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChatResult:
    text: str = ""
    reasoning: str = ""
    tool_calls: tuple[ToolCallChunk, ...] = ()
    usage: UsageChunk | None = None
    statuses: tuple[str, ...] = ()
    events: tuple[ChatChunk, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class ChatProvider(Protocol):
    provider_id: str

    def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]: ...


def aggregate_events(events: list[ChatChunk] | tuple[ChatChunk, ...]) -> ChatResult:
    """Collapse a stream into the non-streaming result."""
    text: list[str] = []
    reasoning: list[str] = []
    tools: list[ToolCallChunk] = []
    statuses: list[str] = []
    usage: UsageChunk | None = None
    for event in events:
        if isinstance(event, TextChunk):
            text.append(event.text)
        elif isinstance(event, ReasoningChunk):
            reasoning.append(event.text)
        elif isinstance(event, UsageChunk):
            usage = event
        elif isinstance(event, StatusChunk):
            statuses.append(event.text)
        elif isinstance(event, ToolCallChunk):
            tools.append(event)
    return ChatResult(
        text="".join(text),
        reasoning="".join(reasoning),
        tool_calls=tuple(tools),
        usage=usage,
        statuses=tuple(statuses),
        events=tuple(events),
    )


async def complete(provider: ChatProvider, request: ChatRequest) -> ChatResult:
    """Default non-streaming completion: aggregate the streamed events."""
    events = [event async for event in provider.stream(request)]
    return aggregate_events(events)
