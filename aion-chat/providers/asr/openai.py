"""OpenAI-compatible multipart transcription adapter (SiliconFlow defaults)."""

from __future__ import annotations

import asyncio

from ..errors import (
    BadRequestError,
    ConfigError,
    ProviderError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    redact,
)
from ..http import HttpJsonClient, normalize_url
from .base import AsrAdapterBase
from .types import AsrRequest, AsrResult

__all__ = ["OpenAIAsrProvider"]

_ENDPOINT = "/audio/transcriptions"


class OpenAIAsrProvider(AsrAdapterBase):
    provider_id = "openai"

    def __init__(self, http: HttpJsonClient | None = None) -> None:
        self._http = http or HttpJsonClient()

    async def transcribe(self, request: AsrRequest) -> AsrResult:
        self._check_cancel(request)
        if not request.content:
            raise BadRequestError(
                "录音为空，请重新录音",
                provider=self.provider_id,
                capability=self.capability,
                model=request.model,
            )
        if not request.base_url:
            raise ConfigError(
                "语音转文字地址未配置",
                provider=self.provider_id,
                capability=self.capability,
                model=request.model,
            )

        url = normalize_url(request.base_url, _ENDPOINT)
        try:
            async with asyncio.timeout(request.timeout):
                response = await self._http.post(
                    "POST",
                    url,
                    headers={"Authorization": f"Bearer {request.api_key}"},
                    files={"file": (request.filename, request.content, request.mime)},
                    data={"model": request.model, "language": "zh"},
                    timeout=request.timeout,
                    cancel_event=request.cancel_event,
                    provider=self.provider_id,
                    capability=self.capability,
                    model=request.model,
                    secret=request.api_key,
                )
        except ProviderError:
            raise
        except TimeoutError as exc:
            raise ProviderTimeoutError(
                "Provider 请求超时",
                provider=self.provider_id,
                capability=self.capability,
                model=request.model,
                detail=redact(type(exc).__name__, request.api_key),
            ) from None
        try:
            payload = response.json()
        except (TypeError, ValueError):
            raise UpstreamError(
                "语音转文字返回了无效数据",
                provider=self.provider_id,
                capability=self.capability,
                model=request.model,
                detail=redact("invalid json", request.api_key),
            ) from None
        if not isinstance(payload, dict):
            raise UpstreamError(
                "语音转文字返回了无效数据",
                provider=self.provider_id,
                capability=self.capability,
                model=request.model,
                detail=redact(type(payload).__name__, request.api_key),
            )
        return AsrResult(
            text=str(payload.get("text") or ""),
            provider=self.provider_id,
            model=request.model,
            raw=payload,
        )
