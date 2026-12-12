"""SiliconFlow speech adapter (unprefixed voices)."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from ..errors import CancelledError, ProviderError
from ..http import HttpJsonClient
from .contracts import TtsAudio, TtsRequest

__all__ = ["SiliconFlowTtsProvider", "DEFAULT_MODEL", "DEFAULT_BASE_URL"]

DEFAULT_MODEL = "FunAudioLLM/CosyVoice2-0.5B"
DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1/audio/speech"
VOICE_LIST_URL = "https://api.siliconflow.cn/v1/audio/voice/list"
DEFAULT_TIMEOUT = 30.0
_MAX_ATTEMPTS = 3


class SiliconFlowTtsProvider:
    provider_id = "siliconflow"
    default_model = DEFAULT_MODEL

    def __init__(
        self,
        get_secret: Callable[[str], str],
        *,
        http: HttpJsonClient | None = None,
        base_url: str = DEFAULT_BASE_URL,
        sleep: Callable[[float], Any] | None = None,
    ) -> None:
        self._get_secret = get_secret
        self._http = http or HttpJsonClient()
        self._base_url = base_url
        self._sleep = sleep or asyncio.sleep

    async def synthesize(self, request: TtsRequest) -> TtsAudio:
        secret = self._get_secret("siliconflow_key") or ""
        if not secret:
            from ..errors import ConfigError

            raise ConfigError(
                "无硅基流动 API Key",
                provider=self.provider_id,
                capability="tts",
                model=request.model or self.default_model,
            )
        payload = {
            "model": request.model or self.default_model,
            "input": request.text,
            "voice": request.voice,
            "response_format": request.format or "mp3",
            "speed": request.speed,
            "gain": request.gain,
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
                    model=payload["model"],
                    secret=secret,
                    retryable=False,
                )
                return TtsAudio(
                    data=response.content,
                    format=request.format or "mp3",
                    provider=self.provider_id,
                )
            except CancelledError:
                raise
            except ProviderError as exc:
                last_error = exc
                if attempt + 1 >= _MAX_ATTEMPTS:
                    break
                await self._sleep(0.5 * (attempt + 1))
        assert last_error is not None
        raise last_error

    async def list_voices(self) -> list[dict]:
        """Return the provider catalog (the only place this HTTP call happens)."""
        secret = self._get_secret("siliconflow_key") or ""
        if not secret:
            from ..errors import ConfigError

            raise ConfigError(
                "无硅基流动 API Key",
                provider=self.provider_id,
                capability="tts",
                model=self.default_model,
            )
        data = await self._http.post_json(
            VOICE_LIST_URL,
            method="GET",
            headers={"Authorization": f"Bearer {secret}"},
            timeout=15,
            provider=self.provider_id,
            capability="tts",
            model=self.default_model,
            secret=secret,
            retryable=False,
        )
        if not isinstance(data, dict):
            return []
        voices = data.get("result") or data.get("voices") or data.get("data") or []
        return list(voices) if isinstance(voices, list) else []
