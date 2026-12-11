"""Capability-first external provider layer.

Importing this package must not read the real config, open sockets, start
subprocesses or write files.  Runtime composition lives in the business
modules, which pass a read-only snapshot and a ``get_secret`` callable into
:func:`build_registry`.
"""

from .catalog import BUILTIN_GEMINI_MODELS, ModelCatalog, ModelInfo
from .asr.dashscope import DashScopeAsrProvider
from .asr.openai import OpenAIAsrProvider
from .asr.types import AsrProvider, AsrRequest, AsrResult
from .chat.contracts import (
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
from .chat.gemini import DEFAULT_GEMINI_SAFETY_SETTINGS, GeminiChatProvider
from .errors import (
    AuthError,
    BadRequestError,
    CancelledError,
    ConfigError,
    ProviderError,
    RateLimitError,
    TimeoutError,
    UpstreamError,
    error_for_status,
    redact,
)
from .http import HttpJsonClient, normalize_url, sse_data
from .registry import (
    BoundAsrProvider,
    BoundChatProvider,
    ProviderRegistry,
    RegistryStatus,
    build_registry,
)
from .usage import CollectingUsageSink, NullUsageSink, UsageRecord, UsageSink

__all__ = [
    "BUILTIN_GEMINI_MODELS",
    "ModelCatalog",
    "ModelInfo",
    "AsrProvider",
    "AsrRequest",
    "AsrResult",
    "DashScopeAsrProvider",
    "OpenAIAsrProvider",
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
    "DEFAULT_GEMINI_SAFETY_SETTINGS",
    "GeminiChatProvider",
    "AuthError",
    "BadRequestError",
    "CancelledError",
    "ConfigError",
    "ProviderError",
    "RateLimitError",
    "TimeoutError",
    "UpstreamError",
    "error_for_status",
    "redact",
    "HttpJsonClient",
    "normalize_url",
    "sse_data",
    "BoundChatProvider",
    "BoundAsrProvider",
    "ProviderRegistry",
    "RegistryStatus",
    "build_registry",
    "CollectingUsageSink",
    "NullUsageSink",
    "UsageRecord",
    "UsageSink",
]
