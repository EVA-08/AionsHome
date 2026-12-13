"""Image capability: contracts, HTTP and CLI provider adapters."""

from .codex import (
    CODEX_IMAGE_AGENT,
    CODEX_IMAGE_BACKUP_DELAY,
    CODEX_IMAGE_MODEL,
    CODEX_IMAGE_TIMEOUT,
    CodexImageProvider,
)
from .contracts import (
    ImageCapabilities,
    ImageProvider,
    ImageReference,
    ImageRequest,
    ImageResult,
    ProgressCallback,
)
from .flowai import (
    FLOWAI_DEFAULT_MODEL,
    FLOWAI_MODEL_LIMITS,
    FlowAIImageProvider,
    flowai_capabilities,
)
from .gemini import DEFAULT_IMAGE_MODEL, GeminiImageProvider
from .openai_api import (
    GIF_MODELS,
    IMAGE_MODEL_TOKENS,
    OpenAIImageProvider,
    STREAM_IDLE_TIMEOUT,
    STREAM_PARTIAL_IMAGES,
    openai_preset_capabilities,
    will_stream_official,
)

__all__ = [
    "ImageCapabilities",
    "ImageProvider",
    "ImageReference",
    "ImageRequest",
    "ImageResult",
    "ProgressCallback",
    "CODEX_IMAGE_AGENT",
    "CODEX_IMAGE_BACKUP_DELAY",
    "CODEX_IMAGE_MODEL",
    "CODEX_IMAGE_TIMEOUT",
    "CodexImageProvider",
    "FLOWAI_DEFAULT_MODEL",
    "FLOWAI_MODEL_LIMITS",
    "FlowAIImageProvider",
    "flowai_capabilities",
    "DEFAULT_IMAGE_MODEL",
    "GeminiImageProvider",
    "GIF_MODELS",
    "IMAGE_MODEL_TOKENS",
    "OpenAIImageProvider",
    "STREAM_IDLE_TIMEOUT",
    "STREAM_PARTIAL_IMAGES",
    "openai_preset_capabilities",
    "will_stream_official",
]
