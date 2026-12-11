import json
import unittest
from unittest.mock import patch

import httpx

import web_search
from web_search import (
    WEB_EXTRACT_CMD_PATTERN,
    WEB_SEARCH_CMD_PATTERN,
    clean_web_command_text,
    format_tavily_context,
)


async def _no_sleep_async(*_args, **_kwargs) -> None:
    return None


def _mock_registry(handler, *, secret="TAVILY-KEY-0123456789", sink=None):
    from providers import build_registry
    from providers.usage import CollectingUsageSink

    return build_registry(
        {"integrations": {"tavily": {"enabled": True}}},
        lambda name: secret if name == "tavily_api_key" else "",
        transports={
            "http": httpx.MockTransport(handler),
            "max_retries": 0,
            "sleep": _no_sleep_async,
        },
        usage_sink=sink or CollectingUsageSink(),
    )


class WebSearchCommandTests(unittest.TestCase):
    def test_clean_web_commands_removes_search_and_extract_tags(self):
        text = "我去查一下[WEB_SEARCH: Tavily API pricing][WEB_EXTRACT:https://example.com/a]等我。"

        self.assertEqual(clean_web_command_text(text), "我去查一下等我。")

    def test_command_patterns_accept_full_width_colons(self):
        self.assertEqual(WEB_SEARCH_CMD_PATTERN.findall("[WEB_SEARCH：OpenAI news]"), ["OpenAI news"])
        self.assertEqual(WEB_EXTRACT_CMD_PATTERN.findall("[WEB_EXTRACT：https://example.com]"), ["https://example.com"])


class TavilyContextFormattingTests(unittest.TestCase):
    def test_format_search_context_keeps_clean_short_sources(self):
        payload = {
            "query": "OpenAI web search",
            "answer": "A short answer from Tavily should be included when present.",
            "results": [
                {
                    "title": "OpenAI Web Search",
                    "url": "https://developers.openai.com/api/docs/guides/tools-web-search",
                    "content": "Useful summary " * 80,
                    "raw_content": "raw page content should not be included",
                    "published_date": "2026-07-01",
                    "score": 0.92,
                }
            ],
        }

        text = format_tavily_context(payload, kind="search", max_chars_per_item=180)

        self.assertIn("【联网搜索结果】", text)
        self.assertIn("查询：OpenAI web search", text)
        self.assertIn("1. OpenAI Web Search", text)
        self.assertIn("https://developers.openai.com/api/docs/guides/tools-web-search", text)
        self.assertIn("发布时间：2026-07-01", text)
        self.assertNotIn("raw page content", text)
        self.assertLess(len(text), 900)


class WebSearchDelegationTests(unittest.IsolatedAsyncioTestCase):
    async def test_tavily_search_delegates_to_registry_with_identical_payload(self):
        payload = {
            "query": "OpenAI news",
            "results": [
                {"title": "OpenAI", "url": "https://openai.com", "content": "AI"}
            ],
            "usage": {"credits": 1},
        }
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=payload)

        from providers.usage import CollectingUsageSink

        sink = CollectingUsageSink()
        registry = _mock_registry(handler, sink=sink)
        with patch.object(web_search, "_runtime_registry", return_value=registry):
            data = await web_search.tavily_search("OpenAI news", max_results=4)

        self.assertEqual(data, payload)
        self.assertEqual(len(seen), 1)
        self.assertEqual(
            json.loads(seen[0].content),
            {
                "query": "OpenAI news",
                "search_depth": "basic",
                "max_results": 4,
                "include_answer": False,
                "include_raw_content": False,
                "include_images": False,
                "include_usage": True,
            },
        )
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].capability, "search")

    async def test_tavily_extract_delegates_and_keeps_payload_shape(self):
        payload = {
            "results": [
                {"url": "https://example.com", "raw_content": "body"}
            ],
            "failed_results": [],
            "usage": {"credits": 1},
        }
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=payload)

        registry = _mock_registry(handler)
        with patch.object(web_search, "_runtime_registry", return_value=registry):
            data = await web_search.tavily_extract(
                "https://example.com", query="summary", timeout=20
            )

        self.assertEqual(data, payload)
        sent = json.loads(seen[0].content)
        self.assertEqual(sent["urls"], ["https://example.com"])
        self.assertEqual(sent["query"], "summary")
        self.assertEqual(sent["chunks_per_source"], 3)
        self.assertEqual(sent["timeout"], 20.0)

    async def test_missing_key_raises_the_compatibility_exception(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("missing key must not reach the transport")

        from providers import ConfigError

        registry = _mock_registry(handler, secret="")
        with patch.object(web_search, "_runtime_registry", return_value=registry):
            with self.assertRaises(ConfigError) as caught:
                await web_search.tavily_search("q")

        self.assertIsInstance(caught.exception, web_search.TavilyError)
        self.assertNotIn("TAVILY-KEY", str(caught.exception))

    async def test_run_web_commands_still_formats_through_the_delegate(self):
        payload = {
            "query": "q",
            "results": [{"title": "T", "url": "https://e.com", "content": "body"}],
        }

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=payload)

        registry = _mock_registry(handler)
        with patch.object(web_search, "_runtime_registry", return_value=registry):
            contexts = await web_search.run_web_commands(["q"], [])

        self.assertEqual(len(contexts), 1)
        self.assertIn("【联网搜索结果】", contexts[0])
        self.assertIn("内容：body", contexts[0])


if __name__ == "__main__":
    unittest.main()
