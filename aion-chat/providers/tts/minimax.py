"""MiniMax cloned-voice speech adapter (``minimax:`` prefix)."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Mapping

from ..errors import (
    CancelledError,
    ConfigError,
    ProviderError,
    UpstreamError,
    redact,
)
from ..http import HttpJsonClient
from ._config import nested
from .contracts import TtsAudio, TtsRequest

__all__ = ["MinimaxTtsProvider", "MINIMAX_TTS_MODELS", "DEFAULT_MODEL", "DEFAULT_BASE_URL"]

DEFAULT_MODEL = "speech-2.8-hd"
DEFAULT_BASE_URL = "https://api.minimax.cn/v1/t2a_v2"
DEFAULT_TIMEOUT = 60.0
MINIMAX_TTS_MODELS = frozenset(
    {
        "speech-2.8-hd",
        "speech-2.8-turbo",
        "speech-2.6-hd",
        "speech-2.6-turbo",
    }
)
_MAX_ATTEMPTS = 3


def _is_retryable(error: ProviderError) -> bool:
    if isinstance(error, CancelledError):
        return False
    status = error.status_code
    if status is None:
        return True
    return status == 429 or status >= 500


class MinimaxTtsProvider:
    provider_id = "minimax"
    default_model = DEFAULT_MODEL

    def __init__(
        self,
        get_secret: Callable[[str], str],
        *,
        http: HttpJsonClient | None = None,
        snapshot: Mapping[str, Any] | None = None,
        base_url: str = DEFAULT_BASE_URL,
        sleep: Callable[[float], Any] | None = None,
    ) -> None:
        self._get_secret = get_secret
        self._http = http or HttpJsonClient()
        self._snapshot = snapshot or {}
        self._base_url = base_url
        self._sleep = sleep or asyncio.sleep
        configured = str(nested(snapshot, "integrations", "minimax_tts", "model", default="") or "").strip()
        self.model = configured if configured in MINIMAX_TTS_MODELS else DEFAULT_MODEL
        self.default_model = self.model

    def _configured(self, name: str, default: Any = None) -> Any:
        return nested(self._snapshot, "integrations", "minimax_tts", name, default=default)

    async def synthesize(self, request: TtsRequest) -> TtsAudio:
        if not bool(self._configured("enabled", False)):
            raise ConfigError(
                "MiniMax 语音集成未开启",
                provider=self.provider_id,
                capability="tts",
                model=request.model or self.model,
            )
        secret = self._get_secret("minimax_tts_key") or ""
        if not secret:
            raise ConfigError(
                "无 MiniMax 订阅 Key",
                provider=self.provider_id,
                capability="tts",
                model=request.model or self.model,
            )
        voice_id = request.voice or ""
        if not voice_id:
            raise ConfigError(
                "MiniMax 音色 ID 为空",
                provider=self.provider_id,
                capability="tts",
                model=request.model or self.model,
            )
        model = (request.model or self.model).strip()
        if model not in MINIMAX_TTS_MODELS:
            model = self.model

        audio_format = request.format or "mp3"
        payload = {
            "model": model,
            "text": request.text,
            "stream": False,
            "voice_setting": {
                "voice_id": voice_id,
                "speed": request.speed,
                "vol": 1,
                "pitch": 0,
            },
            "audio_setting": {
                "sample_rate": request.sample_rate or 32000,
                "bitrate": request.bitrate or 128000,
                "format": audio_format,
                "channel": request.channel or 1,
            },
            "language_boost": request.language or "Chinese",
            "subtitle_enable": False,
            "output_format": "hex",
            "aigc_watermark": False,
        }

        last_error: ProviderError | None = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                response = await self._http.request(
                    "POST",
                    self._base_url,
                    headers={
                        "Authorization": f"Bearer {secret}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                    timeout=request.timeout or DEFAULT_TIMEOUT,
                    cancel_event=request.cancel_event,
                    provider=self.provider_id,
                    capability="tts",
                    model=model,
                    secret=secret,
                    retryable=False,
                )
            except CancelledError:
                raise
            except ProviderError as exc:
                last_error = exc
                if not _is_retryable(exc) or attempt + 1 >= _MAX_ATTEMPTS:
                    raise
                await self._sleep(0.5 * (attempt + 1))
                continue

            try:
                result = response.json()
                base_resp = result.get("base_resp") or {}
                audio_hex = (result.get("data") or {}).get("audio")
                if base_resp.get("status_code") in (None, 0) and audio_hex:
                    audio = bytes.fromhex(audio_hex)
                    if audio:
                        return TtsAudio(
                            data=audio,
                            format=audio_format,
                            provider=self.provider_id,
                        )
                detail = redact(
                    f"status={base_resp.get('status_code')} "
                    f"msg={base_resp.get('status_msg') or 'empty audio'}",
                    secret,
                )
            except (ValueError, TypeError, AttributeError) as exc:
                detail = redact(f"parse failed: {type(exc).__name__}", secret)
            raise UpstreamError(
                "MiniMax TTS 返回无效音频",
                provider=self.provider_id,
                capability="tts",
                model=model,
                detail=detail,
            )

        assert last_error is not None
        raise last_error
