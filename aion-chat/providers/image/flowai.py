"""Flow AI image adapter over the authenticated FlowWall MCP session.

The MCP session itself (submission, polling, download) is exposed as a CLI
event stream so the adapter can reuse :class:`~providers.cli.CliTransport`.
Flow AI's per-model reference limits are declared as :class:`ImageCapabilities`
and enforced before any upload happens.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from typing import Any, Callable, Mapping

from ..cli import CliRequest, CliTransport, CliTransportError
from ..errors import (
    BadRequestError,
    ConfigError,
    ProviderError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
)
from .base import BaseImageProvider
from .contracts import ImageCapabilities, ImageRequest, ImageResult, ProgressCallback

__all__ = [
    "FlowAIImageProvider",
    "FLOWAI_MODEL_LIMITS",
    "FLOWAI_DEFAULT_MODEL",
    "flowai_capabilities",
]

FLOWAI_DEFAULT_MODEL = "gpt_image2_5_flare"
FLOWAI_MODEL_LIMITS = {FLOWAI_DEFAULT_MODEL: 16, "seedream_5_5": 10}
_CONFIG_HINTS = ("未找到", "权限", "登录", "oauth", "settings.json", "CLI")

_FLOWAI_CAPABILITIES = ImageCapabilities(
    provider_id="flowai",
    output_formats=("png",),
    supports_gif=False,
    max_references=None,
)


def flowai_capabilities(model: str) -> ImageCapabilities:
    """Declare one Flow AI model's reference limit as an ImageCapabilities."""
    limit = FLOWAI_MODEL_LIMITS.get(str(model or "").strip())
    return ImageCapabilities(
        provider_id="flowai",
        output_formats=("png",),
        supports_gif=False,
        max_references=limit,
    )


def _default_integration_enabled(name: str) -> bool:
    """Safe default for direct adapter construction.

    Production composition always injects the integration probe; an uninjected
    adapter must not import ``config`` nor silently enable the integration.
    """
    return False


class FlowAIImageProvider(BaseImageProvider):
    provider_id = "flowai"
    capabilities = _FLOWAI_CAPABILITIES

    def __init__(
        self,
        transport: CliTransport | Any,
        *,
        integration_enabled: Callable[[str], bool] | None = None,
        timeout: float = 600.0,
    ) -> None:
        super().__init__()
        self._transport = transport
        self._integration_enabled = integration_enabled or _default_integration_enabled
        self._timeout = float(timeout)

    def capabilities_for_model(self, model: str) -> ImageCapabilities:
        return flowai_capabilities(model)

    @staticmethod
    def build_prompt(request: ImageRequest) -> str:
        labels = [ref.label_indexed for ref in request.references if ref.label_indexed]
        return "\n".join([*labels, request.prompt])

    def _config_error(self, message: str, code: str, model: str) -> ConfigError:
        return ConfigError(
            message,
            provider=self.provider_id,
            capability=self.capability,
            model=model,
            code=code,
        )

    async def _emit(self, progress: ProgressCallback | None, payload: Mapping[str, Any]) -> None:
        if progress is None:
            return
        maybe = progress(dict(payload))
        if hasattr(maybe, "__await__"):
            await maybe

    async def generate(
        self,
        request: ImageRequest,
        progress: ProgressCallback | None = None,
    ) -> ImageResult:
        self._validate_request(request)
        model = str(request.model or "").strip()
        metadata = dict(request.metadata or {})
        if not self._integration_enabled("flowwall_image"):
            raise self._config_error("FlowWall 生图集成未开启", "not_enabled", model)
        if not model:
            raise self._config_error("请填写 Flow AI 生图模型 ID", "missing_model", model)
        capabilities = self.capabilities_for_model(model)
        # Resuming an already-submitted ticket never uploads references again,
        # so the legacy implementation skipped the static limit on that path.
        if (
            not metadata.get("flow_job_id")
            and capabilities.max_references is not None
            and len(request.references) > capabilities.max_references
        ):
            raise BadRequestError(
                f"当前 Flow AI 模型最多支持 {capabilities.max_references} 张参考图",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                code="reference_limit",
            )

        cli_request = CliRequest(
            provider="flowai_image",
            model=model,
            prompt=self.build_prompt(request),
            image_paths=tuple(str(ref.path) for ref in request.references),
            timeout=request.timeout or self._timeout,
            image_results=True,
            metadata=metadata,
        )

        data: Any = None
        mime_type = "image/png"
        try:
            async with aclosing(self._transport.stream(cli_request)) as events:
                async for event in events:
                    if event.kind == "status":
                        await self._emit(
                            progress, {"type": "status", "text": event.text}
                        )
                    elif event.kind == "image":
                        item = dict(event.image or {})
                        data = item.get("data")
                        mime_type = str(item.get("mime_type") or "image/png")
                    elif event.kind == "exit" and event.exit_code not in (None, 0):
                        raise UpstreamError(
                            event.error
                            or f"Flow AI 进程异常退出（退出码 {event.exit_code}）",
                            provider=self.provider_id,
                            capability=self.capability,
                            model=model,
                            code="exit",
                        )
        except (asyncio.CancelledError, GeneratorExit):
            raise
        except ProviderError:
            raise
        except TimeoutError as exc:  # builtin/asyncio timeout from the session
            raise ProviderTimeoutError(
                "Flow AI 生图请求超时",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                detail=type(exc).__name__,
            ) from None
        except CliTransportError as exc:
            if exc.category == "config" or any(
                hint in str(exc) for hint in _CONFIG_HINTS
            ):
                raise self._config_error(
                    str(exc) or "Flow AI 配置不完整",
                    exc.code or "config",
                    model,
                ) from exc
            raise UpstreamError(
                str(exc) or "Flow AI 连接或响应异常",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                detail=type(exc).__name__,
                code=exc.code,
            ) from exc
        except ValueError as exc:
            message = str(exc) or "Flow AI 连接或响应异常"
            if "未开启" in message or any(hint in message for hint in _CONFIG_HINTS):
                raise self._config_error(message, "config", model) from None
            raise UpstreamError(
                message,
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                detail=type(exc).__name__,
            ) from None
        except Exception as exc:
            # Transport exceptions can include signed URLs. Keep them out of
            # the chat and logs.
            raise UpstreamError(
                f"Flow AI 连接或响应异常（{type(exc).__name__}），请检查本机 flowwall MCP 登录状态",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                detail=type(exc).__name__,
            ) from None

        if data is None:
            raise UpstreamError(
                "Flow AI 已完成任务，但未返回图片",
                provider=self.provider_id,
                capability=self.capability,
                model=model,
                code="no_image",
            )
        return ImageResult(
            data=data,
            mime_type=mime_type,
            output_format="png",
            model=f"flowai/{model}",
            metadata={"model": model},
        )
