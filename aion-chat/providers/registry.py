"""Provider registry and the single composition seam ``build_registry``.

The registry is built from a read-only config snapshot, a ``get_secret``
callable, injectable transports and cheap probes.  It deliberately never
imports the root ``config`` module; runtime composition passes a snapshot in.
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field, replace
from typing import Any, AsyncIterator, Callable, Mapping

import httpx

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

    def asr_status(self, provider_id: str = "dashscope") -> RegistryStatus:
        """Readiness mirroring ``integration_registry`` semantics.

        DashScope is gated by ``integrations.dashscope_asr.enabled`` and needs
        ``asr_api_key``; the disabled reason and missing-secret reason match
        the integration registry exactly.
        """
        integrations = self._config.get("integrations") or {}
        if provider_id == "dashscope":
            enabled = bool((integrations.get("dashscope_asr") or {}).get("enabled"))
            if not enabled:
                return RegistryStatus(
                    provider=provider_id,
                    capability="asr",
                    enabled=False,
                    ready=False,
                    reason="未开启",
                )
            ready = bool(self._get_secret("asr_api_key"))
            return RegistryStatus(
                provider=provider_id,
                capability="asr",
                enabled=True,
                ready=ready,
                reason="" if ready else "缺少语音转文字 API Key",
            )
        ready = bool(
            self._get_secret("asr_api_key") or self._get_secret("siliconflow_key")
        )
        return RegistryStatus(
            provider=provider_id,
            capability="asr",
            enabled=True,
            ready=ready,
            reason="" if ready else "缺少语音转文字 API Key",
        )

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

    def embedding(self) -> BoundEmbeddingProvider:
        if self._embedding_adapter is None:
            raise ConfigError(
                "Embedding Provider 未就绪",
                provider="",
                capability="embedding",
            )
        return BoundEmbeddingProvider(self._embedding_adapter, sink=self._usage_sink)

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
        statuses = []
        gemini_ready = bool(self._get_secret("gemini_key"))

        models_config = self._config.get("models") or {}
        vertex_path = str(models_config.get("vertex_credentials_path") or "")
        path_exists = self._probes.get("path_exists", os.path.isfile)
        vertex_ready = bool(vertex_path) and bool(path_exists(vertex_path))
        if not vertex_path:
            vertex_reason = "未配置 Vertex 凭证路径"
        elif not vertex_ready:
            vertex_reason = "缺少 Vertex 凭证文件"
        else:
            vertex_reason = ""

        custom_entries = [
            info
            for info in self.catalog.iter_entries()
            if info.provider == "custom_openai"
        ]
        custom_enabled = bool(custom_entries)
        custom_ready = custom_enabled and all(
            bool(info.raw.get("base_url")) for info in custom_entries
        )
        if not custom_enabled:
            custom_reason = "未配置自定义线路"
        elif not custom_ready:
            custom_reason = "自定义线路缺少 API 地址"
        else:
            custom_reason = ""

        statuses.append(
            RegistryStatus(
                provider="gemini",
                capability="chat",
                enabled=True,
                ready=gemini_ready,
                reason="" if gemini_ready else "缺少 Gemini 密钥",
            )
        )

        def section(*path: str) -> Mapping[str, Any]:
            value: Any = self._config
            for key in path:
                if not isinstance(value, Mapping):
                    return {}
                value = value.get(key)
            return value if isinstance(value, Mapping) else {}

        silicon_ready = bool(self._get_secret("siliconflow_key"))
        statuses.append(
            RegistryStatus(
                provider="siliconflow",
                capability="tts",
                enabled=True,
                ready=silicon_ready,
                reason="" if silicon_ready else "缺少硅基流动 API Key",
            )
        )

        find_spec = self._probes.get("find_spec")
        edge_ready = True
        edge_reason = ""
        if callable(find_spec):
            try:
                edge_ready = bool(find_spec("edge_tts"))
            except Exception:  # pragma: no cover - probe failures stay non-fatal
                edge_ready = True
            if not edge_ready:
                edge_reason = "缺少 edge_tts 依赖"
        statuses.append(
            RegistryStatus(
                provider="edge",
                capability="tts",
                enabled=True,
                ready=edge_ready,
                reason=edge_reason,
            )
        )

        minimax = section("integrations", "minimax_tts")
        minimax_enabled = bool(minimax.get("enabled", False))
        minimax_ready = minimax_enabled and bool(self._get_secret("minimax_tts_key"))
        if not minimax_enabled:
            minimax_reason = "未开启"
        elif not minimax_ready:
            minimax_reason = "缺少 MiniMax API Key"
        else:
            minimax_reason = ""
        statuses.append(
            RegistryStatus(
                provider="minimax",
                capability="tts",
                enabled=minimax_enabled,
                ready=minimax_ready,
                reason=minimax_reason,
            )
        )

        elevenlabs = section("integrations", "elevenlabs")
        elevenlabs_enabled = bool(
            elevenlabs.get("enabled", False)
            or elevenlabs.get("expressive_voice_enabled", False)
        )
        elevenlabs_ready = elevenlabs_enabled and bool(
            self._get_secret("elevenlabs_tts_key")
        )
        if not elevenlabs_enabled:
            elevenlabs_reason = "未开启"
        elif not elevenlabs_ready:
            elevenlabs_reason = "缺少 ElevenLabs API Key"
        else:
            elevenlabs_reason = ""
        statuses.append(
            RegistryStatus(
                provider="elevenlabs",
                capability="tts",
                enabled=elevenlabs_enabled,
                ready=elevenlabs_ready,
                reason=elevenlabs_reason,
            )
        )

        statuses.append(
            RegistryStatus(
                provider="vertex",
                capability="chat",
                enabled=True,
                ready=vertex_ready,
                reason=vertex_reason,
            )
        )
        statuses.append(
            RegistryStatus(
                provider="custom_openai",
                capability="chat",
                enabled=custom_enabled,
                ready=custom_ready,
                reason=custom_reason,
            )
        )
        if self._search_adapter is not None:
            ready, reason = self._search_adapter.readiness()
            statuses.append(
                RegistryStatus(
                    provider=getattr(self._search_adapter, "provider_id", "tavily"),
                    capability="search",
                    enabled=bool(getattr(self._search_adapter, "enabled", True)),
                    ready=ready,
                    reason=reason,
                )
            )
        return tuple(statuses)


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
    )


def _embedding_secret(
    config: Mapping[str, Any], get_secret: Callable[[str], str]
) -> str:
    """Resolve the effective embedding key, preferring an explicit config value.

    Runtime composition passes the key resolved by ``config.get_embedding_config``.
    The secret-getter fallbacks let contract tests and future callers omit it.
    """
    explicit = str(config.get("api_key") or "").strip()
    if explicit:
        return explicit
    if bool(config.get("use_openai")):
        return str(get_secret("embedding_api_key") or "").strip()
    return str(get_secret("gemini_free_key") or get_secret("gemini_key") or "").strip()


def _build_embedding_adapter(
    config: Mapping[str, Any],
    get_secret: Callable[[str], str],
    http: HttpJsonClient,
) -> EmbeddingProvider:
    key = _embedding_secret(config, get_secret)
    model = str(config.get("model") or "").strip()
    if bool(config.get("use_openai")):
        return OpenAIEmbeddingProvider(
            key,
            base_url=str(config.get("base_url") or "").strip(),
            model=model,
            http=http,
        )
    # Legacy Gemini embeddings ignored ``base_url``; only the custom
    # OpenAI-compatible branch is URL-configurable.
    return GeminiEmbeddingProvider(key, model=model, http=http)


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
    resolved_catalog = catalog or ModelCatalog(models)
    probe_options = dict(probes or {})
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
    embedding_adapter = (
        _build_embedding_adapter(embedding, get_secret, embedding_http)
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
        search_adapter=search_adapter,
        sentinel_adapters=sentinel_adapters,
    )
