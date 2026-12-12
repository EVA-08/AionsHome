"""Provider-neutral image generation contracts.

An image provider only maps ``prompt + references + format`` to image bytes and
a MIME type.  Album storage, file naming, message attachments, preset
resolution and the ``existing`` default-route mode stay in the business layer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

__all__ = [
    "ImageReference",
    "ImageCapabilities",
    "ImageRequest",
    "ImageResult",
    "ImageProvider",
    "ProgressCallback",
]

# A progress callback receives an adapter-defined, already-safe mapping (for
# example a partial-image event).  It must never receive secrets or raw bodies.
ProgressCallback = Callable[[Mapping[str, Any]], Any]


@dataclass(frozen=True)
class ImageReference:
    """One reference image, already resolved and labelled by the business layer.

    ``label_inline`` / ``label_indexed`` carry the two legacy label shapes: an
    inline label for chat-completions parts and a numbered label for the
    images/edits multipart form.  ``legacy_selfie`` marks the automatic
    selfie-anchor insertion so adapters can preserve its historical MIME.
    """

    path: str
    name: str = ""
    kind: str = ""
    purpose: str = ""
    mime_type: str = ""
    label_inline: str = ""
    label_indexed: str = ""
    legacy_selfie: bool = False


@dataclass(frozen=True)
class ImageCapabilities:
    """Declared GIF support and reference limits for one image provider."""

    provider_id: str
    output_formats: tuple[str, ...] = ("png",)
    supports_gif: bool = False
    max_references: int | None = None
    gif_models: tuple[str, ...] = ()

    def supports_output(self, output_format: str | None) -> bool:
        return (output_format or "png").strip().lower() in self.output_formats


@dataclass(frozen=True)
class ImageRequest:
    prompt: str
    model: str = ""
    is_selfie: bool = False
    references: tuple[ImageReference, ...] = ()
    output_format: str = "png"
    base_url: str = ""
    # Connection data for a user-configured OpenAI-compatible preset.  Never
    # render this field: it is excluded from repr and equality.
    api_key: str = field(default="", repr=False, compare=False)
    timeout: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def effective_format(self) -> str:
        return (self.output_format or "png").strip().lower()


@dataclass(frozen=True)
class ImageResult:
    data: bytes
    mime_type: str = "image/png"
    output_format: str = "png"
    model: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class ImageProvider(Protocol):
    provider_id: str
    capabilities: ImageCapabilities

    async def generate(
        self,
        request: ImageRequest,
        progress: ProgressCallback | None = None,
    ) -> ImageResult: ...
