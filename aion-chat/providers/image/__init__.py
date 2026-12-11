"""Image capability: contracts and HTTP provider adapters."""

from .contracts import (
    ImageCapabilities,
    ImageProvider,
    ImageReference,
    ImageRequest,
    ImageResult,
    ProgressCallback,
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
