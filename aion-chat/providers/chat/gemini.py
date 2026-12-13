"""Gemini native chat adapter (``streamGenerateContent?alt=sse``)."""

from __future__ import annotations

import base64
import json
from typing import Any, AsyncIterator, Callable, Mapping

from ..errors import CancelledError
from ..http import HttpJsonClient
from .contracts import (
    ChatChunk,
    ChatPart,
    ChatRequest,
    ReasoningChunk,
    TextChunk,
    UsageChunk,
)

__all__ = ["GeminiChatProvider", "DEFAULT_GEMINI_SAFETY_SETTINGS"]

# Mirrors config.GEMINI_SAFETY_SETTINGS.  Provider code never imports config.
DEFAULT_GEMINI_SAFETY_SETTINGS: tuple[dict[str, str], ...] = (
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
)

_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


def _is_cancelled(cancel_event: Any) -> bool:
    return bool(cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)())


class GeminiChatProvider:
    provider_id = "gemini"
    capabilities = ("chat", "vision", "audio")

    def __init__(
        self,
        get_secret: Callable[[str], str],
        *,
        http: HttpJsonClient | None = None,
        base_url: str = _GEMINI_BASE_URL,
        safety_settings: Mapping[str, Any] | None = None,
    ) -> None:
        self._get_secret = get_secret
        self._http = http or HttpJsonClient()
        self._base_url = base_url.rstrip("/")
        self._safety_settings = tuple(safety_settings or DEFAULT_GEMINI_SAFETY_SETTINGS)

    def _secret(self, request: ChatRequest) -> str:
        """Sentinel calls pass their own gemini-free key via request metadata."""
        metadata = request.metadata or {}
        if "_api_key" in metadata:
            return str(metadata.get("_api_key") or "")
        name = str(metadata.get("_secret_name") or "gemini_key")
        return str(self._get_secret(name) or "")

    def _check_cancel(self, request: ChatRequest) -> None:
        if _is_cancelled(request.cancel_event):
            raise CancelledError(
                "调用已取消",
                provider=self.provider_id,
                capability="chat",
                model=request.model,
            )

    def _build_payload(self, request: ChatRequest) -> dict[str, Any]:
        contents = [self._content(message) for message in request.messages]
        payload: dict[str, Any] = {
            "contents": contents,
            "safetySettings": [dict(item) for item in self._safety_settings],
        }
        if request.system_instruction:
            payload["systemInstruction"] = {
                "parts": [{"text": text} for text in request.system_instruction]
            }

        generation: dict[str, Any] = {}
        if request.max_tokens is not None:
            generation["maxOutputTokens"] = request.max_tokens
        thinking: dict[str, Any] = {}
        if request.include_thoughts:
            thinking["includeThoughts"] = True
        level = (request.thinking_level or "").strip().upper()
        if level:
            thinking["thinkingLevel"] = level
        if thinking:
            generation["thinkingConfig"] = thinking
        if generation:
            payload["generationConfig"] = generation
        return payload

    @staticmethod
    def _content(message) -> dict[str, Any]:
        parts: list[dict[str, Any]] = []
        for part in message.parts:
            if part.kind == "text":
                parts.append({"text": part.text})
            else:
                parts.append(
                    {
                        "inline_data": {
                            "mime_type": part.mime_type,
                            "data": base64.b64encode(part.data or b"").decode(),
                        }
                    }
                )
        if not parts:
            parts.append({"text": message.content})
        return {
            "role": "user" if message.role == "user" else "model",
            "parts": parts,
        }

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self._check_cancel(request)
        secret = self._secret(request)
        payload = self._build_payload(request)
        url = (
            f"{self._base_url}/models/{request.model}:streamGenerateContent"
            f"?alt=sse&key={secret}"
        )

        normal_stop_seen = False
        data_iter = self._http.iter_sse(
            "POST",
            url,
            headers={},
            json=payload,
            timeout=request.timeout,
            cancel_event=request.cancel_event,
            provider=self.provider_id,
            capability="chat",
            model=request.model,
            secret=secret,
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

            usage = chunk.get("usageMetadata")
            candidate = (chunk.get("candidates") or [{}])[0]
            if not isinstance(candidate, dict):
                candidate = {}
            normal_stop_seen = normal_stop_seen or candidate.get("finishReason") == "STOP"
            parts = (candidate.get("content") or {}).get("parts") or []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                text = part.get("text", "")
                if not text:
                    continue
                if part.get("thought"):
                    self._check_cancel(request)
                    yield ReasoningChunk(text)
                else:
                    yield TextChunk(text)

            final_usage = isinstance(usage, dict) and bool(usage)
            if final_usage:
                yield UsageChunk(
                    prompt_tokens=int(usage.get("promptTokenCount", 0) or 0),
                    completion_tokens=int(usage.get("candidatesTokenCount", 0) or 0),
                    total_tokens=int(usage.get("totalTokenCount", 0) or 0),
                    raw=usage,
                )
            if normal_stop_seen and final_usage:
                break
        # Close the SSE response deterministically when we stop before EOF.
        await data_iter.aclose()
