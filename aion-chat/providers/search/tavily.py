"""Tavily search/extract adapter.

Request payloads are byte-for-byte the ones the legacy ``web_search`` module
sent.  Only the transport and error normalization are new: every failure is a
``ProviderError`` subclass with secret-free text, and the existing business
layer keeps formatting the raw payload itself.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from ..errors import (
    BadRequestError,
    CancelledError,
    ConfigError,
    UpstreamError,
)
from ..http import HttpJsonClient
from .types import ExtractResult, SearchResult

__all__ = ["TavilySearchProvider", "TAVILY_SEARCH_URL", "TAVILY_EXTRACT_URL"]

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"


def _is_cancelled(cancel_event: Any) -> bool:
    return bool(cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)())


class TavilySearchProvider:
    provider_id = "tavily"
    capability = "search"

    def __init__(
        self,
        get_secret: Callable[[str], str],
        *,
        enabled: bool = True,
        http: HttpJsonClient | None = None,
        search_url: str = TAVILY_SEARCH_URL,
        extract_url: str = TAVILY_EXTRACT_URL,
    ) -> None:
        self._get_secret = get_secret
        self.enabled = bool(enabled)
        self._http = http or HttpJsonClient()
        self._search_url = search_url
        self._extract_url = extract_url

    def _api_key(self) -> str:
        return (self._get_secret("tavily_api_key") or "").strip()

    def readiness(self) -> tuple[bool, str]:
        if not self.enabled:
            return False, "未开启"
        if not self._api_key():
            return False, "缺少Tavily API Key"
        return True, ""

    def _ensure_ready(self) -> str:
        ready, reason = self.readiness()
        if not ready:
            raise ConfigError(
                f"Tavily 联网搜索未就绪：{reason}",
                provider=self.provider_id,
                capability=self.capability,
                code="not_ready",
            )
        return self._api_key()

    def _guard_cancel(self, cancel_event: Any) -> None:
        if _is_cancelled(cancel_event):
            raise CancelledError(
                "调用已取消", provider=self.provider_id, capability=self.capability
            )

    def _object(self, data: Any) -> Mapping[str, Any]:
        if not isinstance(data, Mapping):
            raise UpstreamError(
                "Tavily 返回了非 JSON 对象",
                provider=self.provider_id,
                capability=self.capability,
                code="invalid_response",
                retryable=False,
            )
        return data

    async def search(
        self,
        query: str,
        *,
        max_results: int = 5,
        timeout: float = 30.0,
        cancel_event: Any = None,
    ) -> SearchResult:
        query = (query or "").strip()
        if not query:
            raise BadRequestError(
                "搜索内容为空",
                provider=self.provider_id,
                capability=self.capability,
                code="empty_query",
            )
        self._guard_cancel(cancel_event)
        key = self._ensure_ready()
        payload = {
            "query": query,
            "search_depth": "basic",
            "max_results": max(1, min(8, int(max_results or 5))),
            "include_answer": False,
            "include_raw_content": False,
            "include_images": False,
            "include_usage": True,
        }
        data = await self._post(key, self._search_url, payload, timeout=timeout, cancel_event=cancel_event)
        return SearchResult.from_payload(self._object(data))

    async def extract(
        self,
        url: str,
        *,
        query: str = "",
        timeout: float = 30.0,
        cancel_event: Any = None,
    ) -> ExtractResult:
        url = (url or "").strip()
        if not url:
            raise BadRequestError(
                "网页地址为空",
                provider=self.provider_id,
                capability=self.capability,
                code="empty_url",
            )
        self._guard_cancel(cancel_event)
        key = self._ensure_ready()
        payload: dict[str, Any] = {
            "urls": [url],
            "extract_depth": "basic",
            "format": "markdown",
            "include_images": False,
            "include_usage": True,
            "timeout": min(max(timeout, 1.0), 60.0),
        }
        if query.strip():
            payload["query"] = query.strip()
            payload["chunks_per_source"] = 3
        data = await self._post(key, self._extract_url, payload, timeout=timeout + 5, cancel_event=cancel_event)
        return ExtractResult.from_payload(self._object(data))

    async def _post(
        self,
        key: str,
        url: str,
        payload: Mapping[str, Any],
        *,
        timeout: float,
        cancel_event: Any,
    ) -> Any:
        self._guard_cancel(cancel_event)
        return await self._http.post_json(
            url,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=timeout,
            cancel_event=cancel_event,
            provider=self.provider_id,
            capability=self.capability,
            secret=key,
        )
