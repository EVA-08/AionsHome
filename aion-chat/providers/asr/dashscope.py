"""DashScope real-time ASR adapter over the WebSocket inference protocol.

The connection factory is injected through the registry transports so tests
can supply a fake socket; production passes ``websockets``' ``connect``.  The
adapter owns only protocol frames and error classification, never config.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Callable

from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from ..errors import (
    AuthError,
    ConfigError,
    ProviderError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    redact,
)
from .base import AsrAdapterBase, to_pcm
from .types import AsrRequest, AsrResult

__all__ = ["DashScopeAsrProvider"]

_CHUNK_SIZE = 3200
_AUTH_MARKERS = (
    "invalidapikey",
    "invalid_api_key",
    "invalid api key",
    "api key",
    "apikey",
    "unauthorized",
    "authentication",
    "permission",
    "access denied",
    "401",
    "403",
)


def _is_auth_failure(code: str, message: str) -> bool:
    haystack = f"{code} {message}".lower()
    return any(marker in haystack for marker in _AUTH_MARKERS)


class DashScopeAsrProvider(AsrAdapterBase):
    provider_id = "dashscope"

    def __init__(self, ws_factory: Callable[..., object] | None = None) -> None:
        self._ws_factory = ws_factory

    def _connection_factory(self) -> Callable[..., object]:
        if self._ws_factory is not None:
            return self._ws_factory
        from websockets.asyncio.client import connect

        return connect

    def _error(
        self,
        cls: type[ProviderError],
        message: str,
        request: AsrRequest,
        *,
        detail: str = "",
        status_code: int | None = None,
    ) -> ProviderError:
        return cls(
            message,
            provider=self.provider_id,
            capability=self.capability,
            model=request.model,
            detail=redact(detail, request.api_key),
            status_code=status_code,
        )

    async def transcribe(self, request: AsrRequest) -> AsrResult:
        self._check_cancel(request)
        if not request.base_url:
            raise self._error(ConfigError, "语音转文字地址未配置", request)

        # Legacy PCM/FFmpeg normalization happens off-loop and keeps its
        # exact RuntimeError/ValueError messages.
        pcm, sample_rate = await asyncio.to_thread(to_pcm, request.content)
        if not pcm:
            raise ValueError("录音为空，请重新录音")

        try:
            async with asyncio.timeout(request.timeout):
                return await self._run_ws(request, pcm, sample_rate)
        except ProviderError:
            raise
        except InvalidStatus as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            cls = AuthError if status_code in (401, 403) else UpstreamError
            raise self._error(
                cls,
                "阿里云语音识别鉴权失败"
                if cls is AuthError
                else "阿里云语音识别握手失败",
                request,
                detail=type(exc).__name__,
                status_code=status_code,
            ) from None
        except ConnectionClosed as exc:
            raise self._error(
                UpstreamError,
                "阿里云语音识别连接异常关闭",
                request,
                detail=type(exc).__name__,
            ) from None
        except TimeoutError as exc:
            raise self._error(
                ProviderTimeoutError,
                "语音识别超时",
                request,
                detail=type(exc).__name__,
            ) from None
        except WebSocketException as exc:
            raise self._error(
                UpstreamError,
                "阿里云语音识别连接失败",
                request,
                detail=type(exc).__name__,
            ) from None
        except OSError as exc:
            raise self._error(
                UpstreamError,
                "阿里云语音识别连接失败",
                request,
                detail=type(exc).__name__,
            ) from None

    async def _run_ws(
        self, request: AsrRequest, pcm: bytes, sample_rate: int
    ) -> AsrResult:
        task_id = uuid.uuid4().hex
        header = {"task_id": task_id, "streaming": "duplex"}
        factory = self._connection_factory()

        async with factory(
            request.base_url,
            additional_headers={"Authorization": f"Bearer {request.api_key}"},
            open_timeout=10,
            close_timeout=2,
        ) as socket:
            await socket.send(
                json.dumps(
                    {
                        "header": {**header, "action": "run-task"},
                        "payload": {
                            "task_group": "audio",
                            "task": "asr",
                            "function": "recognition",
                            "model": request.model,
                            "input": {},
                            "parameters": {
                                "format": "pcm",
                                "sample_rate": sample_rate,
                                "language_hints": ["zh", "en"],
                            },
                        },
                    }
                )
            )

            async def receive() -> dict:
                self._check_cancel(request)
                raw = await socket.recv()
                try:
                    event = json.loads(raw)
                except (TypeError, ValueError):
                    raise self._error(
                        UpstreamError, "阿里云语音识别返回了无效数据", request
                    ) from None
                if not isinstance(event, dict):
                    raise self._error(
                        UpstreamError, "阿里云语音识别返回了无效数据", request
                    )
                event_header = event.get("header") or {}
                if event_header.get("event") == "task-failed":
                    code = str(event_header.get("error_code") or "")
                    message = str(event_header.get("error_message") or "")
                    detail = redact(f"{code} {message}".strip(), request.api_key)
                    cls = AuthError if _is_auth_failure(code, message) else UpstreamError
                    raise self._error(
                        cls, f"阿里云语音识别失败：{detail}", request, detail=detail
                    )
                return event

            while (await receive()).get("header", {}).get("event") != "task-started":
                pass

            async def send_audio() -> None:
                # Receive results concurrently so longer recordings cannot
                # fill the receive queue.
                for offset in range(0, len(pcm), _CHUNK_SIZE):
                    self._check_cancel(request)
                    await socket.send(pcm[offset : offset + _CHUNK_SIZE])
                    await asyncio.sleep(0)
                await socket.send(
                    json.dumps(
                        {
                            "header": {**header, "action": "finish-task"},
                            "payload": {"input": {}},
                        }
                    )
                )

            sender = asyncio.create_task(send_audio())
            sentences: list[str] = []
            try:
                while True:
                    event = await receive()
                    kind = (event.get("header") or {}).get("event")
                    if kind == "task-finished":
                        await sender
                        return AsrResult(
                            text="".join(sentences),
                            provider=self.provider_id,
                            model=request.model,
                        )
                    if kind == "result-generated":
                        sentence = (
                            (event.get("payload") or {})
                            .get("output", {})
                            .get("sentence")
                            or {}
                        )
                        if sentence.get("sentence_end") and not sentence.get("heartbeat"):
                            sentences.append(str(sentence.get("text") or ""))
            finally:
                if not sender.done():
                    sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
