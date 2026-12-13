"""Shared helpers for ASR adapters.

Only pure, offline utilities live here: cancellation checks and the legacy
PCM/FFmpeg normalization.  Normalization keeps the exact user-visible errors
from the pre-migration module so the delegating entry point can re-raise them
unchanged.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import wave
from typing import Any

from ..errors import CancelledError

__all__ = ["AsrAdapterBase", "is_cancelled", "to_pcm"]

_FFMPEG_MISSING = "此录音格式需要 FFmpeg 转换，请安装 FFmpeg 并加入 PATH 后重启服务"
_DECODE_FAILED = "录音解码失败，请重新录音或使用 WAV 音频"


def is_cancelled(cancel_event: Any) -> bool:
    return bool(cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)())


class AsrAdapterBase:
    provider_id = ""
    capability = "asr"

    def _check_cancel(self, request) -> None:
        if is_cancelled(request.cancel_event):
            raise CancelledError(
                "调用已取消",
                provider=self.provider_id,
                capability=self.capability,
                model=request.model,
            )


def to_pcm(content: bytes) -> tuple[bytes, int]:
    """Use mono PCM WAV directly; decode browser WebM/MP4 with FFmpeg."""
    try:
        with wave.open(io.BytesIO(content), "rb") as audio:
            if audio.getnchannels() == 1 and audio.getsampwidth() == 2:
                return audio.readframes(audio.getnframes()), audio.getframerate()
    except (wave.Error, EOFError):
        pass
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(_FFMPEG_MISSING)
    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "s16le",
            "pipe:1",
        ],
        input=content,
        capture_output=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode or not result.stdout:
        raise ValueError(_DECODE_FAILED)
    return result.stdout, 16000
