"""Provider-neutral text-to-speech request and response contracts.

The business layer keeps segmentation, caching, merging and SSE queueing.
Adapters only map one normalized request to one provider protocol and return
the raw audio bytes plus its format.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

__all__ = [
    "TtsRequest",
    "TtsAudio",
    "TtsProvider",
    "TTS_PREFIXES",
    "split_voice",
    "is_valid_edge_voice",
]


@dataclass(frozen=True)
class TtsRequest:
    """One synthesis request.

    ``voice`` is the provider-specific voice id with any routing prefix
    removed (for example ``zh-CN-XiaoxiaoNeural`` rather than
    ``edge:zh-CN-XiaoxiaoNeural``).  ``format`` and the sampling fields map
    straight onto the provider payload.
    """

    text: str
    voice: str = ""
    model: str = ""
    format: str = "mp3"
    speed: float = 1.0
    gain: float = 0.0
    sample_rate: int | None = None
    bitrate: int | None = None
    channel: int | None = None
    language: str = ""
    timeout: float | None = None
    cancel_event: Any = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TtsAudio:
    """One provider response: the encoded audio and its container format."""

    data: bytes
    format: str = "mp3"
    sample_rate: int | None = None
    provider: str = ""


@runtime_checkable
class TtsProvider(Protocol):
    provider_id: str
    default_model: str

    async def synthesize(self, request: TtsRequest) -> TtsAudio: ...


# Voice-string prefixes remain the public routing contract.  The first match
# wins; an unprefixed voice belongs to SiliconFlow, exactly as before P3.
TTS_PREFIXES: tuple[tuple[str, str], ...] = (
    ("elevenlabs:", "elevenlabs"),
    ("edge:", "edge"),
    ("minimax:", "minimax"),
)
SILICONFLOW_PROVIDER = "siliconflow"

_EDGE_VOICE = re.compile(r"[a-z]{2}-[A-Za-z0-9-]+Neural")


def split_voice(voice: str) -> tuple[str, str]:
    """Return ``(provider_id, provider_voice)`` for a voice string."""
    value = str(voice or "")
    for prefix, provider_id in TTS_PREFIXES:
        if value.startswith(prefix):
            return provider_id, value[len(prefix):]
    return SILICONFLOW_PROVIDER, value


def is_valid_edge_voice(voice: str) -> bool:
    return bool(_EDGE_VOICE.fullmatch(str(voice or "")))
