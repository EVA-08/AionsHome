"""Vertex AI Gemini chat adapter.

Vertex speaks the same ``streamGenerateContent?alt=sse`` protocol as the
native Gemini adapter; only the URL, the service-account token acquisition and
the ``Authorization`` header differ.  Credentials come from the configured
``models.vertex_credentials_path``; token acquisition is injectable for tests
through ``token_provider`` (``() -> (project_id, token)``) or
``endpoint_provider`` (``(model) -> (url, headers)``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import time
from pathlib import Path
from threading import Lock
from typing import Any, AsyncIterator, Callable, Mapping

from ..errors import CancelledError, ConfigError, ProviderError
from ..http import HttpJsonClient
from .contracts import (
    ChatChunk,
    ChatRequest,
    ReasoningChunk,
    TextChunk,
    UsageChunk,
)
from .gemini import DEFAULT_GEMINI_SAFETY_SETTINGS

__all__ = ["VertexChatProvider"]

_VERTEX_BASE_URL = "https://aiplatform.googleapis.com/v1"
_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
_VERTEX_REFRESH_RETRY_DELAY = 0.6


def _is_cancelled(cancel_event: Any) -> bool:
    return bool(
        cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)()
    )


class VertexChatProvider:
    provider_id = "vertex"
    capabilities = ("chat", "vision", "audio")

    def __init__(
        self,
        *,
        credentials_path: str = "",
        http: HttpJsonClient | None = None,
        token_provider: Callable[[], tuple[str, str]] | None = None,
        endpoint_provider: Callable[[str], tuple[str, Mapping[str, str]]] | None = None,
        base_url: str = _VERTEX_BASE_URL,
        safety_settings: Mapping[str, Any] | None = None,
    ) -> None:
        self._credentials_path = str(credentials_path or "")
        self._http = http or HttpJsonClient()
        self._token_provider = token_provider
        self._endpoint_provider = endpoint_provider
        self._base_url = base_url.rstrip("/")
        self._safety_settings = tuple(
            safety_settings or DEFAULT_GEMINI_SAFETY_SETTINGS
        )
        self._lock = Lock()
        self._credentials = None

    def _check_cancel(self, request: ChatRequest) -> None:
        if _is_cancelled(request.cancel_event):
            raise CancelledError(
                "调用已取消",
                provider=self.provider_id,
                capability="chat",
                model=request.model,
            )

    # ── credentials / endpoint ─────────────────────────────────────
    def _service_account(self):
        if not self._credentials_path or not Path(self._credentials_path).is_file():
            raise FileNotFoundError(self._credentials_path)
        from google.oauth2.service_account import Credentials

        if self._credentials is None:
            self._credentials = Credentials.from_service_account_file(
                self._credentials_path, scopes=list(_SCOPES)
            )
        return self._credentials

    def _build_endpoint(self, model: str) -> tuple[str, dict[str, str]]:
        from google.auth.exceptions import TransportError
        from google.auth.transport.requests import Request

        with self._lock:
            credentials = self._service_account()
            if not credentials.valid:
                try:
                    credentials.refresh(Request())
                except TransportError as first_error:
                    print(
                        f"[vertex] 认证刷新失败（{type(first_error).__name__}: {first_error}），"
                        f"{_VERTEX_REFRESH_RETRY_DELAY:.1f}s 后重试一次",
                        file=sys.stderr,
                    )
                    time.sleep(_VERTEX_REFRESH_RETRY_DELAY)
                    credentials.refresh(Request())
            token = credentials.token
            project_id = credentials.project_id
        url = (
            f"{self._base_url}/projects/{project_id}/locations/global/"
            f"publishers/google/models/{model}:streamGenerateContent?alt=sse"
        )
        return url, {"Authorization": f"Bearer {token}"}

    def _token_endpoint(self, model: str) -> tuple[str, dict[str, str]]:
        if self._endpoint_provider is not None:
            return self._endpoint_provider(model)
        if self._token_provider is not None:
            project_id, token = self._token_provider()
            url = (
                f"{self._base_url}/projects/{project_id}/locations/global/"
                f"publishers/google/models/{model}:streamGenerateContent?alt=sse"
            )
            return url, {"Authorization": f"Bearer {token}"}
        return self._build_endpoint(model)

    async def _endpoint(self, model: str) -> tuple[str, dict[str, str]]:
        try:
            if self._endpoint_provider is not None:
                import inspect

                if inspect.iscoroutinefunction(self._endpoint_provider):
                    url, headers = await self._endpoint_provider(model)
                else:
                    url, headers = await asyncio.to_thread(
                        self._endpoint_provider, model
                    )
            else:
                url, headers = await asyncio.to_thread(self._token_endpoint, model)
        except ProviderError:
            raise
        except Exception as error:  # missing file, invalid JSON, network, ...
            print(f"[vertex] 认证失败: {type(error).__name__}: {error}", file=sys.stderr)
            raise ConfigError(
                "Vertex 凭证不可用",
                provider=self.provider_id,
                capability="chat",
                model=model,
                detail=type(error).__name__,
                code="vertex_auth",
            ) from None
        return url, dict(headers)

    # ── payload ────────────────────────────────────────────────────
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
            parts.append({"text": message.content or ""})
        return {
            "role": "user" if message.role == "user" else "model",
            "parts": parts,
        }

    # ── streaming ──────────────────────────────────────────────────
    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self._check_cancel(request)
        url, headers = await self._endpoint(request.model)
        payload = self._build_payload(request)
        authorization = headers.get("Authorization", "")
        secret = authorization[7:] if authorization.lower().startswith("bearer ") else ""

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
