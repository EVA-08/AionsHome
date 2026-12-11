"""Microsoft Edge free speech adapter (``edge:`` prefix).

The optional ``edge_tts`` package is imported at call time only.  This adapter
never reads a paid credential.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from ..errors import (
    BadRequestError,
    CancelledError,
    ConfigError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
)
from .contracts import TtsAudio, TtsRequest, is_valid_edge_voice

__all__ = ["EdgeTtsProvider", "EDGE_TIMEOUT"]

EDGE_TIMEOUT = 45.0


def _is_cancelled(cancel_event: Any) -> bool:
    return bool(cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)())


class EdgeTtsProvider:
    provider_id = "edge"
    default_model = "edge"

    def __init__(
        self,
        *,
        communicate_factory: Callable[..., Any] | None = None,
        timeout: float = EDGE_TIMEOUT,
    ) -> None:
        self._communicate_factory = communicate_factory
        self._timeout = timeout

    def _check_cancel(self, cancel_event: Any) -> None:
        if _is_cancelled(cancel_event):
            raise CancelledError("调用已取消", provider=self.provider_id, capability="tts")

    async def synthesize(self, request: TtsRequest) -> TtsAudio:
        self._check_cancel(request.cancel_event)
        voice = request.voice or ""
        if not is_valid_edge_voice(voice):
            raise BadRequestError(
                "Edge 音色名称无效",
                provider=self.provider_id,
                capability="tts",
                model=self.default_model,
            )
        if self._communicate_factory is None:
            try:
                import edge_tts  # optional dependency, lazy by design
            except ImportError as exc:
                raise ConfigError(
                    "缺少 edge_tts 依赖",
                    provider=self.provider_id,
                    capability="tts",
                    model=self.default_model,
                    detail=type(exc).__name__,
                ) from None
            factory = edge_tts.Communicate
        else:
            factory = self._communicate_factory

        audio = bytearray()
        try:
            async with asyncio.timeout(self._timeout):
                communicate = factory(
                    text=request.text,
                    voice=voice,
                    connect_timeout=10,
                    receive_timeout=30,
                )
                async for chunk in communicate.stream():
                    self._check_cancel(request.cancel_event)
                    if chunk.get("type") == "audio":
                        audio.extend(chunk.get("data") or b"")
        except CancelledError:
            raise
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise ProviderTimeoutError(
                "Edge 合成超时",
                provider=self.provider_id,
                capability="tts",
                model=self.default_model,
                detail=type(exc).__name__,
            ) from None
        except Exception as exc:
            raise UpstreamError(
                "Edge 合成失败",
                provider=self.provider_id,
                capability="tts",
                model=self.default_model,
                detail=type(exc).__name__,
            ) from None

        if not audio:
            raise UpstreamError(
                "Edge 未返回音频，请稍后重试",
                provider=self.provider_id,
                capability="tts",
                model=self.default_model,
            )
        return TtsAudio(data=bytes(audio), format=request.format or "mp3", provider=self.provider_id)
