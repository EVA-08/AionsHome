"""P3-T7 contract tests: the unified embedding provider through the Registry.

Everything here is offline.  The registry is built through the single
``build_registry`` seam with an ``httpx.MockTransport`` and a collecting
``UsageSink``; no test reaches the network or the real data directory.
"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers import (
    AuthError,
    RateLimitError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    build_registry,
)
from providers.embedding.types import EmbeddingRequest
from providers.usage import CollectingUsageSink

OPENAI_KEY = "EMBED_OPENAI_SECRET_123"
GEMINI_KEY = "EMBED_GEMINI_SECRET_456"
OPENAI_CONFIG = {
    "base_url": "https://embed.test",
    "api_key": OPENAI_KEY,
    "model": "embed-large",
    "use_openai": True,
}
GEMINI_CONFIG = {
    "base_url": "",
    "api_key": GEMINI_KEY,
    "model": "gemini-embedding-001",
    "use_openai": False,
}


async def _no_sleep(*_args, **_kwargs) -> None:
    return None


def _registry(handler, sink, *, embedding=None, client=None, max_retries=0):
    return build_registry(
        {},
        lambda name: "",
        embedding=dict(OPENAI_CONFIG if embedding is None else embedding),
        embedding_client=client,
        transports={
            "http": httpx.MockTransport(handler),
            "max_retries": max_retries,
            "sleep": _no_sleep,
        },
        usage_sink=sink,
    )


class EmbeddingProviderContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_compatible_success_maps_request_and_response(self):
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2], "index": 0}]})

        sink = CollectingUsageSink()
        bound = _registry(handler, sink).embedding()
        result = await bound.embed(EmbeddingRequest(texts=("你好",), timeout=5))

        self.assertEqual(result.vectors, [[0.1, 0.2]])
        self.assertEqual(len(seen), 1)
        self.assertEqual(str(seen[0].url), "https://embed.test/v1/embeddings")
        self.assertEqual(seen[0].headers["authorization"], f"Bearer {OPENAI_KEY}")
        self.assertEqual(json.loads(seen[0].content), {"model": "embed-large", "input": "你好"})

        self.assertEqual(len(sink.records), 1)
        record = sink.records[0]
        self.assertEqual(record.capability, "embedding")
        self.assertEqual(record.provider, "custom_openai")
        self.assertEqual(record.model, "embed-large")
        self.assertEqual(record.outcome, "success")
        self.assertIsNone(record.error_category)

    async def test_gemini_native_single_text_uses_embed_content(self):
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"embedding": {"values": [0.5]}})

        sink = CollectingUsageSink()
        bound = _registry(handler, sink, embedding=GEMINI_CONFIG).embedding()
        result = await bound.embed(EmbeddingRequest(texts=("hello",)))

        self.assertEqual(result.vectors, [[0.5]])
        self.assertEqual(seen[0].url.path, "/v1beta/models/gemini-embedding-001:embedContent")
        self.assertEqual(seen[0].url.params["key"], GEMINI_KEY)
        self.assertNotIn("authorization", seen[0].headers)
        self.assertEqual(json.loads(seen[0].content), {"content": {"parts": [{"text": "hello"}]}})
        self.assertEqual(sink.records[0].provider, "gemini")

    async def test_openai_batching_returns_equal_length_ordered_vectors(self):
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"embedding": [3.0], "index": 2},
                        {"embedding": [1.0], "index": 0},
                        {"embedding": [2.0], "index": 1},
                    ]
                },
            )

        sink = CollectingUsageSink()
        bound = _registry(handler, sink).embedding()
        result = await bound.embed(EmbeddingRequest(texts=("a", "b", "c")))

        self.assertEqual(result.vectors, [[1.0], [2.0], [3.0]])
        self.assertEqual(json.loads(seen[0].content)["input"], ["a", "b", "c"])
        self.assertEqual(len(sink.records), 1)

    async def test_gemini_batching_uses_batch_embed_contents(self):
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={"embeddings": [{"values": [1.0]}, {"values": [2.0]}]},
            )

        sink = CollectingUsageSink()
        bound = _registry(handler, sink, embedding=GEMINI_CONFIG).embedding()
        result = await bound.embed(EmbeddingRequest(texts=("a", "b")))

        self.assertEqual(result.vectors, [[1.0], [2.0]])
        self.assertEqual(
            seen[0].url.path, "/v1beta/models/gemini-embedding-001:batchEmbedContents"
        )
        payload = json.loads(seen[0].content)
        self.assertEqual([item["content"]["parts"][0]["text"] for item in payload["requests"]], ["a", "b"])

    async def test_batch_count_mismatch_is_an_upstream_error(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"embedding": [1.0]}]})

        sink = CollectingUsageSink()
        bound = _registry(handler, sink).embedding()
        with self.assertRaises(UpstreamError):
            await bound.embed(EmbeddingRequest(texts=("a", "b")))
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "error")
        self.assertEqual(sink.records[0].error_category, "upstream")

    async def test_auth_failure_is_classified_and_secret_safe(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401, json={"error": {"message": f"API key {OPENAI_KEY} is invalid"}}
            )

        sink = CollectingUsageSink()
        bound = _registry(handler, sink).embedding()
        with self.assertRaises(AuthError) as caught:
            await bound.embed(EmbeddingRequest(texts=("a",)))

        error = caught.exception
        self.assertEqual(error.category, "auth")
        self.assertEqual(error.status_code, 401)
        self.assertFalse(error.retryable)
        rendered = f"{error} {error!r} {error.detail}"
        self.assertNotIn(OPENAI_KEY, rendered)
        self.assertNotIn("Authorization", rendered)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].error_category, "auth")

    async def test_rate_limit_is_classified_with_retry_after(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429, headers={"retry-after": "0"}, json={"error": {"message": "slow down"}}
            )

        sink = CollectingUsageSink()
        bound = _registry(handler, sink).embedding()
        with self.assertRaises(RateLimitError) as caught:
            await bound.embed(EmbeddingRequest(texts=("a",)))

        self.assertEqual(caught.exception.category, "rate_limit")
        self.assertEqual(caught.exception.retry_after, 0.0)
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].error_category, "rate_limit")

    async def test_transport_timeout_is_classified_as_timeout(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("upstream never answered", request=request)

        sink = CollectingUsageSink()
        bound = _registry(handler, sink).embedding()
        with self.assertRaises(ProviderTimeoutError) as caught:
            await bound.embed(EmbeddingRequest(texts=("a",)))

        self.assertEqual(caught.exception.category, "timeout")
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "error")
        self.assertEqual(sink.records[0].error_category, "timeout")

    async def test_request_deadline_cancels_the_call(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.5)
            return httpx.Response(200, json={"data": [{"embedding": [1.0]}]})

        sink = CollectingUsageSink()
        bound = _registry(handler, sink).embedding()
        with self.assertRaises(ProviderTimeoutError) as caught:
            await bound.embed(EmbeddingRequest(texts=("a",), timeout=0.02))

        self.assertEqual(caught.exception.category, "timeout")
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].error_category, "timeout")

    async def test_upstream_5xx_and_malformed_json_are_upstream_errors(self):
        async def failing(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})

        sink = CollectingUsageSink()
        with self.assertRaises(UpstreamError) as caught:
            await _registry(failing, sink).embedding().embed(EmbeddingRequest(texts=("a",)))
        self.assertEqual(caught.exception.category, "upstream")
        self.assertEqual(caught.exception.status_code, 503)

        async def malformed(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"not-json")

        sink = CollectingUsageSink()
        with self.assertRaises(UpstreamError) as caught:
            await _registry(malformed, sink).embedding().embed(EmbeddingRequest(texts=("a",)))
        self.assertEqual(caught.exception.category, "upstream")
        self.assertEqual(len(sink.records), 1)

    async def test_cancellation_is_recorded_and_propagated(self):
        started = asyncio.Event()
        never = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            started.set()
            await never.wait()
            return httpx.Response(200, json={"data": [{"embedding": [1.0]}]})

        sink = CollectingUsageSink()
        bound = _registry(handler, sink).embedding()
        task = asyncio.create_task(bound.embed(EmbeddingRequest(texts=("a",))))
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "cancelled")
        self.assertEqual(sink.records[0].error_category, "cancelled")

    async def test_missing_key_is_a_config_error(self):
        from providers import ConfigError

        async def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("missing key must not reach the transport")

        bound = _registry(
            handler,
            CollectingUsageSink(),
            embedding={**OPENAI_CONFIG, "api_key": ""},
        ).embedding()
        with self.assertRaises(ConfigError):
            await bound.embed(EmbeddingRequest(texts=("a",)))


class SharedEmbeddingClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_client_is_reused_across_calls_and_closed_explicitly(self):
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"data": [{"embedding": [0.5]}]})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        sink = CollectingUsageSink()
        registry = build_registry(
            {},
            lambda name: "",
            embedding=dict(OPENAI_CONFIG),
            embedding_client=client,
            usage_sink=sink,
        )
        bound = registry.embedding()
        self.assertEqual((await bound.embed(EmbeddingRequest(texts=("a",)))).vectors, [[0.5]])
        self.assertEqual((await bound.embed(EmbeddingRequest(texts=("b",)))).vectors, [[0.5]])

        self.assertEqual(len(seen), 2)
        self.assertFalse(client.is_closed)
        self.assertEqual(len(sink.records), 2)

        await client.aclose()
        self.assertTrue(client.is_closed)


class MemoryEmbeddingRuntimeTests(unittest.IsolatedAsyncioTestCase):
    """The public ``memory.get_embedding`` seam keeps its legacy surface."""

    async def asyncSetUp(self):
        import memory

        self.memory = memory
        self.requests = []
        self.clients = []
        self.config = dict(OPENAI_CONFIG)
        real_client = httpx.AsyncClient

        async def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.url.host == "generativelanguage.googleapis.com":
                return httpx.Response(200, json={"embedding": {"values": [0.5]}})
            return httpx.Response(200, json={"data": [{"embedding": [0.5]}]})

        def create_client(**kwargs):
            client = real_client(transport=httpx.MockTransport(respond), **kwargs)
            self.clients.append(client)
            return client

        self.factory = patch.object(memory.httpx, "AsyncClient", side_effect=create_client)
        self.cfg = patch.object(
            memory, "get_embedding_config", side_effect=lambda: dict(self.config)
        )
        self.factory.start()
        self.cfg.start()

    async def asyncTearDown(self):
        await self.memory.close_embedding_client()
        self.factory.stop()
        self.cfg.stop()

    async def test_config_change_rotates_adapter_without_stale_authorization(self):
        await self.memory.get_embedding("one")
        first_registry = self.memory._EMBEDDING_REGISTRY
        self.config.update(
            base_url="https://second.test", api_key="second-key", model="second-model"
        )

        await self.memory.get_embedding("two")

        self.assertIsNot(self.memory._EMBEDDING_REGISTRY, first_registry)
        self.assertEqual(str(self.requests[-1].url), "https://second.test/v1/embeddings")
        self.assertEqual(self.requests[-1].headers["authorization"], "Bearer second-key")
        self.assertEqual(
            json.loads(self.requests[-1].content),
            {"model": "second-model", "input": "two"},
        )
        # The shared transport client is preserved across credential rotation.
        self.assertEqual(len(self.clients), 1)

    async def test_close_releases_the_shared_client_and_allows_recreation(self):
        await self.memory.get_embedding("one")
        await self.memory.close_embedding_client()
        self.assertTrue(self.clients[0].is_closed)

        self.assertEqual(await self.memory.get_embedding("again"), [0.5])
        self.assertEqual(len(self.clients), 2)
        self.assertFalse(self.clients[1].is_closed)

    async def test_missing_key_returns_none_without_creating_a_client(self):
        self.config["api_key"] = ""
        self.assertIsNone(await self.memory.get_embedding("one"))
        self.assertEqual(self.clients, [])


if __name__ == "__main__":
    unittest.main()
