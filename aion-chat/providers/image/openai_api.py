"""OpenAI-compatible image adapter used by user-configured image presets.

The adapter owns only protocol mapping: images/generations, images/edits and
chat/completions, including the historical streaming path used for the
official ``api.openai.com`` image endpoint.  The business layer resolves the
preset (base URL, key, model) and saves the resulting bytes.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import re
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

import httpx

from ..errors import (
    BadRequestError,
    ProviderError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    redact,
)
from ..http import HttpJsonClient
from .base import BaseImageProvider, IMAGE_GEN_TIMEOUT
from .contracts import ImageCapabilities, ImageRequest, ImageResult, ProgressCallback

__all__ = [
    "OpenAIImageProvider",
    "GIF_MODELS",
    "IMAGE_MODEL_TOKENS",
    "STREAM_IDLE_TIMEOUT",
    "STREAM_PARTIAL_IMAGES",
    "openai_preset_capabilities",
    "will_stream_official",
]

GIF_MODELS = frozenset({"gpt-image-2.6-flare", "gpt-image-2.6-sunburst"})
IMAGE_MODEL_TOKENS = ("gpt-image", "h3-image", "minimax-image")
STREAM_IDLE_TIMEOUT = 90.0
STREAM_PARTIAL_IMAGES = 2
_SAFE_CODE = re.compile(r"[a-z][a-z0-9_]{0,79}")


def _valid_code(value: Any) -> str:
    text = str(value or "").strip()
    return text if _SAFE_CODE.fullmatch(text) else ""


def openai_preset_capabilities(
    *, model: str = "", base_url: str = "", has_key: bool = True
) -> ImageCapabilities:
    """Declare what one resolved OpenAI-compatible preset can do."""
    supports_gif = bool(
        has_key
        and str(model or "").strip() in GIF_MODELS
        and str(base_url or "").strip()
        and not str(base_url or "").rstrip("/").endswith("/chat/completions")
    )
    return ImageCapabilities(
        provider_id="openai_api",
        output_formats=("png", "gif"),
        supports_gif=supports_gif,
        max_references=None,
        gif_models=tuple(sorted(GIF_MODELS)),
    )


def _uses_images_endpoint(base_url: str, model: str) -> bool:
    url = (base_url or "").rstrip("/")
    image_endpoint = url.endswith(("/images/generations", "/images/edits"))
    return image_endpoint or (
        any(token in (model or "").lower() for token in IMAGE_MODEL_TOKENS)
        and not url.endswith("/chat/completions")
    )


def will_stream_official(
    *, base_url: str, model: str, output_format: str | None = None
) -> bool:
    """Whether the historical official-OpenAI streaming path is used."""
    if (output_format or "png").strip().lower() == "gif":
        return False
    if not _uses_images_endpoint(base_url, model):
        return False
    return urlsplit((base_url or "").rstrip("/")).hostname == "api.openai.com"


def _openai_image_source(data: dict, *, output_format: str = "png") -> str | None:
    """Extract an image reference from an image or chat-completions payload."""

    def extract(value):
        if isinstance(value, list):
            return next((source for item in value if (source := extract(item))), None)
        if isinstance(value, dict):
            if value.get("b64_json"):
                mime = (
                    "image/gif"
                    if data.get("output_format", output_format) == "gif"
                    else "image/png"
                )
                return f"data:{mime};base64," + value["b64_json"]
            for key in ("image_urls", "images", "image_url", "url", "content", "text"):
                source = extract(value.get(key))
                if source:
                    return source
        if isinstance(value, str):
            value = value.strip()
            if value.startswith(("https://", "http://", "data:image/")) and not re.search(
                r"\s", value
            ):
                return value
            match = re.search(
                r"!\[[^\]]*\]\(\s*<?([^\s>]+?)>?(?:\s+\"[^\"]*\")?\s*\)", value
            )
            if match:
                return match.group(1)
        return None

    choices = data.get("choices") or []
    return (
        extract(data.get("data"))
        or extract(choices[0].get("message", {}) if choices else {})
        or extract(data.get("image_urls"))
    )


class OpenAIImageProvider(BaseImageProvider):
    provider_id = "openai_api"
    capabilities = ImageCapabilities(
        provider_id="openai_api",
        output_formats=("png", "gif"),
        supports_gif=True,
        max_references=None,
        gif_models=tuple(sorted(GIF_MODELS)),
    )

    def __init__(self, *, http: HttpJsonClient | None = None) -> None:
        super().__init__(http=http)

    def _build_request(
        self, request: ImageRequest
    ) -> tuple[str, dict[str, Any], bool, bool]:
        model = request.model
        url = (request.base_url or "").rstrip("/")
        image_endpoint = url.endswith(("/images/generations", "/images/edits"))
        use_images = _uses_images_endpoint(url, model)
        content: list[dict[str, Any]] = [{"type": "text", "text": request.prompt}]
        files: list[tuple[str, tuple[str, bytes, str]]] = []
        labels: list[str] = []
        for index, reference in enumerate(request.references, 1):
            path = Path(reference.path)
            mime = reference.mime_type or mimetypes.guess_type(path.name)[0] or "image/jpeg"
            data = self._read_reference(
                reference.path, provider=self.provider_id, model=model
            )
            label = reference.label_indexed if use_images else reference.label_inline
            if use_images:
                files.append(("image[]", (f"anchor-{index}{path.suffix}", data, mime)))
                if label:
                    labels.append(label)
            else:
                if label:
                    content.append({"type": "text", "text": label})
                encoded = base64.b64encode(data).decode("ascii")
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{encoded}"},
                    }
                )

        stream = False
        if use_images:
            url = url.removesuffix("/images/generations").removesuffix("/images/edits")
            if not image_endpoint and not url.endswith("/v1"):
                url += "/v1"
            if files:
                url += "/images/edits"
                kwargs: dict[str, Any] = {
                    "data": {
                        "model": model,
                        "prompt": "\n".join([*labels, request.prompt]),
                        "n": "1",
                    },
                    "files": files,
                }
            else:
                url += "/images/generations"
                kwargs = {"json": {"model": model, "prompt": request.prompt, "n": 1}}
            if request.effective_format == "gif":
                animation = {
                    "output_format": "gif",
                    "frame_count": 9,
                    "frame_duration_ms": 200,
                    "size": "auto",
                }
                if files:
                    kwargs["data"].update(
                        {key: str(value) for key, value in animation.items()}
                    )
                else:
                    kwargs["json"].update(animation)
            elif urlsplit(url).hostname == "api.openai.com":
                stream = True
                if files:
                    kwargs["data"].update(
                        stream="true", partial_images=str(STREAM_PARTIAL_IMAGES)
                    )
                else:
                    kwargs["json"].update(
                        stream=True, partial_images=STREAM_PARTIAL_IMAGES
                    )
        else:
            if not url.endswith("/chat/completions"):
                url += (
                    "/chat/completions"
                    if url.endswith("/v1")
                    else "/v1/chat/completions"
                )
            kwargs = {
                "json": {
                    "model": model,
                    "stream": False,
                    "messages": [{"role": "user", "content": content}],
                }
            }
        return url, kwargs, use_images, stream

    async def _read_stream(
        self,
        client: httpx.AsyncClient,
        url: str,
        api_key: str,
        kwargs: Mapping[str, Any],
        *,
        model: str,
        progress: ProgressCallback | None,
    ) -> dict[str, Any]:
        timeout = httpx.Timeout(IMAGE_GEN_TIMEOUT, read=STREAM_IDLE_TIMEOUT)
        for attempt in (1, 2):
            try:
                async with client.stream(
                    "POST",
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=timeout,
                    **kwargs,
                ) as response:
                    content_type = response.headers.get("content-type", "")
                    if response.status_code >= 400 or "text/event-stream" not in content_type:
                        content = await response.aread()
                        if response.status_code >= 400:
                            raise self._http.classify_response(
                                response.status_code,
                                content,
                                response.headers,
                                secret=api_key,
                                provider=self.provider_id,
                                capability=self.capability,
                                model=model,
                            )
                        try:
                            return json.loads(content)
                        except ValueError:
                            raise UpstreamError(
                                "生图接口返回了无法解析的响应",
                                provider=self.provider_id,
                                capability=self.capability,
                                model=model,
                                code="bad_response",
                            ) from None
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        try:
                            event = json.loads(line[5:])
                        except ValueError:
                            continue
                        kind = str(event.get("type") or "")
                        if kind.endswith(".completed") and event.get("b64_json"):
                            return {
                                "data": [{"b64_json": event["b64_json"]}],
                                "output_format": event.get("output_format", "png"),
                            }
                        if kind.endswith(".partial_image") and progress is not None:
                            maybe = progress(
                                {
                                    "type": kind,
                                    "partial_image_index": event.get(
                                        "partial_image_index"
                                    ),
                                }
                            )
                            if hasattr(maybe, "__await__"):
                                await maybe
                        if kind == "error" or kind.endswith(".failed"):
                            error = (
                                event.get("error")
                                if isinstance(event.get("error"), dict)
                                else event
                            )
                            raise UpstreamError(
                                "生图生成中途失败",
                                provider=self.provider_id,
                                capability=self.capability,
                                model=model,
                                code=_valid_code(
                                    error.get("code") or error.get("type")
                                ),
                                detail=redact(str(error)[:200], api_key),
                            )
                    raise httpx.RemoteProtocolError(
                        "image stream ended before completion"
                    )
            except ProviderError:
                raise
            except httpx.TransportError as exc:
                if attempt == 2:
                    if isinstance(exc, httpx.TimeoutException):
                        raise ProviderTimeoutError(
                            "生图请求超时",
                            provider=self.provider_id,
                            capability=self.capability,
                            model=model,
                            detail=type(exc).__name__,
                        ) from None
                    raise UpstreamError(
                        "生图接口连接中断",
                        provider=self.provider_id,
                        capability=self.capability,
                        model=model,
                        detail=type(exc).__name__,
                    ) from None
                print(
                    f"[image_gen] 流式生图连接中断（{type(exc).__name__}），重试一次"
                )
        raise UpstreamError(  # pragma: no cover - loop always returns or raises
            "生图接口连接中断",
            provider=self.provider_id,
            capability=self.capability,
            model=model,
        )

    async def generate(
        self,
        request: ImageRequest,
        progress: ProgressCallback | None = None,
    ) -> ImageResult:
        self._validate_request(request)
        api_key = self._require(
            request.api_key, "自定义生图线路缺少 API Key", model=request.model
        )
        base_url = self._require(
            request.base_url, "自定义生图线路缺少 API 地址", model=request.model
        )
        model = self._require(
            request.model, "自定义生图线路缺少模型名", model=request.model
        )
        url, kwargs, _use_images, stream = self._build_request(request)

        async with self._http.make_client(IMAGE_GEN_TIMEOUT) as client:
            try:
                if stream:
                    body = await self._read_stream(
                        client,
                        url,
                        api_key,
                        kwargs,
                        model=model,
                        progress=progress,
                    )
                else:
                    response = await client.post(
                        url,
                        headers={"Authorization": f"Bearer {api_key}"},
                        **kwargs,
                    )
                    response.raise_for_status()
                    body = response.json()
            except ProviderError:
                raise
            except httpx.TimeoutException as exc:
                raise ProviderTimeoutError(
                    "生图请求超时",
                    provider=self.provider_id,
                    capability=self.capability,
                    model=model,
                    detail=type(exc).__name__,
                ) from None
            except httpx.HTTPStatusError as exc:
                raise self._http.classify_response(
                    exc.response.status_code,
                    exc.response.content,
                    exc.response.headers,
                    secret=api_key,
                    provider=self.provider_id,
                    capability=self.capability,
                    model=model,
                ) from None
            except httpx.HTTPError as exc:
                raise UpstreamError(
                    "图片服务连接或响应异常",
                    provider=self.provider_id,
                    capability=self.capability,
                    model=model,
                    detail=type(exc).__name__,
                ) from None
            except ValueError as exc:
                raise UpstreamError(
                    "生图接口返回了无法解析的响应",
                    provider=self.provider_id,
                    capability=self.capability,
                    model=model,
                    detail=redact(type(exc).__name__, api_key),
                    code="bad_response",
                ) from None

            if not isinstance(body, dict):
                raise UpstreamError(
                    "生图接口返回了无法解析的响应",
                    provider=self.provider_id,
                    capability=self.capability,
                    model=model,
                    code="bad_response",
                )
            source = _openai_image_source(
                body, output_format=request.effective_format
            )
            if not source:
                raise UpstreamError(
                    "自定义接口响应中未找到图片",
                    provider=self.provider_id,
                    capability=self.capability,
                    model=model,
                    code="no_image",
                )

            if source.startswith("data:image/"):
                header, encoded = source.split(",", 1)
                if ";base64" not in header:
                    raise BadRequestError(
                        "图片数据不是 Base64 格式",
                        provider=self.provider_id,
                        capability=self.capability,
                        model=model,
                    )
                try:
                    image_bytes = base64.b64decode(encoded, validate=True)
                except (ValueError, TypeError):
                    raise UpstreamError(
                        "图片数据不是有效的 Base64",
                        provider=self.provider_id,
                        capability=self.capability,
                        model=model,
                        code="bad_response",
                    ) from None
                mime = header[len("data:") :].split(";", 1)[0] or (
                    "image/gif" if request.effective_format == "gif" else "image/png"
                )
            elif source.startswith(("https://", "http://")):
                # Never send the relay key to the independent image CDN.
                try:
                    image_response = await client.get(source, follow_redirects=True)
                    image_response.raise_for_status()
                    image_bytes = image_response.content
                    mime = (
                        image_response.headers.get("content-type", "").split(";", 1)[0]
                        or (
                            "image/gif"
                            if request.effective_format == "gif"
                            else "image/png"
                        )
                    )
                except httpx.TimeoutException as exc:
                    raise ProviderTimeoutError(
                        "生图下载超时",
                        provider=self.provider_id,
                        capability=self.capability,
                        model=model,
                        detail=type(exc).__name__,
                    ) from None
                except httpx.HTTPStatusError as exc:
                    raise self._http.classify_response(
                        exc.response.status_code,
                        exc.response.content,
                        exc.response.headers,
                        secret=api_key,
                        provider=self.provider_id,
                        capability=self.capability,
                        model=model,
                    ) from None
                except httpx.HTTPError as exc:
                    raise UpstreamError(
                        "图片下载失败",
                        provider=self.provider_id,
                        capability=self.capability,
                        model=model,
                        detail=type(exc).__name__,
                    ) from None
            else:
                raise UpstreamError(
                    "不支持的图片地址格式",
                    provider=self.provider_id,
                    capability=self.capability,
                    model=model,
                    code="bad_response",
                )

            return self._result(
                image_bytes,
                mime_type=mime,
                output_format=request.effective_format,
                model=model,
            )
