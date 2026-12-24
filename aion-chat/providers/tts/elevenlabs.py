"""ElevenLabs speech adapter (``elevenlabs:`` prefix)."""

from __future__ import annotations

import asyncio
import re
from typing import Any, Callable, Mapping

from ..errors import CancelledError, ConfigError, ProviderError, UpstreamError
from ..http import HttpJsonClient
from ._config import nested
from .contracts import TtsAudio, TtsRequest

__all__ = ["ElevenLabsTtsProvider", "MODELS", "DEFAULT_MODEL", "API_BASE"]

API_BASE = "https://api.elevenlabs.io"
MODELS = frozenset({"eleven_v4", "eleven_v3"})
DEFAULT_MODEL = "eleven_v4"
DEFAULT_TIMEOUT = 90.0
_VOICE_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")


class ElevenLabsTtsProvider:
    provider_id = "elevenlabs"

    def __init__(
        self,
        get_secret: Callable[[str], str],
        *,
        http: HttpJsonClient | None = None,
        snapshot: Mapping[str, Any] | None = None,
        base_url: str = API_BASE,
    ) -> None:
        self._get_secret = get_secret
        self._http = http or HttpJsonClient()
        self._snapshot = snapshot or {}
        self._base_url = base_url.rstrip("/")
        configured = str(nested(snapshot, "integrations", "elevenlabs", "model", default="") or "").strip()
        self.default_model = configured if configured in MODELS else DEFAULT_MODEL

    def _configured(self, name: str, default: Any = None) -> Any:
        return nested(self._snapshot, "integrations", "elevenlabs", name, default=default)

    def _enabled(self) -> bool:
        # Normal reading uses ``enabled``; the dedicated expressive-voice
        # entry has its own switch.  Both share this adapter.
        return bool(
            self._configured("enabled", False)
            or self._configured("expressive_voice_enabled", False)
        )

    async def synthesize(self, request: TtsRequest) -> TtsAudio:
        model = request.model or self.default_model
        if not self._enabled():
            raise ConfigError(
                "ElevenLabs 语音集成未开启",
                provider=self.provider_id,
                capability="tts",
                model=model,
            )
        secret = self._get_secret("elevenlabs_tts_key") or ""
        voice_id = request.voice or ""
        if not secret or not _VOICE_ID.fullmatch(voice_id):
            raise ConfigError(
                "请先在设置中配置 ElevenLabs Key 和音色",
                provider=self.provider_id,
                capability="tts",
                model=model,
            )
        if model not in MODELS:
            raise ConfigError(
                "ElevenLabs 模型无效",
                provider=self.provider_id,
                capability="tts",
                model=model,
            )

        try:
            response = await self._http.request(
                "POST",
                f"{self._base_url}/v1/text-to-speech/{voice_id}",
                params={"output_format": "mp3_44100_128"},
                headers={"xi-api-key": secret},
                json={"text": request.text, "model_id": model},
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

        content = response.content or b""
        content_type = ""
        try:
            content_type = str(response.headers.get("content-type", "") or "")
        except Exception:
            # pragma: no cover - defensive for injected fakes
            content_type = ""
        if not content or (
            content_type
            and not content_type.startswith(("audio/", "application/octet-stream"))
        ):
            raise UpstreamError(
                "ElevenLabs 未返回有效音频",
                provider=self.provider_id,
                capability="tts",
                model=model,
                detail="invalid audio response",
                retryable=False,
            )
        return TtsAudio(data=content, format=request.format or "mp3", provider=self.provider_id)

    async def list_voices(self) -> list[dict[str, Any]]:
        """Return the provider catalog, preserving the legacy paginated shape.

        This is the only place the voice-list HTTP call happens.  Callers map
        the provider errors back to their legacy visible text.
        """
        secret = self._get_secret("elevenlabs_tts_key") or ""
        if not secret:
            raise ConfigError(
                "请先在设置中配置 ElevenLabs Key",
                provider=self.provider_id,
                capability="tts",
                model=self.default_model,
            )
        voices: dict[str, dict[str, Any]] = {}
        tokens: set[str] = set()
        params: dict[str, Any] = {"page_size": 100, "include_total_count": "false"}
        async with asyncio.timeout(35):
            while True:
                try:
                    response = await self._http.request(
                        "GET",
                        f"{self._base_url}/v2/voices",
                        headers={"xi-api-key": secret},
                        params=params,
                        timeout=35,
                        provider=self.provider_id,
                        capability="tts",
                        model=self.default_model,
                        secret=secret,
                        retryable=False,
                    )
                except ProviderError as exc:
                    if exc.status_code:
                        raise UpstreamError(
                            f"ElevenLabs 音色列表 HTTP {exc.status_code}",
                            provider=self.provider_id,
                            capability="tts",
                            model=self.default_model,
                            status_code=exc.status_code,
                            detail=exc.detail,
                        ) from None
                    raise
                try:
                    payload = response.json()
                except (ValueError, AttributeError):
                    raise UpstreamError(
                        "ElevenLabs 音色列表暂时不可用，请检查网络和 Key 权限",
                        provider=self.provider_id,
                        capability="tts",
                        model=self.default_model,
                        code="bad_response",
                    ) from None
                for voice in payload.get("voices", []) if isinstance(payload, dict) else []:
                    voice_id = voice.get("voice_id")
                    if voice_id:
                        voices[voice_id] = {
                            "uri": f"elevenlabs:{voice_id}",
                            "customName": voice.get("name") or voice_id,
                            "provider": "elevenlabs",
                        }
                if not isinstance(payload, dict) or not payload.get("has_more"):
                    return list(voices.values())
                token = payload.get("next_page_token")
                if not token or token in tokens:
                    raise UpstreamError(
                        "ElevenLabs 音色分页不完整，请重新加载",
                        provider=self.provider_id,
                        capability="tts",
                        model=self.default_model,
                        code="pagination_incomplete",
                    )
                tokens.add(token)
                params["next_page_token"] = token
