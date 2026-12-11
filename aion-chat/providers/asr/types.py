"""Provider-neutral ASR request/result contracts.

The business layer resolves provider selection, model, base URL and key from
its own config, then hands one :class:`AsrRequest` to the registry.  Adapters
only know the audio bytes, the endpoint and the credentials.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

__all__ = ["AsrRequest", "AsrResult", "AsrProvider"]


@dataclass(frozen=True)
class AsrRequest:
    content: bytes
    model: str
    provider: str = ""
    base_url: str = ""
    api_key: str = ""
    filename: str = "audio.wav"
    mime: str = "audio/wav"
    timeout: float | None = 30.0
    cancel_event: Any = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AsrResult:
    text: str
    provider: str = ""
    model: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class AsrProvider(Protocol):
    provider_id: str

    async def transcribe(self, request: AsrRequest) -> AsrResult: ...
