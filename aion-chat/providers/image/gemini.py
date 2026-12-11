"""Gemini native image adapter (``generateContent`` with IMAGE modality)."""

from __future__ import annotations

import base64
from typing import Any, Callable

import httpx

from ..chat.gemini import DEFAULT_GEMINI_SAFETY_SETTINGS
from ..errors import (
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    redact,
)
from ..http import HttpJsonClient
from .base import BaseImageProvider, IMAGE_GEN_TIMEOUT
from .contracts import ImageCapabilities, ImageRequest, ImageResult, ProgressCallback

__all__ = ["GeminiImageProvider", "DEFAULT_IMAGE_MODEL"]

DEFAULT_IMAGE_MODEL = "gemini-3.1-flash-lite-image"
_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_GEMINI_IMAGE_CAPABILITIES = ImageCapabilities(
    provider_id="gemini",
    output_formats=("png",),
    supports_gif=False,
    max_references=None,
)


class GeminiImageProvider(BaseImageProvider):
    provider_id = "gemini"
    capabilities = _GEMINI_IMAGE_CAPABILITIES

    def __init__(
        self,
        get_secret: Callable[[str], str],
        *,
        http: HttpJsonClient | None = None,
        base_url: str = _GEMINI_BASE_URL,
        model: str = DEFAULT_IMAGE_MODEL,
        safety_settings: Any = None,
    ) -> None:
        super().__init__(http=http)
        self._get_secret = get_secret
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._safety_settings = safety_settings or DEFAULT_GEMINI_SAFETY_SETTINGS

    def _payload(self, request: ImageRequest) -> dict[str, Any]:
        parts: list[dict[str, Any]] = [{"text": request.prompt}]
        for reference in request.references:
            if reference.label_inline:
                parts.append({"text": reference.label_inline})
            data = self._read_reference(
                reference.path, provider=self.provider_id, model=request.model
            )
            # The automatic selfie anchor always used image/jpeg historically.
            mime = "image/jpeg" if reference.legacy_selfie else (
                reference.mime_type or "image/jpeg"
            )
            parts.append(
                {
                    "inlineData": {
                        "mimeType": mime,
                        "data": base64.b64encode(data).decode("ascii"),
                    }
                }
            )
        return {
            "contents": [{"parts": parts}],
            "generationConfig": {"responseModalities": ["IMAGE", "TEXT"]},
            "safetySettings": [dict(item) for item in self._safety_settings],
        }

    async def generate(
        self,
        request: ImageRequest,
        progress: ProgressCallback | None = None,
    ) -> ImageResult:
        self._validate_request(request)
        secret = self._require(
            self._get_secret("gemini_key"),
            "尚未配置 Gemini 生图 API Key",
            model=request.model,
        )
        model = request.model or self._model
        payload = self._payload(request)
        url = f"{self._base_url}/models/{model}:generateContent?key={secret}"
        timeout = request.timeout or IMAGE_GEN_TIMEOUT

        try:
            async with self._http.make_client(timeout) as client:
                response = await client.post(url, json=payload)
                response.raise_for_status()
                data = response.json()
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                "Gemini 生图请求超时",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                detail=type(exc).__name__,
            ) from None
        except httpx.HTTPStatusError as exc:
            detail = redact(exc.response.text, secret)
            raise self._http.classify_response(
                exc.response.status_code,
                detail.encode("utf-8", errors="replace"),
                exc.response.headers,
                secret=secret,
                provider=self.provider_id,
                capability=self.capability,
                model=model,
            ) from None
        except httpx.HTTPError as exc:
            raise UpstreamError(
                "Gemini 生图连接或响应异常",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                detail=type(exc).__name__,
            ) from None
        except ValueError as exc:  # invalid JSON body
            raise UpstreamError(
                "Gemini 生图响应无法解析",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                detail=redact(type(exc).__name__, secret),
                code="bad_response",
            ) from None

        candidates = data.get("candidates") if isinstance(data, dict) else None
        if not candidates:
            message = ""
            if isinstance(data, dict):
                message = str((data.get("error") or {}).get("message") or "")
            raise UpstreamError(
                "Gemini 生图未返回图片",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                detail=redact(message, secret),
                code="no_image",
            )

        mime_type = "image/png"
        image_data = None
        for part in (candidates[0].get("content") or {}).get("parts") or []:
            inline = part.get("inlineData") if isinstance(part, dict) else None
            if inline and str(inline.get("mimeType") or "").startswith("image/"):
                image_data = inline.get("data")
                mime_type = str(inline.get("mimeType") or "image/png")
                break
        if not image_data:
            raise UpstreamError(
                "Gemini 生图响应中未找到图片特征",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                code="no_image",
            )
        try:
            raw = base64.b64decode(image_data)
        except (ValueError, TypeError):
            raise UpstreamError(
                "Gemini 生图响应图片格式无效",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                code="bad_response",
            ) from None
        return self._result(
            raw, mime_type=mime_type, output_format="png", model=model
        )
