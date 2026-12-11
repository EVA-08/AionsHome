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
from .image.contracts import (
    ImageCapabilities,
    ImageProvider,
    ImageReference,
    ImageRequest,
    ImageResult,
    ProgressCallback,
)
from .image.gemini import DEFAULT_IMAGE_MODEL, GeminiImageProvider
from .image.openai_api import (
    GIF_MODELS,
    OpenAIImageProvider,
    openai_preset_capabilities,
    will_stream_official,
)
from .registry import (
    BoundChatProvider,
    BoundImageProvider,
    BoundSearchProvider,
    ProviderRegistry,
    RegistryStatus,
    build_registry,
)
from .search import (
    ExtractResult,
    SearchItem,
    SearchProvider,
    SearchResult,
    TAVILY_EXTRACT_URL,
    TAVILY_SEARCH_URL,
    TavilySearchProvider,
)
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
    "ImageCapabilities",
    "ImageProvider",
    "ImageReference",
    "ImageRequest",
    "ImageResult",
    "ProgressCallback",
    "DEFAULT_IMAGE_MODEL",
    "GeminiImageProvider",
    "GIF_MODELS",
    "OpenAIImageProvider",
    "openai_preset_capabilities",
    "will_stream_official",
    "BoundChatProvider",
    "BoundImageProvider",
    "BoundSearchProvider",
    "ProviderRegistry",
    "RegistryStatus",
    "build_registry",
    "SearchProvider",
    "SearchItem",
    "SearchResult",
    "ExtractResult",
    "TavilySearchProvider",
    "TAVILY_SEARCH_URL",
    "TAVILY_EXTRACT_URL",
    "CollectingUsageSink",
    "NullUsageSink",
    "UsageRecord",
    "UsageSink",
]
