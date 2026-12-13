"""P3-T8 contract tests: the unified Search provider and Tavily adapter.

Everything runs offline through the single ``build_registry`` seam with an
``httpx.MockTransport`` and a collecting ``UsageSink``.  The tests assert the
request payloads, the raw upstream payload (so the existing formatting code
keeps working byte-for-byte), normalized errors and one usage record per call.
"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers import (
    AuthError,
    BadRequestError,
    CancelledError as ProviderCancelledError,
    ConfigError,
    RateLimitError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    build_registry,
)
from providers.usage import CollectingUsageSink
from web_search import format_tavily_context

TAVILY_SECRET = "TAVILY_SECRET_KEY_XYZ789"
SEARCH_URL = "https://api.tavily.com/search"
EXTRACT_URL = "https://api.tavily.com/extract"

SEARCH_PAYLOAD = {
    "query": "OpenAI news",
    "results": [
        {
            "title": "OpenAI",
            "url": "https://openai.com/news",
            "content": "Latest AI news",
            "score": 0.91,
            "published_date": "2026-12-01",
        }
    ],
    "response_time": 0.42,
    "usage": {"credits": 2},
    "request_id": "req-search-1",
    "failed_results": [],
}

EXTRACT_PAYLOAD = {
    "results": [
        {
            "url": "https://example.com/article",
            "raw_content": "# Article\n\nBody text.",
        }
    ],
    "failed_results": [],
    "response_time": 0.31,
    "usage": {"credits": 1},
    "request_id": "req-extract-1",
}


async def _no_sleep_async(*_args, **_kwargs) -> None:
    return None


def _registry(handler, sink, *, secret=TAVILY_SECRET, enabled=True, snapshot=None):
    if snapshot is None:
        snapshot = {"integrations": {"tavily": {"enabled": enabled}}}
    return build_registry(
        snapshot,
        lambda name: secret if name == "tavily_api_key" else "",
        transports={
            "http": httpx.MockTransport(handler),
            "max_retries": 0,
            "sleep": _no_sleep_async,
        },
        usage_sink=sink,
    )


class SearchProviderContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_success_sends_exact_payload_and_returns_raw_response(self):
        seen: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=SEARCH_PAYLOAD)

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)

        result = await registry.search().search("OpenAI news", max_results=5)

        self.assertEqual(result.raw, SEARCH_PAYLOAD)
        self.assertEqual([item.url for item in result.items], ["https://openai.com/news"])
        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(str(request.url), SEARCH_URL)
        self.assertEqual(request.headers["authorization"], f"Bearer {TAVILY_SECRET}")
        self.assertEqual(
            json.loads(request.content),
            {
                "query": "OpenAI news",
                "search_depth": "basic",
                "max_results": 5,
                "include_answer": False,
                "include_raw_content": False,
                "include_images": False,
                "include_usage": True,
            },
        )

        self.assertEqual(len(sink.records), 1)
        record = sink.records[0]
        self.assertEqual(record.capability, "search")
        self.assertEqual(record.provider, "tavily")
        self.assertEqual(record.outcome, "success")

    async def test_extract_success_sends_exact_payload_with_query_and_chunks(self):
        seen: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=EXTRACT_PAYLOAD)

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)

        result = await registry.search().extract(
            "https://example.com/article", query="summary", timeout=45
        )

        self.assertEqual(result.raw, EXTRACT_PAYLOAD)
        self.assertEqual([item.url for item in result.items], ["https://example.com/article"])
        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(str(request.url), EXTRACT_URL)
        self.assertEqual(request.headers["authorization"], f"Bearer {TAVILY_SECRET}")
        # ``timeout`` is clamped into the payload; the HTTP timeout is +5s.
        self.assertEqual(
            json.loads(request.content),
            {
                "urls": ["https://example.com/article"],
                "extract_depth": "basic",
                "format": "markdown",
                "include_images": False,
                "include_usage": True,
                "timeout": 45.0,
                "query": "summary",
                "chunks_per_source": 3,
            },
        )
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "success")

    async def test_extract_omits_optional_query_and_clamps_timeout(self):
        bodies: list[dict] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json=EXTRACT_PAYLOAD)

        registry = _registry(handler, CollectingUsageSink())

        await registry.search().extract("https://example.com/article", timeout=999)
        self.assertEqual(bodies[0]["timeout"], 60.0)
        self.assertNotIn("query", bodies[0])
        self.assertNotIn("chunks_per_source", bodies[0])

    async def test_search_clamps_max_results_exactly_like_before(self):
        bodies: list[dict] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json=SEARCH_PAYLOAD)

        registry = _registry(handler, CollectingUsageSink())
        provider = registry.search()
        await provider.search("q", max_results=99)
        await provider.search("q", max_results=0)
        await provider.search("q", max_results=-3)

        self.assertEqual([body["max_results"] for body in bodies], [8, 5, 1])

    async def test_auth_failure_is_classified_and_secret_free(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={"error": {"message": f"invalid key {TAVILY_SECRET}"}},
            )

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)

        with self.assertRaises(AuthError) as caught:
            await registry.search().search("q")

        error = caught.exception
        self.assertEqual(error.category, "auth")
        self.assertEqual(error.status_code, 401)
        rendered = f"{error} {error!r} {error.detail}"
        self.assertNotIn(TAVILY_SECRET, rendered)
        self.assertNotIn("Authorization", rendered)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "error")
        self.assertEqual(sink.records[0].error_category, "auth")

        async def forbidden(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={"error": {"message": "forbidden"}})

        with self.assertRaises(AuthError) as caught:
            await _registry(forbidden, CollectingUsageSink()).search().search("q")
        self.assertEqual(caught.exception.status_code, 403)

    async def test_rate_limit_is_classified_with_retry_after(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                headers={"retry-after": "0"},
                json={"error": {"message": "slow down"}},
            )

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)

        with self.assertRaises(RateLimitError) as caught:
            await registry.search().search("q")

        self.assertEqual(caught.exception.category, "rate_limit")
        self.assertEqual(caught.exception.retry_after, 0.0)
        self.assertEqual(sink.records[0].error_category, "rate_limit")

    async def test_timeout_is_classified_as_timeout(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("upstream never answered", request=request)

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)

        with self.assertRaises(ProviderTimeoutError) as caught:
            await registry.search().search("q")

        self.assertEqual(caught.exception.category, "timeout")
        self.assertEqual(sink.records[0].outcome, "error")
        self.assertEqual(sink.records[0].error_category, "timeout")

    async def test_upstream_5xx_is_classified_as_upstream(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)

        with self.assertRaises(UpstreamError) as caught:
            await registry.search().search("q")

        self.assertEqual(caught.exception.category, "upstream")
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(sink.records[0].error_category, "upstream")

    async def test_non_json_and_non_object_responses_are_upstream_errors(self):
        async def text_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="not json")

        with self.assertRaises(UpstreamError) as caught:
            await _registry(text_handler, CollectingUsageSink()).search().search("q")
        self.assertEqual(caught.exception.category, "upstream")

        async def list_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[1, 2, 3])

        with self.assertRaises(UpstreamError):
            await _registry(list_handler, CollectingUsageSink()).search().search("q")

    async def test_cancellation_before_request_is_classified_and_recorded(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("cancelled call must not reach the transport")

        cancel_event = asyncio.Event()
        cancel_event.set()
        sink = CollectingUsageSink()
        registry = _registry(handler, sink)

        with self.assertRaises(ProviderCancelledError) as caught:
            await registry.search().search("q", cancel_event=cancel_event)

        self.assertEqual(caught.exception.category, "cancelled")
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "cancelled")

    async def test_empty_query_and_url_are_bad_requests(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("empty input must not reach the transport")

        registry = _registry(handler, CollectingUsageSink())
        with self.assertRaises(BadRequestError):
            await registry.search().search("   ")
        with self.assertRaises(BadRequestError):
            await registry.search().extract("   ")

    async def test_one_usage_record_per_call(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/search"):
                return httpx.Response(200, json=SEARCH_PAYLOAD)
            return httpx.Response(200, json=EXTRACT_PAYLOAD)

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        provider = registry.search()
        await provider.search("q")
        await provider.extract("https://example.com/article")

        self.assertEqual(len(sink.records), 2)
        self.assertEqual([r.capability for r in sink.records], ["search", "search"])


class SearchReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_secret_reports_not_ready_and_call_is_config_error(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("not-ready provider must not reach the transport")

        registry = _registry(handler, CollectingUsageSink(), secret="")
        search = [s for s in registry.statuses() if s.capability == "search"]
        self.assertEqual(len(search), 1)
        status = search[0]
        self.assertEqual(status.provider, "tavily")
        self.assertTrue(status.enabled)
        self.assertFalse(status.ready)
        self.assertEqual(status.reason, "缺少Tavily API Key")

        with self.assertRaises(ConfigError) as caught:
            registry.search()
        self.assertEqual(caught.exception.category, "config")
        self.assertNotIn(TAVILY_SECRET, str(caught.exception))

    async def test_disabled_integration_reports_not_ready_with_off_reason(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("disabled provider must not reach the transport")

        registry = _registry(handler, CollectingUsageSink(), enabled=False)
        status = [s for s in registry.statuses() if s.capability == "search"][0]
        self.assertFalse(status.enabled)
        self.assertFalse(status.ready)
        self.assertEqual(status.reason, "未开启")

        with self.assertRaises(ConfigError) as caught:
            registry.search()
        self.assertEqual(caught.exception.category, "config")


class SearchFormattingEquivalenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_payload_formats_exactly_as_before(self):
        payload = {
            "query": "OpenAI",
            "results": [
                {
                    "title": "OpenAI",
                    "url": "https://openai.com",
                    "content": "AI",
                }
            ],
            "usage": {"credits": 2},
        }

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=payload)

        registry = _registry(handler, CollectingUsageSink())
        result = await registry.search().search("OpenAI")

        expected = (
            "【联网搜索结果】\n"
            "查询：OpenAI\n"
            "\n"
            "1. OpenAI\n"
            "URL：https://openai.com\n"
            "内容：AI\n"
            "\n"
            "本次 Tavily credits：2"
        )
        self.assertEqual(format_tavily_context(result.raw, kind="search"), expected)

    async def test_extract_raw_payload_formats_with_raw_content(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=EXTRACT_PAYLOAD)

        registry = _registry(handler, CollectingUsageSink())
        result = await registry.search().extract("https://example.com/article")

        rendered = format_tavily_context(result.raw, kind="extract", max_chars_per_item=1200)
        self.assertIn("【网页读取结果】", rendered)
        self.assertIn("https://example.com/article", rendered)
        self.assertIn("# Article", rendered)
        self.assertIn("本次 Tavily credits：1", rendered)


if __name__ == "__main__":
    unittest.main()
