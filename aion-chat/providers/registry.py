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
from .errors import CancelledError as ProviderCancelledError
from .errors import ConfigError, ProviderError
from .http import HttpJsonClient
from .search.base import SearchProvider
from .search.tavily import TavilySearchProvider
from .search.types import ExtractResult, SearchResult
from .usage import NullUsageSink, UsageRecord, UsageSink

__all__ = [
    "ProviderRegistry",
    "RegistryStatus",
    "SentinelRoute",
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
        config_snapshot: Mapping[str, Any] | None = None,
        probes: Mapping[str, Any] | None = None,
        generation: str = "0",
        usage_sink: UsageSink | None = None,
        search_adapter: SearchProvider | None = None,
        sentinel_adapters: Mapping[str, ChatProvider] | None = None,
    ) -> None:
        self.catalog = catalog
        self.generation = generation
        self._get_secret = get_secret
        self._adapters = dict(adapters)
        self._sentinel_adapters = dict(sentinel_adapters or {})
        self._config = dict(config_snapshot or {})
        self._probes = dict(probes or {})
        self._usage_sink = usage_sink or NullUsageSink()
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
    options = dict(transports or {})
    http = _http_client(options)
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
        config_snapshot=config_snapshot,
        probes=probes,
        generation=str(generation),
        usage_sink=usage_sink,
        search_adapter=search_adapter,
        sentinel_adapters=sentinel_adapters,
    )
