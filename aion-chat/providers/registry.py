"""Provider registry and the single composition seam ``build_registry``.

The registry is built from a read-only config snapshot, a ``get_secret``
callable, injectable transports and cheap probes.  It deliberately never
imports the root ``config`` module; runtime composition passes a snapshot in.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace
from typing import Any, AsyncIterator, Callable, Mapping

from .catalog import ModelCatalog
from .chat.contracts import ChatChunk, ChatProvider, ChatRequest, UsageChunk
from .chat.gemini import GeminiChatProvider
from .errors import CancelledError as ProviderCancelledError
from .errors import ConfigError, ProviderError
from .http import HttpJsonClient
from .image.contracts import (
    ImageCapabilities,
    ImageProvider,
    ImageRequest,
    ImageResult,
    ProgressCallback,
)
from .image.gemini import GeminiImageProvider
from .image.openai_api import OpenAIImageProvider
from .search.base import SearchProvider
from .search.tavily import TavilySearchProvider
from .search.types import ExtractResult, SearchResult
from .usage import NullUsageSink, UsageRecord, UsageSink

__all__ = [
    "ProviderRegistry",
    "RegistryStatus",
    "BoundImageProvider",
    "BoundSearchProvider",
    "build_registry",
]


@dataclass(frozen=True)
class RegistryStatus:
    provider: str
    capability: str
    enabled: bool
    ready: bool
    reason: str = ""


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

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        if not request.model or (
            request.thinking_level is None and self._thinking_level is not None
        ):
            request = replace(
                request,
                model=request.model or self._model,
                thinking_level=(
                    request.thinking_level
                    if request.thinking_level is not None
                    else self._thinking_level
                ),
            )
        started_at = time.time()
        outcome = "success"
        error: BaseException | None = None
        usage: UsageChunk | None = None
        model = request.model or self._model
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
                    prompt_tokens=usage.prompt_tokens if usage else 0,
                    completion_tokens=usage.completion_tokens if usage else 0,
                    total_tokens=usage.total_tokens if usage else 0,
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
            metadata = dict(request.metadata)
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
        image_adapters: Mapping[str, ImageProvider] | None = None,
        config_snapshot: Mapping[str, Any] | None = None,
        probes: Mapping[str, Any] | None = None,
        generation: str = "0",
        usage_sink: UsageSink | None = None,
        search_adapter: SearchProvider | None = None,
    ) -> None:
        self.catalog = catalog
        self.generation = generation
        self._get_secret = get_secret
        self._adapters = dict(adapters)
        self._image_adapters = dict(image_adapters or {})
        self._config = dict(config_snapshot or {})
        self._probes = dict(probes or {})
        self._usage_sink = usage_sink or NullUsageSink()
        self._search_adapter = search_adapter

    def chat(self, model_key: str) -> BoundChatProvider:
        info = self.catalog.resolve(model_key)
        adapter = self._adapters.get(info.provider)
        if adapter is None:
            raise ConfigError(
                f"Provider 未就绪: {info.provider}",
                provider=info.provider,
                capability="chat",
                model=info.model,
            )
        return BoundChatProvider(
            adapter,
            model=info.model,
            model_key=model_key,
            sink=self._usage_sink,
            thinking_level=info.thinking_level,
        )

    def chat_by_provider(
        self, provider_id: str, *, model: str = "", model_key: str = ""
    ) -> BoundChatProvider:
        adapter = self._adapters.get(provider_id)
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
        statuses.append(
            RegistryStatus(
                provider="gemini",
                capability="chat",
                enabled=True,
                ready=gemini_ready,
                reason="" if gemini_ready else "缺少 Gemini 密钥",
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


def _http_client(transports: Mapping[str, Any] | None) -> HttpJsonClient:
    options = dict(transports or {})
    return HttpJsonClient(
        transport=options.get("http"),
        timeout=float(options.get("timeout", 300.0)),
        max_retries=int(options.get("max_retries", 2)),
        backoff_base=float(options.get("backoff_base", 0.25)),
        backoff_max=float(options.get("backoff_max", 2.0)),
        sleep=options.get("sleep"),
    )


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
) -> ProviderRegistry:
    """Single composition seam used by every provider contract test.

    ``transports`` accepts either an ``httpx`` transport directly or a mapping
    with ``http`` (an ``httpx.AsyncBaseTransport``, e.g. ``MockTransport``),
    ``max_retries``, ``timeout``, ``backoff_base``, ``backoff_max`` and
    ``sleep``.  ``probes`` is accepted for capabilities that need local
    binary/module/path checks; Gemini chat only needs the secret getter.
    """
    if transports is not None and not isinstance(transports, Mapping):
        transports = {"http": transports}
    http = _http_client(transports)
    resolved_catalog = catalog or ModelCatalog(models)
    adapters: dict[str, ChatProvider] = {
        "gemini": GeminiChatProvider(get_secret, http=http),
    }
    image_adapters: dict[str, ImageProvider] = {
        "gemini": GeminiImageProvider(get_secret, http=http),
        "openai_api": OpenAIImageProvider(http=http),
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
        image_adapters=image_adapters,
        config_snapshot=config_snapshot,
        probes=probes,
        generation=str(generation),
        usage_sink=usage_sink,
        search_adapter=search_adapter,
    )
