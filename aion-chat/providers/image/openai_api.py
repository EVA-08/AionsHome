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


def _is_xai_endpoint(url: str) -> bool:
    return urlsplit(url).hostname == "api.x.ai"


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
        reference_images: list[tuple[str, bytes]] = []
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
                reference_images.append((mime, data))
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
                if _is_xai_endpoint(url):
                    # xAI's /images/edits expects JSON image objects, not the
                    # OpenAI multipart ``image[]`` shape.
                    images = [
                        {
                            "url": "data:"
                            + mime
                            + ";base64,"
                            + base64.b64encode(data).decode("ascii"),
                            "type": "image_url",
                        }
                        for mime, data in reference_images
                    ]
                    payload: dict[str, Any] = {
                        "model": model,
                        "prompt": "\n".join([*labels, request.prompt]),
                        "n": 1,
                    }
                    if len(images) == 1:
                        payload["image"] = images[0]
                    else:
                        payload["images"] = images
                    kwargs = {"json": payload}
                else:
                    kwargs = {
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
            if request.effective_format == "gif" and not _is_xai_endpoint(url):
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
        url: str,
        api_key: str,
        kwargs: Mapping[str, Any],
        *,
        model: str,
        progress: ProgressCallback | None,
    ) -> dict[str, Any]:
        # The official OpenAI image stream historically retried once on a
        # transport error.  Keep that legacy behavior explicit in the shared
        # client call: a single transport retry, but never retry an HTTP status
        # or a response that already produced data (non-idempotent creation).
        timeout = httpx.Timeout(IMAGE_GEN_TIMEOUT, read=STREAM_IDLE_TIMEOUT)
        events = self._http.iter_sse_or_json(
            "POST",
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            json=kwargs.get("json"),
            data=kwargs.get("data"),
            files=kwargs.get("files"),
            timeout=timeout,
            provider=self.provider_id,
            capability=self.capability,
            model=model,
            secret=api_key,
            retryable=True,
            max_retries=1,
            retry_statuses=frozenset(),
        )
        async for kind, payload in events:
            if kind == "json":
                return payload
            try:
                event = json.loads(payload)
            except ValueError:
                continue
            event_kind = str(event.get("type") or "")
            if event_kind.endswith(".completed") and event.get("b64_json"):
                return {
                    "data": [{"b64_json": event["b64_json"]}],
                    "output_format": event.get("output_format", "png"),
                }
            if event_kind.endswith(".partial_image") and progress is not None:
                maybe = progress(
                    {
                        "type": event_kind,
                        "partial_image_index": event.get("partial_image_index"),
                    }
                )
                if hasattr(maybe, "__await__"):
                    await maybe
            if event_kind == "error" or event_kind.endswith(".failed"):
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
                    code=_valid_code(error.get("code") or error.get("type")),
                    detail=redact(str(error)[:200], api_key),
                )
        # The stream ended before a completed event.
        raise UpstreamError(
            "生图接口连接中断",
            provider=self.provider_id,
            capability=self.capability,
            model=model,
            code="stream_incomplete",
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

        try:
            if stream:
                body = await self._read_stream(
                    url,
                    api_key,
                    kwargs,
                    model=model,
                    progress=progress,
                )
            else:
                # Image creation is non-idempotent; the shared client does not
                # retry it by default.
                response = await self._http.post(
                    "POST",
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=kwargs.get("json"),
                    data=kwargs.get("data"),
                    files=kwargs.get("files"),
                    timeout=IMAGE_GEN_TIMEOUT,
                    provider=self.provider_id,
                    capability=self.capability,
                    model=model,
                    secret=api_key,
                )
                body = response.json()
        except ProviderError:
            raise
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
            image_response = await self._http.request(
                "GET",
                source,
                timeout=IMAGE_GEN_TIMEOUT,
                follow_redirects=True,
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                secret=api_key,
            )
            image_bytes = image_response.content
            mime = (
                image_response.headers.get("content-type", "").split(";", 1)[0]
                or (
                    "image/gif"
                    if request.effective_format == "gif"
                    else "image/png"
                )
            )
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
