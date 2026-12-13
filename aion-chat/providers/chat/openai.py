"""OpenAI-compatible chat adapter (streaming + non-streaming).

The adapter accepts the provider-neutral chat contract and maps it to the
OpenAI ``chat/completions`` shape.  Route metadata (base URL, reasoning
options, secret name) arrives through ``ChatRequest``; the adapter never
imports the root ``config`` module.  URL normalization is the shared
:func:`providers.http.normalize_url` implementation, so a base URL with
``/v1``, a full endpoint or a bare origin all produce one endpoint.
"""

from __future__ import annotations

import base64
import json
from typing import Any, AsyncIterator, Mapping

import httpx

from ..errors import BadRequestError, CancelledError, UpstreamError, redact
from ..http import HttpJsonClient, normalize_url
from .contracts import (
    ChatChunk,
    ChatMessage,
    ChatPart,
    ChatRequest,
    ChatResult,
    ReasoningChunk,
    TextChunk,
    ToolCallChunk,
    UsageChunk,
)

__all__ = ["OpenAICompatibleChatProvider"]


def _is_cancelled(cancel_event: Any) -> bool:
    return bool(
        cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)()
    )


def _data_url(part: ChatPart) -> str:
    encoded = base64.b64encode(part.data or b"").decode()
    mime = part.mime_type or "application/octet-stream"
    return f"data:{mime};base64,{encoded}"


def _audio_format(mime_type: str, data: bytes | None) -> str:
    mime = (mime_type or "").lower()
    if mime in {"audio/wav", "audio/x-wav", "audio/wave"}:
        return "wav"
    if mime in {"audio/mpeg", "audio/mp3"}:
        return "mp3"
    # The business layer converts unsupported containers to WAV before the
    # adapter sees them; keep a safe default for injected callers.
    return "wav"


class OpenAICompatibleChatProvider:
    """Streaming and non-streaming adapter for any OpenAI-compatible relay."""

    provider_id = "custom_openai"
    capabilities = ("chat", "vision", "audio", "video")

    def __init__(
        self,
        get_secret,
        *,
        routes: Mapping[str, Mapping[str, Any]] | None = None,
        http: HttpJsonClient | None = None,
    ) -> None:
        self._get_secret = get_secret
        self._routes = dict(routes or {})
        self._http = http or HttpJsonClient()

    # ── request mapping ────────────────────────────────────────────
    def _route(self, request: ChatRequest) -> dict[str, Any]:
        metadata = request.metadata or {}
        route = metadata.get("_route")
        if isinstance(route, Mapping):
            return dict(route)
        key = request.model_key or ""
        entry = self._routes.get(key)
        return dict(entry) if isinstance(entry, Mapping) else {}

    def _api_key(self, request: ChatRequest, route: Mapping[str, Any]) -> str:
        metadata = request.metadata or {}
        if "_api_key" in metadata:
            return str(metadata.get("_api_key") or "")
        name = str(metadata.get("_secret_name") or "")
        if not name and request.model_key:
            name = f"{self.provider_id}:{request.model_key}"
        if name:
            return str(self._get_secret(name) or "")
        return ""

    def _endpoint(self, request: ChatRequest, route: Mapping[str, Any]) -> tuple[str, str, str, dict[str, str]]:
        base_url = str(route.get("base_url") or "")
        model = str(request.model or route.get("model") or "").strip()
        url = normalize_url(base_url)
        if not url or not model:
            raise BadRequestError(
                "缺少 API 地址或模型名称",
                provider=self.provider_id,
                capability="chat",
                model=model,
                code="missing_route",
            )
        api_key = self._api_key(request, route)
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return url, model, api_key, headers

    @staticmethod
    def _openai_message(message: ChatMessage) -> dict[str, Any]:
        data: dict[str, Any] = {"role": message.role}
        if message.parts:
            content: list[dict[str, Any]] = []
            for part in message.parts:
                if part.kind == "text":
                    content.append({"type": "text", "text": part.text})
                elif part.kind == "audio":
                    content.append(
                        {
                            "type": "input_audio",
                            "input_audio": {
                                "data": base64.b64encode(part.data or b"").decode(),
                                "format": _audio_format(part.mime_type, part.data),
                            },
                        }
                    )
                elif part.kind == "video":
                    content.append(
                        {"type": "video_url", "video_url": {"url": _data_url(part)}}
                    )
                else:
                    content.append(
                        {"type": "image_url", "image_url": {"url": _data_url(part)}}
                    )
            data["content"] = content
        else:
            data["content"] = message.content
        if message.tool_calls:
            data["tool_calls"] = [dict(call) for call in message.tool_calls]
        if message.tool_call_id:
            data["tool_call_id"] = message.tool_call_id
        if message.name:
            data["name"] = message.name
        return data

    def _payload(
        self,
        request: ChatRequest,
        *,
        model: str,
        url: str,
        route: Mapping[str, Any],
        stream: bool,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [self._openai_message(item) for item in request.messages],
            "stream": stream,
        }
        if request.tools:
            payload["tools"] = [dict(tool) for tool in request.tools]
        if not stream and request.temperature is not None:
            # The legacy non-streaming relay call forwarded temperature.
            payload["temperature"] = request.temperature
        if request.max_tokens is not None:
            token_field = (
                "max_completion_tokens"
                if httpx.URL(url).host == "api.openai.com"
                else "max_tokens"
            )
            payload[token_field] = request.max_tokens
        if route.get("use_default_reasoning_effort") is False:
            payload["reasoning_effort"] = route.get("reasoning_effort", "high")
        if "enable_thinking" in route:
            # Sentinel relays are called with thinking off, matching the
            # legacy request shape.
            payload["enable_thinking"] = bool(route.get("enable_thinking"))
        return payload

    # ── streaming ──────────────────────────────────────────────────
    def _check_cancel(self, request: ChatRequest) -> None:
        if _is_cancelled(request.cancel_event):
            raise CancelledError(
                "调用已取消",
                provider=self.provider_id,
                capability="chat",
                model=request.model,
            )

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self._check_cancel(request)
        route = self._route(request)
        url, model, api_key, headers = self._endpoint(request, route)
        payload = self._payload(request, model=model, url=url, route=route, stream=True)

        normal_stop_seen = False
        data_iter = self._http.iter_sse(
            "POST",
            url,
            headers=headers,
            json=payload,
            timeout=request.timeout,
            cancel_event=request.cancel_event,
            provider=self.provider_id,
            capability="chat",
            model=model,
            secret=api_key,
        )
        async for data in data_iter:
            self._check_cancel(request)
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except (TypeError, ValueError):
                continue
            if not isinstance(chunk, dict):
                continue

            error = chunk.get("error")
            if error:
                # Preserve the legacy compatibility surface, which yielded the
                # raw SSE payload (not just the nested error object).
                raise UpstreamError(
                    "Provider 返回错误",
                    provider=self.provider_id,
                    capability="chat",
                    model=model,
                    detail=redact(data, api_key),
                    code="stream_error",
                )

            usage = chunk.get("usage")
            if isinstance(usage, dict) and usage:
                yield UsageChunk(
                    prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
                    completion_tokens=int(usage.get("completion_tokens", 0) or 0),
                    total_tokens=int(usage.get("total_tokens", 0) or 0),
                    raw=usage,
                )

            choice = (chunk.get("choices") or [{}])[0]
            if not isinstance(choice, dict):
                choice = {}
            normal_stop_seen = normal_stop_seen or choice.get("finish_reason") == "stop"
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                delta = {}
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if reasoning:
                yield ReasoningChunk(str(reasoning))
            if delta.get("content"):
                yield TextChunk(str(delta["content"]))
            # A provider can split the stop marker and usage across frames;
            # keep the last delta and close once both have arrived.
            if normal_stop_seen and isinstance(usage, dict) and usage:
                break
        # Close the SSE response deterministically when we stop before EOF.
        await data_iter.aclose()

    # ── non-streaming ──────────────────────────────────────────────
    async def complete(self, request: ChatRequest) -> ChatResult:
        self._check_cancel(request)
        route = self._route(request)
        url, model, api_key, headers = self._endpoint(request, route)
        payload = self._payload(request, model=model, url=url, route=route, stream=False)

        data = await self._http.post_json(
            url,
            method="POST",
            headers=headers,
            json=payload,
            timeout=request.timeout,
            cancel_event=request.cancel_event,
            provider=self.provider_id,
            capability="chat",
            model=model,
            secret=api_key,
        )
        if not isinstance(data, dict):
            raise UpstreamError(
                "Provider 返回内容无法解析",
                provider=self.provider_id,
                capability="chat",
                model=model,
                code="invalid_response",
                retryable=False,
            )
        error = data.get("error")
        if error:
            error_text = (
                error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
            )
            raise UpstreamError(
                "Provider 返回错误",
                provider=self.provider_id,
                capability="chat",
                model=model,
                detail=redact(error_text, api_key),
                code="provider_error",
            )

        usage = data.get("usage")
        usage_chunk = None
        if isinstance(usage, dict) and usage:
            usage_chunk = UsageChunk(
                prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
                completion_tokens=int(usage.get("completion_tokens", 0) or 0),
                total_tokens=int(usage.get("total_tokens", 0) or 0),
                raw=usage,
            )
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") if isinstance(choice, dict) else None
        message = message if isinstance(message, dict) else {}

        tool_calls: list[ToolCallChunk] = []
        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") or {}
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    parsed = json.loads(arguments)
                except (TypeError, ValueError):
                    parsed = {"_raw": arguments}
            elif isinstance(arguments, Mapping):
                parsed = dict(arguments)
            else:
                parsed = {}
            tool_calls.append(
                ToolCallChunk(
                    id=str(call.get("id") or ""),
                    name=str(function.get("name") or ""),
                    arguments=parsed,
                    raw=call,
                )
            )

        return ChatResult(
            text=message.get("content") or "",
            tool_calls=tuple(tool_calls),
            usage=usage_chunk,
            raw={"message": message},
        )
