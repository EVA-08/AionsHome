"""Capability-first external provider layer.

Importing this package must not read the real config, open sockets, start
subprocesses or write files.  Runtime composition lives in the business
modules, which pass a read-only snapshot and a ``get_secret`` callable into
:func:`build_registry`.
"""

from .catalog import BUILTIN_GEMINI_MODELS, ModelCatalog, ModelInfo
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
    BoundChatProvider,
    BoundTtsProvider,
    ProviderRegistry,
    RegistryStatus,
    build_registry,
)
from .tts.contracts import (
    SILICONFLOW_PROVIDER,
    TTS_PREFIXES,
    TtsAudio,
    TtsProvider,
    TtsRequest,
    is_valid_edge_voice,
    split_voice,
)
from .tts.edge import EdgeTtsProvider
from .tts.elevenlabs import ElevenLabsTtsProvider
from .tts.minimax import MinimaxTtsProvider
from .tts.siliconflow import SiliconFlowTtsProvider
from .usage import CollectingUsageSink, NullUsageSink, UsageRecord, UsageSink

__all__ = [
    "BUILTIN_GEMINI_MODELS",
    "ModelCatalog",
    "ModelInfo",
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
    "BoundTtsProvider",
    "ProviderRegistry",
    "RegistryStatus",
    "build_registry",
    "SILICONFLOW_PROVIDER",
    "TTS_PREFIXES",
    "TtsAudio",
    "TtsProvider",
    "TtsRequest",
    "is_valid_edge_voice",
    "split_voice",
    "EdgeTtsProvider",
    "ElevenLabsTtsProvider",
    "MinimaxTtsProvider",
    "SiliconFlowTtsProvider",
    "CollectingUsageSink",
    "NullUsageSink",
    "UsageRecord",
    "UsageSink",
]
