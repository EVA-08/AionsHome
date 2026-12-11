"""TTS capability: contracts and provider adapters."""

from .contracts import (
    SILICONFLOW_PROVIDER,
    TTS_PREFIXES,
    TtsAudio,
    TtsProvider,
    TtsRequest,
    is_valid_edge_voice,
    split_voice,
)
from .edge import EdgeTtsProvider
from .elevenlabs import ElevenLabsTtsProvider
from .minimax import MINIMAX_TTS_MODELS, MinimaxTtsProvider
from .siliconflow import SiliconFlowTtsProvider

__all__ = [
    "SILICONFLOW_PROVIDER",
    "TTS_PREFIXES",
    "TtsAudio",
    "TtsProvider",
    "TtsRequest",
    "is_valid_edge_voice",
    "split_voice",
    "EdgeTtsProvider",
    "ElevenLabsTtsProvider",
    "MINIMAX_TTS_MODELS",
    "MinimaxTtsProvider",
    "SiliconFlowTtsProvider",
]
