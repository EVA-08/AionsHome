"""Shared helpers for image adapters.

Validation, reference reading and error translation that are common to more
than one HTTP image adapter live here.  Product rules (album, naming, preset
selection) stay outside the providers package.
"""

from __future__ import annotations

from pathlib import Path

from ..errors import BadRequestError, ConfigError, UpstreamError
from ..http import HttpJsonClient
from .contracts import ImageCapabilities, ImageRequest, ImageResult

__all__ = ["BaseImageProvider", "IMAGE_GEN_TIMEOUT"]

IMAGE_GEN_TIMEOUT = 600.0


class BaseImageProvider:
    provider_id = ""
    capability = "image"
    capabilities = ImageCapabilities(provider_id="")

    def __init__(self, *, http: HttpJsonClient | None = None) -> None:
        self._http = http or HttpJsonClient()

    def _validate_request(self, request: ImageRequest) -> None:
        if not str(request.prompt or "").strip():
            raise BadRequestError(
                "生图提示词不能为空",
                provider=self.provider_id,
                capability=self.capability,
                model=request.model,
            )
        limit = self.capabilities.max_references
        if limit is not None and len(request.references) > limit:
            raise BadRequestError(
                f"参考图数量超出限制（最多 {limit} 张）",
                provider=self.provider_id,
                capability=self.capability,
                model=request.model,
            )

    def _require(self, value: str, message: str, *, model: str = "") -> str:
        value = str(value or "").strip()
        if not value:
            raise ConfigError(
                message,
                provider=self.provider_id,
                capability=self.capability,
                model=model,
            )
        return value

    @staticmethod
    def _read_reference(path: str, *, provider: str, model: str) -> bytes:
        try:
            return Path(path).read_bytes()
        except OSError as exc:
            raise UpstreamError(
                "参考图读取失败",
                provider=provider,
                capability="image",
                model=model,
                detail=type(exc).__name__,
            ) from None

    def _result(self, data: bytes, *, mime_type: str, output_format: str, model: str) -> ImageResult:
        if not data:
            raise UpstreamError(
                "生图接口返回了空图片",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                code="empty_image",
                retryable=False,
            )
        return ImageResult(
            data=data,
            mime_type=mime_type or "image/png",
            output_format=output_format or "png",
            model=model,
        )
