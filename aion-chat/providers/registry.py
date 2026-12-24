"""Provider registry and the single composition seam ``build_registry``.

The registry is built from a read-only config snapshot, a ``get_secret``
callable, injectable transports and cheap probes.  It deliberately never
imports the root ``config`` module; runtime composition passes a snapshot in.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Mapping

import httpx

import dependency_groups
from .asr.types import AsrProvider, AsrRequest
from .asr.dashscope import DashScopeAsrProvider
from .asr.openai import OpenAIAsrProvider
from .catalog import ModelCatalog
from .chat.acp import AcpChatProvider
from .chat.codex import CodexChatProvider
from .chat.contracts import (
    ChatChunk,
    ChatProvider,
    ChatRequest,
    ChatResult,
    TextChunk,
    UsageChunk,
    aggregate_events,
)
from .chat.gemini import GeminiChatProvider
from .chat.openai import OpenAICompatibleChatProvider
from .chat.vertex import VertexChatProvider
from .cli import CliTransport
from .embedding.gemini import GeminiEmbeddingProvider
from .embedding.openai import OpenAIEmbeddingProvider
from .embedding.types import EmbeddingProvider, EmbeddingRequest, EmbeddingResult
from .errors import BadRequestError
from .errors import CancelledError as ProviderCancelledError
from .errors import ConfigError, ProviderError
from .http import HttpJsonClient
from .image.codex import CodexImageProvider
from .image.contracts import (
    ImageCapabilities,
    ImageProvider,
    ImageRequest,
    ImageResult,
    ProgressCallback,
)
from .image.flowai import FlowAIImageProvider
from .image.gemini import GeminiImageProvider
from .image.openai_api import OpenAIImageProvider
from .search.base import SearchProvider
from .search.tavily import TavilySearchProvider
from .search.types import ExtractResult, SearchResult
from .tts.contracts import TtsProvider, TtsRequest, split_voice
from .tts.edge import EdgeTtsProvider
from .tts.elevenlabs import ElevenLabsTtsProvider
from .tts.minimax import MinimaxTtsProvider
from .tts.siliconflow import SiliconFlowTtsProvider
from .usage import NullUsageSink, UsageRecord, UsageSink

__all__ = [
    "BoundAsrProvider",
    "BoundChatProvider",
    "BoundEmbeddingProvider",
    "BoundImageProvider",
    "BoundSearchProvider",
    "BoundTtsProvider",
    "ProviderRegistry",
    "RegistryStatus",
    "SentinelRoute",
    "build_registry",
    "stream_fallback",
]


@dataclass(frozen=True)
class RegistryStatus:
    provider: str
    capability: str
    enabled: bool
    ready: bool
    reason: str = ""


@dataclass(frozen=True)
class SentinelRoute:
    """One sentinel turn resolved by the registry, with request metadata.

    The business layer only passes its ``get_sentinel_config()`` mapping in;
    it never has to branch on the route itself.  ``metadata`` carries the
    per-request route details (base URL, key, scheduling) that adapters
    consume, and ``max_tokens`` keeps the legacy OpenAI relay limit.
    """

    provider: BoundChatProvider
    model: str
    metadata: Mapping[str, Any] = field(default_factory=dict)
    max_tokens: int | None = None


# Readiness probes the registry may reuse from the integration registry's
# vocabulary.  Every one is cheap and local: no sockets, no subprocesses.
CAPABILITIES: tuple[str, ...] = ("chat", "tts", "asr", "image", "embedding", "search")

_AGY_CHAT_DENIALS = (
    "write_file(*)",
    "command(*)",
    "unsandboxed(*)",
    "mcp(*)",
    "execute_url(*)",
)


def _fallback_error(error: ProviderError, attempted: list[str]) -> ProviderError:
    """Re-raise the last failure naming every attempted provider, no secrets."""
    if len(attempted) <= 1:
        return error
    message = f"{error.user_message}（已尝试：{'、'.join(attempted)}）"
    try:
        return type(error)(
            message,
            provider=error.provider,
            capability=error.capability,
            model=error.model,
            retryable=error.retryable,
            retry_after=error.retry_after,
            detail=error.detail,
            status_code=error.status_code,
            code=error.code,
        )
    except TypeError:  # pragma: no cover - defensive for custom subclasses
        return error


def _chat_chunk_visible(chunk: Any) -> bool:
    return isinstance(chunk, TextChunk) and bool(chunk.text)


async def stream_fallback(
    chain: tuple[str, ...],
    factory: Callable[[str], AsyncIterator[Any]],
    *,
    is_visible: Callable[[Any], bool] | None = None,
    label: Callable[[str], str] | None = None,
) -> AsyncIterator[Any]:
    """One implementation of the explicit-fallback streaming rule.

    Cancellation and bad requests are never replayed; other provider failures
    advance through the configured order, but only until the first visible
    item.  The final failure names every attempted provider without exposing
    secrets.  Business entry points pass the chain from
    :meth:`ProviderRegistry.fallback_chain`; the registry method delegates
    here so chat and non-chat callers share exactly one rule.
    """
    visible_emitted = False
    attempted: list[str] = []
    for index, name in enumerate(chain):
        attempted.append(label(name) if label is not None else name)
        try:
            async for item in factory(name):
                if is_visible is not None and is_visible(item):
                    visible_emitted = True
                yield item
            return
        except (ProviderCancelledError, BadRequestError):
            raise
        except ProviderError as error:
            if visible_emitted or index == len(chain) - 1:
                raise _fallback_error(error, attempted) from None
            continue


class BoundChatProvider:
    """One adapter resolved for a model, with the usage boundary attached."""

    capability = "chat"

    def __init__(
        self,
        adapter: ChatProvider,
        *,
        model: str,
        model_key: str,
        sink: UsageSink,
        thinking_level: str | None = None,
    ) -> None:
        self._adapter = adapter
        self._model = model
        self._model_key = model_key or model
        self._sink = sink
        self._thinking_level = thinking_level

    @property
    def provider_id(self) -> str:
        return getattr(self._adapter, "provider_id", "")

    def _prepare(self, request: ChatRequest) -> ChatRequest:
        if (
            not request.model
            or not request.model_key
            or (request.thinking_level is None and self._thinking_level is not None)
        ):
            request = replace(
                request,
                model=request.model or self._model,
                model_key=request.model_key or self._model_key,
                thinking_level=(
                    request.thinking_level
                    if request.thinking_level is not None
                    else self._thinking_level
                ),
            )
        return request

    def _record(
        self,
        request: ChatRequest,
        *,
        started_at: float,
        outcome: str,
        error: BaseException | None,
        usage: UsageChunk | None,
    ) -> None:
        finished_at = time.time()
        category = getattr(error, "category", None)
        if category is None and outcome == "cancelled":
            category = "cancelled"
        elif category is None and error is not None:
            category = type(error).__name__
        metadata = {
            key: value
            for key, value in (request.metadata or {}).items()
            if not str(key).startswith("_")
        }
        self._sink.record(
            UsageRecord(
                capability=self.capability,
                provider=self.provider_id,
                model=request.model or self._model,
                started_at=started_at,
                finished_at=finished_at,
                latency_ms=round(max(0.0, finished_at - started_at) * 1000, 3),
                prompt_tokens=usage.prompt_tokens if usage else 0,
                completion_tokens=usage.completion_tokens if usage else 0,
                total_tokens=usage.total_tokens if usage else 0,
                outcome=outcome,
                error_category=category,
                error_message=str(error) if error is not None else None,
                trace_label=str(metadata.get("trace_label", "") or ""),
                metadata=metadata,
            )
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        request = self._prepare(request)
        started_at = time.time()
        outcome = "success"
        error: BaseException | None = None
        usage: UsageChunk | None = None
        try:
            async for event in self._adapter.stream(request):
                if isinstance(event, UsageChunk):
                    usage = event
                yield event
        except ProviderCancelledError as exc:
            outcome, error = "cancelled", exc
            raise
        except (asyncio.CancelledError, GeneratorExit):
            outcome = "cancelled"
            raise
        except ProviderError as exc:
            outcome, error = "error", exc
            raise
        except Exception as exc:  # bubble programming errors, still record the call
            outcome, error = "error", exc
            raise
        finally:
            self._record(
                request,
                started_at=started_at,
                outcome=outcome,
                error=error,
                usage=usage,
            )

    async def complete(self, request: ChatRequest) -> ChatResult:
        """Non-streaming call; records exactly one usage entry like ``stream``."""
        request = self._prepare(request)
        started_at = time.time()
        outcome = "success"
        error: BaseException | None = None
        usage: UsageChunk | None = None
        result: ChatResult | None = None
        try:
            adapter_complete = getattr(self._adapter, "complete", None)
            if adapter_complete is not None:
                result = await adapter_complete(request)
            else:
                result = aggregate_events([event async for event in self._adapter.stream(request)])
            usage = result.usage
            return result
        except ProviderCancelledError as exc:
            outcome, error = "cancelled", exc
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except ProviderError as exc:
            outcome, error = "error", exc
            raise
        except Exception as exc:
            outcome, error = "error", exc
            raise
        finally:
            self._record(
                request,
                started_at=started_at,
                outcome=outcome,
                error=error,
                usage=usage,
            )


class BoundAsrProvider:
    """One ASR adapter resolved for a request, with the usage boundary attached."""

    capability = "asr"

    def __init__(self, adapter: AsrProvider, *, sink: UsageSink) -> None:
        self._adapter = adapter
        self._sink = sink

    @property
    def provider_id(self) -> str:
        return getattr(self._adapter, "provider_id", "")

    async def transcribe(self, request: AsrRequest):
        started_at = time.time()
        outcome = "success"
        error: BaseException | None = None
        model = request.model
        try:
            return await self._adapter.transcribe(request)
        except ProviderCancelledError as exc:
            outcome, error = "cancelled", exc
            raise
        except (asyncio.CancelledError, GeneratorExit):
            outcome = "cancelled"
            raise
        except ProviderError as exc:
            outcome, error = "error", exc
            raise
        except Exception as exc:  # bubble programming errors, still record the call
            outcome, error = "error", exc
            raise
        finally:
            finished_at = time.time()
            category = getattr(error, "category", None)
            if category is None and outcome == "cancelled":
                category = "cancelled"
            elif category is None and error is not None:
                category = type(error).__name__
            self._sink.record(
                UsageRecord(
                    capability=self.capability,
                    provider=self.provider_id,
                    model=model,
                    started_at=started_at,
                    finished_at=finished_at,
                    latency_ms=round(max(0.0, finished_at - started_at) * 1000, 3),
                    outcome=outcome,
                    error_category=category,
                    error_message=str(error) if error is not None else None,
                    trace_label=str(request.metadata.get("trace_label", "") or ""),
                    metadata=dict(request.metadata),
                )
            )


class BoundEmbeddingProvider:
    """One embedding adapter with the single usage record attached."""

    capability = "embedding"

    def __init__(self, adapter: EmbeddingProvider, *, sink: UsageSink) -> None:
        self._adapter = adapter
        self._sink = sink

    @property
    def provider_id(self) -> str:
        return getattr(self._adapter, "provider_id", "")

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResult:
        started_at = time.time()
        outcome = "success"
        error: BaseException | None = None
        model = request.model or getattr(self._adapter, "model", "")
        try:
            return await self._adapter.embed(request)
        except ProviderCancelledError as exc:
            outcome, error = "cancelled", exc
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except ProviderError as exc:
            outcome, error = "error", exc
            raise
        except Exception as exc:  # bubble programming errors, still record the call
            outcome, error = "error", exc
            raise
        finally:
            finished_at = time.time()
            category = getattr(error, "category", None)
            if category is None and outcome == "cancelled":
                category = "cancelled"
            elif category is None and error is not None:
                category = type(error).__name__
            self._sink.record(
                UsageRecord(
                    capability=self.capability,
                    provider=self.provider_id,
                    model=model,
                    started_at=started_at,
                    finished_at=finished_at,
                    latency_ms=round(max(0.0, finished_at - started_at) * 1000, 3),
                    outcome=outcome,
                    error_category=category,
                    error_message=str(error) if error is not None else None,
                    trace_label=str(request.metadata.get("trace_label", "") or ""),
                    metadata=dict(request.metadata),
                )
            )


class BoundImageProvider:
    """One image adapter resolved for a route, with the usage boundary attached."""

    capability = "image"

    def __init__(
        self,
        adapter: ImageProvider,
        *,
        sink: UsageSink,
    ) -> None:
        self._adapter = adapter
        self._sink = sink

    @property
    def provider_id(self) -> str:
        return getattr(self._adapter, "provider_id", "")

    @property
    def capabilities(self) -> ImageCapabilities:
        return self._adapter.capabilities

    def capabilities_for_model(self, model: str) -> ImageCapabilities:
        """Per-model limits when an adapter declares them (Flow AI)."""
        getter = getattr(self._adapter, "capabilities_for_model", None)
        return getter(model) if getter is not None else self._adapter.capabilities

    async def generate(
        self,
        request: ImageRequest,
        progress: ProgressCallback | None = None,
    ) -> ImageResult:
        started_at = time.time()
        outcome = "success"
        error: BaseException | None = None
        model = request.model or ""
        try:
            return await self._adapter.generate(request, progress)
        except ProviderCancelledError as exc:
            outcome, error = "cancelled", exc
            raise
        except (asyncio.CancelledError, GeneratorExit):
            outcome = "cancelled"
            raise
        except ProviderError as exc:
            outcome, error = "error", exc
            raise
        except Exception as exc:  # bubble programming errors, still record the call
            outcome, error = "error", exc
            raise
        finally:
            finished_at = time.time()
            category = getattr(error, "category", None)
            if category is None and outcome == "cancelled":
                category = "cancelled"
            elif category is None and error is not None:
                category = type(error).__name__
            metadata = {
                key: value
                for key, value in dict(request.metadata).items()
                if not str(key).startswith("_") and not callable(value)
            }
            self._sink.record(
                UsageRecord(
                    capability=self.capability,
                    provider=self.provider_id,
                    model=model,
                    started_at=started_at,
                    finished_at=finished_at,
                    latency_ms=round(max(0.0, finished_at - started_at) * 1000, 3),
                    outcome=outcome,
                    error_category=category,
                    error_message=str(error) if error is not None else None,
                    trace_label=str(metadata.get("trace_label", "") or ""),
                    metadata=metadata,
                )
            )


class BoundTtsProvider:
    """One TTS adapter resolved for a voice, with the usage boundary attached."""

    capability = "tts"

    def __init__(
        self,
        adapter: TtsProvider,
        *,
        voice: str,
        sink: UsageSink,
    ) -> None:
        self._adapter = adapter
        self._voice = voice
        self._sink = sink

    @property
    def provider_id(self) -> str:
        return getattr(self._adapter, "provider_id", "")

    @property
    def voice(self) -> str:
        return self._voice

    @property
    def default_model(self) -> str:
        return str(getattr(self._adapter, "default_model", "") or "")

    async def list_voices(self) -> list[dict]:
        """Delegate the provider catalog call; the adapter owns the transport."""
        method = getattr(self._adapter, "list_voices", None)
        if method is None:
            raise ConfigError(
                f"Provider 不支持音色列表: {self.provider_id}",
                provider=self.provider_id,
                capability=self.capability,
            )
        return await method()

    async def synthesize(self, request: TtsRequest):
        if request.voice != self._voice:
            request = replace(request, voice=self._voice)
        started_at = time.time()
        outcome = "success"
        error: BaseException | None = None
        model = request.model or self.default_model
        try:
            return await self._adapter.synthesize(request)
        except ProviderCancelledError as exc:
            outcome, error = "cancelled", exc
            raise
        except (asyncio.CancelledError, GeneratorExit):
            outcome = "cancelled"
            raise
        except ProviderError as exc:
            outcome, error = "error", exc
            raise
        except Exception as exc:  # bubble programming errors, still record the call
            outcome, error = "error", exc
            raise
        finally:
            finished_at = time.time()
            category = getattr(error, "category", None)
            if category is None and outcome == "cancelled":
                category = "cancelled"
            elif category is None and error is not None:
                category = type(error).__name__
            self._sink.record(
                UsageRecord(
                    capability=self.capability,
                    provider=self.provider_id,
                    model=model,
                    started_at=started_at,
                    finished_at=finished_at,
                    latency_ms=round(max(0.0, finished_at - started_at) * 1000, 3),
                    outcome=outcome,
                    error_category=category,
                    error_message=str(error) if error is not None else None,
                    trace_label=str(request.metadata.get("trace_label", "") or ""),
                    metadata=dict(request.metadata),
                )
            )


class BoundSearchProvider:
    """One search adapter with the usage boundary attached.

    ``search`` and ``extract`` record exactly one ``UsageRecord`` each,
    including failures and cancellation.
    """

    capability = "search"

    def __init__(self, adapter: SearchProvider, *, sink: UsageSink) -> None:
        self._adapter = adapter
        self._sink = sink

    @property
    def provider_id(self) -> str:
        return getattr(self._adapter, "provider_id", "")

    def readiness(self) -> tuple[bool, str]:
        return self._adapter.readiness()

    async def search(
        self,
        query: str,
        *,
        max_results: int = 5,
        timeout: float = 30.0,
        cancel_event: Any = None,
    ) -> SearchResult:
        return await self._call(
            "search",
            lambda: self._adapter.search(
                query,
                max_results=max_results,
                timeout=timeout,
                cancel_event=cancel_event,
            ),
        )

    async def extract(
        self,
        url: str,
        *,
        query: str = "",
        timeout: float = 30.0,
        cancel_event: Any = None,
    ) -> ExtractResult:
        return await self._call(
            "extract",
            lambda: self._adapter.extract(
                url,
                query=query,
                timeout=timeout,
                cancel_event=cancel_event,
            ),
        )

    async def _call(self, operation: str, call):
        started_at = time.time()
        outcome = "success"
        error: BaseException | None = None
        try:
            return await call()
        except ProviderCancelledError as exc:
            outcome, error = "cancelled", exc
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except ProviderError as exc:
            outcome, error = "error", exc
            raise
        except Exception as exc:
            outcome, error = "error", exc
            raise
        finally:
            finished_at = time.time()
            category = getattr(error, "category", None)
            if category is None and outcome == "cancelled":
                category = "cancelled"
            elif category is None and error is not None:
                category = type(error).__name__
            self._sink.record(
                UsageRecord(
                    capability=self.capability,
                    provider=self.provider_id,
                    model="",
                    started_at=started_at,
                    finished_at=finished_at,
                    latency_ms=round(max(0.0, finished_at - started_at) * 1000, 3),
                    outcome=outcome,
                    error_category=category,
                    error_message=str(error) if error is not None else None,
                    trace_label=operation,
                    metadata={"operation": operation},
                )
            )


class ProviderRegistry:
    def __init__(
        self,
        *,
        catalog: ModelCatalog,
        get_secret: Callable[[str], str],
        adapters: Mapping[str, ChatProvider],
        asr_adapters: Mapping[str, AsrProvider] | None = None,
        tts_adapters: Mapping[str, TtsProvider] | None = None,
        image_adapters: Mapping[str, ImageProvider] | None = None,
        config_snapshot: Mapping[str, Any] | None = None,
        probes: Mapping[str, Any] | None = None,
        generation: str = "0",
        usage_sink: UsageSink | None = None,
        embedding_adapter: EmbeddingProvider | None = None,
        embedding_adapters: Mapping[str, EmbeddingProvider] | None = None,
        search_adapter: SearchProvider | None = None,
        sentinel_adapters: Mapping[str, ChatProvider] | None = None,
    ) -> None:
        self.catalog = catalog
        self.generation = generation
        self._get_secret = get_secret
        self._adapters = dict(adapters)
        self._sentinel_adapters = dict(sentinel_adapters or {})
        self._asr_adapters = dict(asr_adapters or {})
        self._tts_adapters = dict(tts_adapters or {})
        self._image_adapters = dict(image_adapters or {})
        self._config = dict(config_snapshot or {})
        self._probes = dict(probes or {})
        self._usage_sink = usage_sink or NullUsageSink()
        self._embedding_adapter = embedding_adapter
        self._embedding_adapters = dict(embedding_adapters or {})
        if embedding_adapter is not None:
            self._embedding_adapters.setdefault(
                getattr(embedding_adapter, "provider_id", ""), embedding_adapter
            )
        self._search_adapter = search_adapter

    def _bind(
        self,
        provider_id: str,
        *,
        model: str,
        model_key: str,
        adapter: ChatProvider | None = None,
        thinking_level: str | None = None,
    ) -> BoundChatProvider:
        adapter = adapter or self._adapters.get(provider_id)
        if adapter is None:
            raise ConfigError(
                f"Provider 未就绪: {provider_id}",
                provider=provider_id,
                capability="chat",
                model=model,
            )
        return BoundChatProvider(
            adapter,
            model=model,
            model_key=model_key or provider_id,
            sink=self._usage_sink,
            thinking_level=thinking_level,
        )

    def chat(self, model_key: str) -> BoundChatProvider:
        info = self.catalog.resolve(model_key)
        return self._bind(
            info.provider,
            model=info.model,
            model_key=model_key,
            thinking_level=info.thinking_level,
        )

    def chat_by_provider(
        self, provider_id: str, *, model: str = "", model_key: str = ""
    ) -> BoundChatProvider:
        return self._bind(provider_id, model=model, model_key=model_key or provider_id)

    def sentinel(self, scfg: Mapping[str, Any]) -> SentinelRoute:
        """Resolve one ``get_sentinel_config()`` mapping to a Chat provider.

        ``codex_luna`` uses the sentinel-configured Codex adapter (temp
        workspace, tool-free command); ``original`` with a custom relay uses
        the OpenAI-compatible adapter; ``original`` without one falls back to
        the Gemini adapter with the supplied gemini-free key.
        """
        provider_id = str(scfg.get("provider") or "")
        model = str(scfg.get("model") or "")
        if provider_id == "codex":
            adapter = self._sentinel_adapters.get("codex") or self._adapters.get(
                "codex_cli"
            )
            return SentinelRoute(
                self._bind(
                    "codex_cli",
                    model=model,
                    model_key="sentinel:codex_luna",
                    adapter=adapter,
                ),
                model=model,
                metadata={
                    "_cli_use_chat_slot": bool(scfg.get("use_chat_slot", True)),
                },
            )
        if bool(scfg.get("use_openai")) or provider_id == "openai_compatible":
            return SentinelRoute(
                self._bind(
                    "custom_openai",
                    model=model,
                    model_key="sentinel:original",
                ),
                model=model,
                metadata={
                    "_route": {
                        "base_url": str(scfg.get("base_url") or ""),
                        "model": model,
                        "enable_thinking": False,
                    },
                    "_api_key": str(scfg.get("api_key") or ""),
                },
                # Matches the legacy sentinel relay payload.
                max_tokens=4096,
            )
        if provider_id in ("", "gemini"):
            return SentinelRoute(
                self._bind("gemini", model=model, model_key="sentinel:original"),
                model=model,
                metadata={"_api_key": str(scfg.get("api_key") or "")},
            )
        raise ConfigError(
            f"未知哨兵线路: {provider_id}",
            provider=provider_id,
            capability="chat",
            model=model,
            code="unknown_sentinel_route",
        )

    def tts(self, voice: str) -> BoundTtsProvider:
        """Resolve a voice string to its adapter, preserving prefix routing."""
        provider_id, provider_voice = split_voice(voice)
        adapter = self._tts_adapters.get(provider_id)
        if adapter is None:
            raise ConfigError(
                f"Provider 未就绪: {provider_id}",
                provider=provider_id,
                capability="tts",
                model="",
            )
        return BoundTtsProvider(
            adapter,
            voice=provider_voice,
            sink=self._usage_sink,
        )

    def tts_by_provider(self, provider_id: str, *, voice: str = "") -> BoundTtsProvider:
        adapter = self._tts_adapters.get(provider_id)
        if adapter is None:
            raise ConfigError(
                f"Provider 未就绪: {provider_id}",
                provider=provider_id,
                capability="tts",
                model="",
            )
        return BoundTtsProvider(adapter, voice=voice, sink=self._usage_sink)

    def asr(self, provider_id: str = "openai") -> BoundAsrProvider:
        adapter = self._asr_adapters.get(provider_id)
        if adapter is None:
            raise ConfigError(
                f"Provider 未就绪: {provider_id}",
                provider=provider_id,
                capability="asr",
            )
        return BoundAsrProvider(adapter, sink=self._usage_sink)

    # ── readiness probes ────────────────────────────────────────────────
    def _section(self, *path: str) -> Mapping[str, Any]:
        value: Any = self._config
        for key in path:
            if not isinstance(value, Mapping):
                return {}
            value = value.get(key)
        return value if isinstance(value, Mapping) else {}

    def _which(self, name: str) -> str:
        probe = self._probes.get("which") or shutil.which
        try:
            return str(probe(name) or "")
        except Exception:
            # pragma: no cover - probe failures stay non-fatal
            return ""

    def _find_spec(self, name: str) -> Any:
        probe = self._probes.get("find_spec") or importlib.util.find_spec
        try:
            return probe(name)
        except Exception:
            # pragma: no cover - probe failures stay non-fatal
            return None

    def _path_is_file(self, path: Any) -> bool:
        probe = self._probes.get("path_is_file") or self._probes.get("path_exists")
        if callable(probe):
            try:
                return bool(probe(path))
            except Exception:
                # pragma: no cover
                return False
        try:
            return Path(path).is_file()
        except (OSError, TypeError):
            return False

    def _path_is_dir(self, path: Any) -> bool:
        probe = self._probes.get("path_is_dir")
        if callable(probe):
            try:
                return bool(probe(path))
            except Exception:
                # pragma: no cover
                return False
        try:
            return Path(path).is_dir()
        except (OSError, TypeError):
            return False

    def _home_dir(self) -> Path:
        return Path(self._probes.get("home_dir") or Path.home())

    def _source_dir(self) -> Path:
        return Path(self._probes.get("source_dir") or Path.cwd())

    def _codex_home(self) -> Path:
        configured = str(self._section("integrations", "codex").get("home") or "")
        return Path(configured).expanduser() if configured else self._home_dir() / ".codex"

    def _codex_script(self) -> str:
        probe = self._probes.get("codex_script")
        if callable(probe):
            try:
                return str(probe() or "")
            except Exception:
                # pragma: no cover
                return ""
        if probe:
            return str(probe)
        candidate = (
            self._source_dir().parent
            / "Connor-Codex"
            / "node_modules"
            / "@openai"
            / "codex"
            / "bin"
            / "codex.js"
        )
        return str(candidate) if self._path_is_file(candidate) else ""

    def _acp_binary(self) -> str:
        probe = self._probes.get("acp_binary")
        if callable(probe):
            try:
                return str(probe() or "")
            except Exception:
                # pragma: no cover
                return ""
        if probe:
            return str(probe)
        for name in ("agy", "agy.exe"):
            found = self._which(name)
            if found:
                return found
        local = os.environ.get("LOCALAPPDATA")
        candidate = Path(local) / "agy" / "bin" / "agy.exe" if local else None
        return str(candidate) if candidate and self._path_is_file(candidate) else ""

    def _acp_permissions_ok(self) -> bool:
        probe = self._probes.get("acp_permissions")
        if callable(probe):
            try:
                return bool(probe())
            except Exception:
                # pragma: no cover
                return False
        configured = self._probes.get("acp_settings_path")
        path = (
            Path(configured)
            if configured
            else self._home_dir() / ".gemini" / "antigravity-cli" / "settings.json"
        )
        if not self._path_is_file(path):
            return False
        try:
            settings = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return False
        permission = settings.get("permissions") if isinstance(settings, dict) else None
        denied = permission.get("deny", []) if isinstance(permission, dict) else []
        mode = settings.get("toolPermission") or "request-review" if isinstance(settings, dict) else ""
        return (
            mode in {"strict", "request-review"}
            and isinstance(denied, list)
            and all(rule in denied for rule in _AGY_CHAT_DENIALS)
        )

    @staticmethod
    def _status(
        provider: str,
        capability: str,
        *,
        enabled: bool = True,
        ready: bool = False,
        reason: str = "",
    ) -> RegistryStatus:
        return RegistryStatus(
            provider=provider,
            capability=capability,
            enabled=bool(enabled),
            ready=bool(ready) if enabled else False,
            reason="" if (ready and enabled) else (reason or "未就绪"),
        )

    def _gated_status(
        self,
        provider: str,
        capability: str,
        integration: str,
        *,
        secret_names: tuple[str, ...],
        label: str,
        enabled_path: str = "enabled",
    ) -> RegistryStatus:
        """Integration-backed provider: enabled from the switch, secret to be ready."""
        enabled = bool(self._section("integrations", integration).get(enabled_path))
        if not enabled:
            return self._status(
                provider, capability, enabled=False, ready=False, reason="未开启"
            )
        ready = any(bool(self._get_secret(name)) for name in secret_names)
        return self._status(
            provider,
            capability,
            enabled=True,
            ready=ready,
            reason="" if ready else f"缺少{label}",
        )

    def _cli_integration_status(
        self, provider: str, capability: str, integration: str
    ) -> RegistryStatus:
        """Image CLI providers: integration switch + node + Codex login dir."""
        enabled = bool(self._section("integrations", integration).get("enabled"))
        if not enabled:
            return self._status(
                provider, capability, enabled=False, ready=False, reason="未开启"
            )
        if not self._which("node"):
            return self._status(
                provider, capability, enabled=True, ready=False,
                reason="未找到本地命令：node",
            )
        if not self._path_is_dir(self._codex_home()):
            return self._status(
                provider, capability, enabled=True, ready=False,
                reason="未找到目录：Codex 登录目录",
            )
        return self._status(provider, capability, enabled=True, ready=True)

    def _gemini_status(self, capability: str) -> RegistryStatus:
        ready = bool(self._get_secret("gemini_key"))
        return self._status(
            "gemini",
            capability,
            enabled=True,
            ready=ready,
            reason="" if ready else "缺少 Gemini 密钥",
        )

    def _dependency_reason(self, group_id: str) -> str:
        """The shared dependency-group reason for an incomplete optional group."""
        group = dependency_groups.GROUPS_BY_ID[group_id]
        missing = dependency_groups.missing_modules(group, self._find_spec)
        return dependency_groups.group_reason(group, missing)

    def _vertex_status(self) -> RegistryStatus:
        # A missing google-auth group blocks Vertex before credential checks.
        dependency_reason = self._dependency_reason("google")
        if dependency_reason:
            return self._status(
                "vertex", "chat", enabled=True, ready=False,
                reason=dependency_reason,
            )
        path = str(self._section("models").get("vertex_credentials_path") or "")
        ready = bool(path) and self._path_is_file(path)
        if not path:
            reason = "未配置 Vertex 凭证路径"
        elif not ready:
            reason = "缺少 Vertex 凭证文件"
        else:
            reason = ""
        return self._status("vertex", "chat", enabled=True, ready=ready, reason=reason)

    def _custom_chat_status(self) -> RegistryStatus:
        entries = [
            info
            for info in self.catalog.iter_entries()
            if info.provider == "custom_openai"
        ]
        if not entries:
            return self._status(
                "custom_openai", "chat", enabled=False, ready=False,
                reason="未配置自定义线路",
            )
        for info in entries:
            if not bool(info.raw.get("base_url")):
                return self._status(
                    "custom_openai", "chat", enabled=True, ready=False,
                    reason="自定义线路缺少 API 地址",
                )
            route_id = str(info.route_id or info.raw.get("route_id") or "")
            key = (
                self._get_secret(f"custom_model_routes.{route_id}.api_key")
                if route_id
                else ""
            )
            if not key:
                return self._status(
                    "custom_openai", "chat", enabled=True, ready=False,
                    reason="自定义线路缺少 API Key",
                )
        return self._status("custom_openai", "chat", enabled=True, ready=True)

    def _codex_chat_status(self) -> RegistryStatus:
        if not self._codex_script():
            return self._status(
                "codex_cli", "chat", enabled=True, ready=False,
                reason="缺少 Codex CLI",
            )
        if not self._which("node"):
            return self._status(
                "codex_cli", "chat", enabled=True, ready=False,
                reason="未找到本地命令：node",
            )
        if not self._path_is_dir(self._codex_home()):
            return self._status(
                "codex_cli", "chat", enabled=True, ready=False,
                reason="未找到 Codex 登录目录",
            )
        return self._status("codex_cli", "chat", enabled=True, ready=True)

    def _acp_status(self) -> RegistryStatus:
        if not self._acp_binary():
            return self._status(
                "antigravity_acp", "chat", enabled=True, ready=False,
                reason="未找到本地命令：agy",
            )
        if not self._acp_permissions_ok():
            return self._status(
                "antigravity_acp", "chat", enabled=True, ready=False,
                reason="AGY 权限配置缺失",
            )
        return self._status("antigravity_acp", "chat", enabled=True, ready=True)

    def _openai_image_status(self) -> RegistryStatus:
        presets = [
            item
            for item in (self._section("models").get("image_presets") or [])
            if isinstance(item, Mapping)
        ]
        if not presets:
            return self._status(
                "openai_api", "image", enabled=False, ready=False,
                reason="未配置生图预设",
            )
        active_id = str(
            self._section("models").get("image_active_preset_id") or ""
        ).strip()
        active = next(
            (item for item in presets if str(item.get("id") or "") == active_id),
            presets[0],
        )
        if not bool(active.get("base_url")):
            return self._status(
                "openai_api", "image", enabled=True, ready=False,
                reason="生图预设缺少 API 地址",
            )
        preset_id = str(active.get("id") or "")
        key = (
            self._get_secret(f"image_gen_api_presets.{preset_id}.api_key")
            if preset_id
            else ""
        )
        if not key:
            return self._status(
                "openai_api", "image", enabled=True, ready=False,
                reason="生图预设缺少 API Key",
            )
        return self._status("openai_api", "image", enabled=True, ready=True)

    def _embedding_statuses(self) -> tuple[RegistryStatus, RegistryStatus]:
        gemini_key = bool(
            self._get_secret("gemini_free_key") or self._get_secret("gemini_key")
        )
        gemini = self._status(
            "gemini",
            "embedding",
            enabled=True,
            ready=gemini_key,
            reason="" if gemini_key else "缺少 Gemini 密钥",
        )
        base_url = str(
            self._section("models", "embedding").get("base_url") or ""
        ).strip()
        if not base_url:
            custom = self._status(
                "custom_openai", "embedding", enabled=False, ready=False,
                reason="未配置嵌入模型地址",
            )
        elif not self._get_secret("embedding_api_key"):
            custom = self._status(
                "custom_openai", "embedding", enabled=True, ready=False,
                reason="缺少嵌入模型 API Key",
            )
        else:
            custom = self._status(
                "custom_openai", "embedding", enabled=True, ready=True
            )
        return gemini, custom

    def _asr_status(self, provider_id: str) -> RegistryStatus:
        if provider_id == "dashscope":
            return self._gated_status(
                "dashscope",
                "asr",
                "dashscope_asr",
                secret_names=("asr_api_key",),
                label="语音转文字 API Key",
            )
        ready = bool(
            self._get_secret("asr_api_key") or self._get_secret("siliconflow_key")
        )
        return self._status(
            "openai",
            "asr",
            enabled=True,
            ready=ready,
            reason="" if ready else "缺少语音转文字 API Key",
        )

    def _tavily_status(self) -> RegistryStatus:
        if self._search_adapter is None:
            return self._status(
                "tavily", "search", enabled=True, ready=False,
                reason="缺少Tavily API Key",
            )
        ready, reason = self._search_adapter.readiness()
        return self._status(
            "tavily",
            "search",
            enabled=bool(getattr(self._search_adapter, "enabled", True)),
            ready=ready,
            reason=reason,
        )

    def asr_status(self, provider_id: str = "dashscope") -> RegistryStatus:
        """Backward-compatible single-provider ASR readiness view."""
        return self._asr_status(provider_id)

    # ── capability defaults / explicit fallback ─────────────────────────
    def default_chat_model(self) -> str:
        configured = str(
            (self._section("models").get("defaults") or {}).get("chat") or ""
        ).strip()
        if configured:
            info = self.catalog.get(configured)
            if info is not None and not info.disabled:
                return configured
        for key in self.catalog.model_keys(visible_only=True):
            return key
        return ""

    def default_for(self, capability: str) -> str:
        """Resolve one capability's default provider (chat: a model key)."""
        capability = str(capability or "").strip()
        configured = str(
            (self._section("models").get("defaults") or {}).get(capability) or ""
        ).strip()
        if capability == "chat":
            return self.default_chat_model()
        if capability == "tts":
            return configured if configured in self._tts_adapters else "siliconflow"
        if capability == "asr":
            if configured in self._asr_adapters:
                return configured
            configured_section = str(
                self._section("integrations", "asr").get("provider") or ""
            ).strip()
            return configured_section if configured_section in self._asr_adapters else "openai"
        if capability == "image":
            if configured in self._image_adapters:
                return configured
            active = str(
                self._section("models").get("image_provider") or "existing"
            ).strip()
            if active in ("codex", "flowai", "gemini"):
                return active
            return "openai_api" if self._openai_image_status().ready else "gemini"
        if capability == "embedding":
            if configured in ("gemini", "custom_openai"):
                return configured
            base_url = str(
                self._section("models", "embedding").get("base_url") or ""
            ).strip()
            return "custom_openai" if base_url else "gemini"
        if capability == "search":
            return "tavily"
        return configured

    def fallbacks_for(self, capability: str) -> tuple[str, ...]:
        # ``search`` has a single Tavily adapter, so an explicit fallback list
        # for it is intentionally a no-op; callers still use the same chain.
        value = self._section("models").get("fallbacks")
        if not isinstance(value, Mapping):
            return ()
        items = value.get(str(capability or "").strip())
        if not isinstance(items, (list, tuple)):
            return ()
        return tuple(str(item).strip() for item in items if str(item).strip())

    def fallback_chain(
        self, capability: str, *, primary: str | None = None
    ) -> tuple[str, ...]:
        """The default plus the explicit fallbacks; empty fallbacks yield one entry."""
        first = str(primary or "").strip() or self.default_for(capability)
        chain: list[str] = []
        for item in (first, *self.fallbacks_for(capability)):
            if item and item not in chain:
                chain.append(item)
        return tuple(chain)

    async def call_with_fallback(
        self,
        capability: str,
        factory: Callable[[str], Any],
        *,
        primary: str | None = None,
        label: Callable[[str], str] | None = None,
    ) -> Any:
        """Await one provider attempt, retrying only explicit fallbacks.

        Cancellation and bad requests are never replayed; other provider
        failures advance through the configured order.  The final failure names
        every attempted provider without exposing secrets.
        """
        chain = self.fallback_chain(capability, primary=primary)
        attempted: list[str] = []
        for index, name in enumerate(chain):
            attempted.append(label(name) if label is not None else name)
            try:
                return await factory(name)
            except (ProviderCancelledError, BadRequestError):
                raise
            except ProviderError as error:
                if index == len(chain) - 1:
                    raise _fallback_error(error, attempted) from None
                continue
        raise ConfigError(
            f"{capability} 没有可用 Provider",
            capability=capability,
            code="no_provider",
        )  # pragma: no cover - chain is never empty unless default_for fails

    async def stream_with_fallback(
        self,
        capability: str,
        factory: Callable[[str], AsyncIterator[Any]],
        *,
        primary: str | None = None,
        is_visible: Callable[[Any], bool] | None = None,
        label: Callable[[str], str] | None = None,
    ) -> AsyncIterator[Any]:
        """Stream one provider attempt, stopping fallback after visible output.

        Delegates to :func:`stream_fallback`; this is the single rule shared by
        ``stream_ai`` and every registry-level streaming caller.
        """
        chain = self.fallback_chain(capability, primary=primary)
        async for item in stream_fallback(
            chain, factory, is_visible=is_visible, label=label
        ):
            yield item

    async def stream_chat_with_fallback(
        self,
        request: ChatRequest,
        *,
        model_key: str | None = None,
    ) -> AsyncIterator[ChatChunk]:
        """Chat stream honoring ``models.defaults.chat`` and explicit fallbacks.

        Fallback entries are model keys when present in the catalog; a bare
        provider id is accepted as well.  Every attempt goes through its bound
        adapter so the usage sink records one entry per attempt.
        """
        primary = str(model_key or "").strip() or self.default_chat_model()

        def _factory(name: str) -> AsyncIterator[ChatChunk]:
            info = self.catalog.get(name)
            if info is not None:
                bound = self.chat(name)
                candidate_request = replace(
                    request, model=info.model, model_key=name
                )
            else:
                bound = self.chat_by_provider(name)
                candidate_request = replace(request, model="", model_key="")
            return bound.stream(candidate_request)

        def _label(name: str) -> str:
            info = self.catalog.get(name)
            return info.provider if info is not None else name

        async for chunk in self.stream_with_fallback(
            "chat",
            _factory,
            primary=primary,
            is_visible=_chat_chunk_visible,
            label=_label,
        ):
            yield chunk

    def image(self, provider_id: str) -> BoundImageProvider:
        adapter = self._image_adapters.get(provider_id)
        if adapter is None:
            raise ConfigError(
                f"生图 Provider 未就绪: {provider_id}",
                provider=provider_id,
                capability="image",
            )
        return BoundImageProvider(adapter, sink=self._usage_sink)

    def image_capabilities(self, provider_id: str) -> ImageCapabilities:
        adapter = self._image_adapters.get(provider_id)
        if adapter is None:
            raise ConfigError(
                f"生图 Provider 未就绪: {provider_id}",
                provider=provider_id,
                capability="image",
            )
        return adapter.capabilities

    def embedding(self, provider_id: str | None = None) -> BoundEmbeddingProvider:
        """Resolve the active embedding adapter (or one explicit attempt).

        The no-argument form keeps the pre-fallback behavior: the adapter built
        from the effective embedding config.  Explicit fallback attempts name a
        provider id so each one records its own usage entry.
        """
        if provider_id:
            adapter = self._embedding_adapters.get(provider_id)
        else:
            adapter = self._embedding_adapter
        if adapter is None:
            raise ConfigError(
                "Embedding Provider 未就绪",
                provider=str(provider_id or ""),
                capability="embedding",
            )
        return BoundEmbeddingProvider(adapter, sink=self._usage_sink)

    def search(self) -> BoundSearchProvider:
        adapter = self._search_adapter
        if adapter is None:
            raise ConfigError(
                "联网搜索 Provider 未配置",
                provider="tavily",
                capability="search",
                code="not_configured",
            )
        ready, reason = adapter.readiness()
        if not ready:
            raise ConfigError(
                f"联网搜索未就绪：{reason}",
                provider=getattr(adapter, "provider_id", "tavily"),
                capability="search",
                code="not_ready",
            )
        return BoundSearchProvider(adapter, sink=self._usage_sink)

    def statuses(self) -> tuple[RegistryStatus, ...]:
        """The single readiness source: one entry per provider/capability.

        Integration-backed providers reuse the integration registry's
        ``enabled -> 未开启`` and missing-requirement semantics; core providers
        probe their own key/credential/binary/module/path requirements.  Every
        reason is Chinese, explainable and secret-free.
        """
        silicon_ready = bool(self._get_secret("siliconflow_key"))
        # Edge TTS readiness follows the voice dependency group; other voice
        # modules (sounddevice, webrtcvad, numpy) belong to the same group.
        edge_reason = self._dependency_reason("voice")
        edge_ready = not edge_reason

        elevenlabs_section = self._section("integrations", "elevenlabs")
        elevenlabs_enabled = bool(
            elevenlabs_section.get("enabled", False)
            or elevenlabs_section.get("expressive_voice_enabled", False)
        )
        elevenlabs_ready = elevenlabs_enabled and bool(
            self._get_secret("elevenlabs_tts_key")
        )
        embedding_gemini, embedding_custom = self._embedding_statuses()

        return (
            # chat
            self._gemini_status("chat"),
            self._vertex_status(),
            self._custom_chat_status(),
            self._codex_chat_status(),
            self._acp_status(),
            # tts
            self._status(
                "siliconflow",
                "tts",
                enabled=True,
                ready=silicon_ready,
                reason="" if silicon_ready else "缺少硅基流动 API Key",
            ),
            self._status(
                "edge",
                "tts",
                enabled=True,
                ready=edge_ready,
                reason=edge_reason,
            ),
            self._gated_status(
                "minimax",
                "tts",
                "minimax_tts",
                secret_names=("minimax_tts_key",),
                label="MiniMax API Key",
            ),
            self._status(
                "elevenlabs",
                "tts",
                enabled=elevenlabs_enabled,
                ready=elevenlabs_ready,
                reason=(
                    "未开启"
                    if not elevenlabs_enabled
                    else ("" if elevenlabs_ready else "缺少ElevenLabs API Key")
                ),
            ),
            # asr
            self._asr_status("openai"),
            self._asr_status("dashscope"),
            # image
            self._gemini_status("image"),
            self._openai_image_status(),
            self._cli_integration_status("codex", "image", "codex_image"),
            self._cli_integration_status("flowai", "image", "flowwall_image"),
            # embedding
            embedding_gemini,
            embedding_custom,
            # search
            self._tavily_status(),
        )

    def integration_statuses(self) -> dict[str, RegistryStatus]:
        """The six-capability integration ids backed by registry semantics.

        Out-of-scope integrations stay in ``integration_registry``; callers
        overlay this mapping on top of it.
        """
        return {
            "dashscope_asr": self._asr_status("dashscope"),
            "minimax_tts": self._gated_status(
                "minimax",
                "tts",
                "minimax_tts",
                secret_names=("minimax_tts_key",),
                label="MiniMax API Key",
            ),
            "elevenlabs": self._gated_status(
                "elevenlabs",
                "tts",
                "elevenlabs",
                secret_names=("elevenlabs_tts_key",),
                label="ElevenLabs API Key",
            ),
            "expressive_voice": self._gated_status(
                "elevenlabs",
                "tts",
                "elevenlabs",
                secret_names=("elevenlabs_tts_key",),
                label="ElevenLabs API Key",
                enabled_path="expressive_voice_enabled",
            ),
            "codex_image": self._cli_integration_status(
                "codex", "image", "codex_image"
            ),
            "flowwall_image": self._cli_integration_status(
                "flowai", "image", "flowwall_image"
            ),
            "tavily": self._tavily_status(),
        }


def _cli_transport(transports: Mapping[str, Any], provider: str) -> CliTransport:
    factory = transports.get("cli")
    if isinstance(factory, Mapping):
        factory = factory.get(provider, factory.get("default"))
    if isinstance(factory, CliTransport):
        return factory
    return CliTransport(factory)


def _http_client(
    transports: Mapping[str, Any] | None,
    *,
    client: httpx.AsyncClient | None = None,
) -> HttpJsonClient:
    options = dict(transports or {})
    return HttpJsonClient(
        transport=options.get("http"),
        timeout=float(options.get("timeout", 300.0)),
        max_retries=int(options.get("max_retries", 2)),
        backoff_base=float(options.get("backoff_base", 0.25)),
        backoff_max=float(options.get("backoff_max", 2.0)),
        sleep=options.get("sleep"),
        client=client,
        proxy=options.get("proxy"),
        on_stream=options.get("on_stream"),
    )


def _build_embedding_adapters(
    config: Mapping[str, Any],
    get_secret: Callable[[str], str],
    http: HttpJsonClient,
) -> dict[str, EmbeddingProvider]:
    """Build both embedding adapters so explicit fallback can name either.

    The active adapter keeps the legacy key resolution.  The inactive adapter
    is only reachable through ``models.fallbacks.embedding``; it resolves its
    own provider secret, falling back to the effective key when the runtime
    supplied a single resolved key (contract tests and legacy callers).
    """
    model = str(config.get("model") or "").strip()
    explicit = str(config.get("api_key") or "").strip()
    use_openai = bool(config.get("use_openai"))
    gemini_key = (
        str(get_secret("gemini_free_key") or get_secret("gemini_key") or "").strip()
        or ("" if use_openai else explicit)
    )
    custom_key = (
        str(get_secret("embedding_api_key") or "").strip()
        or (explicit if use_openai else "")
    )
    return {
        "gemini": GeminiEmbeddingProvider(gemini_key, model=model, http=http),
        "custom_openai": OpenAIEmbeddingProvider(
            custom_key,
            base_url=str(config.get("base_url") or "").strip(),
            model=model,
            http=http,
        ),
    }


def _build_embedding_adapter(
    config: Mapping[str, Any],
    get_secret: Callable[[str], str],
    http: HttpJsonClient,
) -> EmbeddingProvider:
    adapters = _build_embedding_adapters(config, get_secret, http)
    return adapters["custom_openai" if bool(config.get("use_openai")) else "gemini"]


def build_registry(
    config_snapshot: Mapping[str, Any],
    get_secret: Callable[[str], str],
    *,
    models: Mapping[str, Mapping[str, Any]] | None = None,
    transports: Mapping[str, Any] | Any | None = None,
    probes: Mapping[str, Any] | None = None,
    catalog: ModelCatalog | None = None,
    generation: str = "0",
    usage_sink: UsageSink | None = None,
    embedding: Mapping[str, Any] | None = None,
    embedding_client: httpx.AsyncClient | None = None,
    data_dir: str | Path | None = None,
    source_dir: str | Path | None = None,
    home_dir: str | Path | None = None,
) -> ProviderRegistry:
    """Single composition seam used by every provider contract test.

    ``transports`` accepts either an ``httpx`` transport directly or a mapping
    with ``http`` (an ``httpx.AsyncBaseTransport``, e.g. ``MockTransport``),
    ``max_retries``, ``timeout``, ``backoff_base``, ``backoff_max`` and
    ``sleep``.  ``probes`` is accepted for capabilities that need local
    binary/module/path checks; Gemini chat only needs the secret getter.

    ``embedding`` is the effective embedding config (``base_url``, ``api_key``,
    ``model``, ``use_openai``) resolved by the business layer.  Passing an
    ``embedding_client`` lets the runtime share one HTTP client across calls;
    the caller owns and closes it.  Its ``generation`` fingerprint is supplied
    by the business layer so changed credentials yield a fresh adapter.
    """
    if transports is not None and not isinstance(transports, Mapping):
        transports = {"http": transports}
    options = dict(transports or {})
    http = _http_client(options)
    embedding_http = _http_client(options, client=embedding_client)
    # Runtime callers pass the complete, already-filtered catalog. The
    # built-in Gemini mirror is only a standalone convenience; merging it here
    # would resurrect models the operator deliberately hid.
    resolved_catalog = catalog or ModelCatalog(
        models, include_builtins=models is None
    )
    probe_options = dict(probes or {})
    # Directory roots feed the cheap readiness probes (Codex login dir, ACP
    # settings, integration paths); explicit ``probes`` values still win.
    for name, value in (
        ("data_dir", data_dir),
        ("source_dir", source_dir),
        ("home_dir", home_dir),
    ):
        if value is not None:
            probe_options.setdefault(name, str(value))
    models_config = dict(config_snapshot.get("models") or {})
    vertex_credentials_path = str(
        models_config.get("vertex_credentials_path") or ""
    )
    adapters: dict[str, ChatProvider] = {
        "gemini": GeminiChatProvider(get_secret, http=http),
        "vertex": VertexChatProvider(
            credentials_path=vertex_credentials_path,
            http=http,
            token_provider=probe_options.get("vertex_token_provider"),
            endpoint_provider=probe_options.get("vertex_endpoint_provider"),
        ),
        "custom_openai": OpenAICompatibleChatProvider(
            get_secret,
            routes=models,
            http=http,
        ),
        "codex_cli": CodexChatProvider(
            _cli_transport(options, "codex_cli"),
            **dict(options.get("codex") or {}),
        ),
        "antigravity_acp": AcpChatProvider(
            _cli_transport(options, "antigravity_acp"),
            **dict(options.get("acp") or {}),
        ),
    }
    # The sentinel Codex profile needs its own workspace/lifecycle (temporary
    # workspace, tool-free command, background scheduling).  It is still a
    # regular Codex chat adapter; only its injected options differ.
    sentinel_codex_options = {"temp_workspace": True}
    sentinel_codex_options.update(dict(options.get("codex_sentinel") or {}))
    sentinel_adapters: dict[str, ChatProvider] = {
        "codex": CodexChatProvider(
            _cli_transport(options, "codex_sentinel"),
            **sentinel_codex_options,
        ),
    }
    asr_adapters: dict[str, AsrProvider] = {
        "openai": OpenAIAsrProvider(http=http),
        "dashscope": DashScopeAsrProvider(ws_factory=options.get("ws")),
    }

    def _snapshot_enabled(name: str) -> bool:
        integrations = (
            config_snapshot.get("integrations")
            if isinstance(config_snapshot, Mapping)
            else None
        )
        section = (
            integrations.get(name) if isinstance(integrations, Mapping) else None
        )
        return bool(section.get("enabled", False)) if isinstance(section, Mapping) else False

    codex_image_options = {"integration_enabled": _snapshot_enabled}
    codex_image_options.update(dict(options.get("codex_image") or {}))
    flowai_image_options = {"integration_enabled": _snapshot_enabled}
    flowai_image_options.update(dict(options.get("flowai_image") or {}))
    image_adapters: dict[str, ImageProvider] = {
        "gemini": GeminiImageProvider(get_secret, http=http),
        "openai_api": OpenAIImageProvider(http=http),
        "codex": CodexImageProvider(
            _cli_transport(options, "codex_image"), **codex_image_options
        ),
        "flowai": FlowAIImageProvider(
            _cli_transport(options, "flowai_image"), **flowai_image_options
        ),
    }
    embedding_adapters = (
        _build_embedding_adapters(embedding, get_secret, embedding_http)
        if embedding is not None
        else {}
    )
    embedding_adapter = (
        embedding_adapters[
            "custom_openai" if bool(embedding.get("use_openai")) else "gemini"
        ]
        if embedding is not None
        else None
    )
    sleep = options.get("sleep")
    tts_adapters: dict[str, TtsProvider] = {
        "siliconflow": SiliconFlowTtsProvider(get_secret, http=http, sleep=sleep),
        "edge": EdgeTtsProvider(
            communicate_factory=options.get("edge_communicate"),
            timeout=float(options.get("edge_timeout", 45.0)),
        ),
        "minimax": MinimaxTtsProvider(
            get_secret,
            http=http,
            snapshot=config_snapshot,
            sleep=sleep,
        ),
        "elevenlabs": ElevenLabsTtsProvider(
            get_secret,
            http=http,
            snapshot=config_snapshot,
        ),
    }
    integrations = config_snapshot.get("integrations") if isinstance(config_snapshot, Mapping) else None
    tavily_config = integrations.get("tavily") if isinstance(integrations, Mapping) else None
    # The legacy code default for this integration is on (``default=True``).
    tavily_enabled = (
        bool(tavily_config.get("enabled", True))
        if isinstance(tavily_config, Mapping)
        else True
    )
    search_adapter = TavilySearchProvider(
        get_secret, enabled=tavily_enabled, http=http
    )
    return ProviderRegistry(
        catalog=resolved_catalog,
        get_secret=get_secret,
        adapters=adapters,
        asr_adapters=asr_adapters,
        tts_adapters=tts_adapters,
        image_adapters=image_adapters,
        config_snapshot=config_snapshot,
        probes=probes,
        generation=str(generation),
        usage_sink=usage_sink,
        embedding_adapter=embedding_adapter,
        embedding_adapters=embedding_adapters,
        search_adapter=search_adapter,
        sentinel_adapters=sentinel_adapters,
    )
