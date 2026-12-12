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
from .chat.acp import AcpChatProvider, normalize_acp_usage
from .chat.codex import CodexChatProvider, normalize_codex_usage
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
from .chat.openai import OpenAICompatibleChatProvider
from .chat.vertex import VertexChatProvider
from .cli import (
    CliEvent,
    CliRequest,
    CliStreamFactory,
    CliTransport,
    CliTransportError,
    default_cli_stream_factory,
)
from .embedding.gemini import GeminiEmbeddingProvider
from .embedding.openai import OpenAIEmbeddingProvider
from .embedding.types import EmbeddingProvider, EmbeddingRequest, EmbeddingResult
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
from .image.codex import CodexImageProvider
from .image.contracts import (
    ImageCapabilities,
    ImageProvider,
    ImageReference,
    ImageRequest,
    ImageResult,
    ProgressCallback,
)
from .image.flowai import FlowAIImageProvider, flowai_capabilities
from .image.gemini import DEFAULT_IMAGE_MODEL, GeminiImageProvider
from .image.openai_api import (
    GIF_MODELS,
    OpenAIImageProvider,
    openai_preset_capabilities,
    will_stream_official,
)
from .registry import (
    BoundAsrProvider,
    BoundChatProvider,
    BoundEmbeddingProvider,
    BoundImageProvider,
    BoundSearchProvider,
    BoundTtsProvider,
    ProviderRegistry,
    RegistryStatus,
    SentinelRoute,
    build_registry,
    stream_fallback,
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
    "OpenAICompatibleChatProvider",
    "VertexChatProvider",
    "AcpChatProvider",
    "normalize_acp_usage",
    "CodexChatProvider",
    "normalize_codex_usage",
    "CliEvent",
    "CliRequest",
    "CliStreamFactory",
    "CliTransport",
    "CliTransportError",
    "default_cli_stream_factory",
    "EmbeddingProvider",
    "EmbeddingRequest",
    "EmbeddingResult",
    "GeminiEmbeddingProvider",
    "OpenAIEmbeddingProvider",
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
    "CodexImageProvider",
    "FlowAIImageProvider",
    "flowai_capabilities",
    "DEFAULT_IMAGE_MODEL",
    "GeminiImageProvider",
    "GIF_MODELS",
    "OpenAIImageProvider",
    "openai_preset_capabilities",
    "will_stream_official",
    "BoundChatProvider",
    "BoundAsrProvider",
    "BoundEmbeddingProvider",
    "BoundImageProvider",
    "BoundSearchProvider",
    "BoundTtsProvider",
    "ProviderRegistry",
    "RegistryStatus",
    "SentinelRoute",
    "build_registry",
    "stream_fallback",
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
