"""P3-T1 contract tests: provider foundation and the Gemini chat adapter.

Everything here is offline: the registry is built through the single
``build_registry`` seam with an ``httpx.MockTransport`` and a collecting
``UsageSink``. No test reaches the network, a CLI, or the real data directory.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import providers
from providers import (
    AuthError,
    BadRequestError,
    CancelledError as ProviderCancelledError,
    ConfigError,
    ModelCatalog,
    RateLimitError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    build_registry,
)
from providers.chat.contracts import (
    ChatMessage,
    ChatPart,
    ChatRequest,
    ReasoningChunk,
    TextChunk,
    UsageChunk,
    aggregate_events,
)
from providers.http import HttpJsonClient, normalize_url
from providers.usage import CollectingUsageSink

GEMINI_SECRET = "GEMINI_SECRET_KEY_ABC123"
GEMINI_MODEL = "gemini-4-neon"


def _sse(*frames: dict) -> bytes:
    return "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames).encode("utf-8")


async def _no_sleep_async(*_args, **_kwargs) -> None:
    return None


def _request(**kwargs) -> ChatRequest:
    values = {
        "model": GEMINI_MODEL,
        "messages": (
            ChatMessage(role="user", content="你好", parts=(ChatPart(kind="text", text="你好"),)),
        ),
        "max_tokens": 64,
    }
    values.update(kwargs)
    return ChatRequest(**values)


def _registry(handler, sink, *, secret=GEMINI_SECRET, max_retries=0, models=None):
    return build_registry(
        {},
        lambda name: secret if name == "gemini_key" else "",
        models=models,
        transports={
            "http": httpx.MockTransport(handler),
            "max_retries": max_retries,
            "sleep": _no_sleep_async,
        },
        usage_sink=sink,
    )


async def _collect(source):
    return [event async for event in source]


class ProviderChatContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_streams_text_reasoning_and_usage_then_aggregates(self):
        frames = [
            {"candidates": [{"content": {"parts": [{"text": "你"}]}}]},
            {"candidates": [{"content": {"parts": [{"thought": True, "text": "先想"}]}}]},
            {
                "candidates": [
                    {"content": {"parts": [{"text": "好"}]}, "finishReason": "STOP"}
                ],
                "usageMetadata": {
                    "promptTokenCount": 3,
                    "candidatesTokenCount": 2,
                    "totalTokenCount": 5,
                },
            },
        ]
        seen_requests = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(request)
            return httpx.Response(
                200,
                content=_sse(*frames),
                headers={"content-type": "text/event-stream"},
            )

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        provider = registry.chat("官neon")
        events = await _collect(provider.stream(_request()))

        self.assertEqual([type(e) for e in events], [TextChunk, ReasoningChunk, TextChunk, UsageChunk])
        result = aggregate_events(events)
        self.assertEqual(result.text, "你好")
        self.assertEqual(result.reasoning, "先想")
        self.assertEqual(result.usage.total_tokens, 5)

        self.assertEqual(len(seen_requests), 1)
        sent = seen_requests[0]
        self.assertEqual(sent.url.params["key"], GEMINI_SECRET)
        self.assertTrue(sent.url.path.endswith(f"/models/{GEMINI_MODEL}:streamGenerateContent"))
        payload = json.loads(sent.content)
        self.assertEqual(payload["contents"][0]["parts"], [{"text": "你好"}])
        self.assertEqual(payload["generationConfig"], {"maxOutputTokens": 64, "thinkingConfig": {"thinkingLevel": "LOW"}})

        self.assertEqual(len(sink.records), 1)
        record = sink.records[0]
        self.assertEqual(record.capability, "chat")
        self.assertEqual(record.provider, "gemini")
        self.assertEqual(record.model, GEMINI_MODEL)
        self.assertEqual(record.outcome, "success")
        self.assertEqual(record.total_tokens, 5)

    async def test_auth_failure_is_classified_and_messages_stay_secret_safe(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={"error": {"message": f"API key {GEMINI_SECRET} not valid"}},
            )

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        provider = registry.chat("官neon")

        with self.assertRaises(AuthError) as caught:
            await _collect(provider.stream(_request()))

        error = caught.exception
        self.assertEqual(error.category, "auth")
        self.assertEqual(error.status_code, 401)
        self.assertFalse(error.retryable)
        rendered = f"{error} {error!r} {error.detail}"
        self.assertNotIn(GEMINI_SECRET, rendered)
        self.assertNotIn("Authorization", rendered)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "error")
        self.assertEqual(sink.records[0].error_category, "auth")

    async def test_rate_limit_is_classified_with_retry_after(self):
        calls = []

        async def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(429, headers={"retry-after": "0"}, json={"error": {"message": "slow down"}})

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        provider = registry.chat("官neon")

        with self.assertRaises(RateLimitError) as caught:
            await _collect(provider.stream(_request()))

        error = caught.exception
        self.assertEqual(error.category, "rate_limit")
        self.assertEqual(error.retry_after, 0.0)
        self.assertTrue(error.retryable)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].error_category, "rate_limit")

    async def test_timeout_is_classified_as_timeout(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("upstream never answered", request=request)

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        provider = registry.chat("官neon")

        with self.assertRaises(ProviderTimeoutError) as caught:
            await _collect(provider.stream(_request()))

        error = caught.exception
        self.assertEqual(error.category, "timeout")
        self.assertTrue(error.retryable)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "error")
        self.assertEqual(sink.records[0].error_category, "timeout")

    async def test_upstream_5xx_and_empty_streams_are_upstream_errors(self):
        async def failing(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})

        sink = CollectingUsageSink()
        registry = _registry(failing, sink)
        with self.assertRaises(UpstreamError) as caught:
            await _collect(registry.chat("官neon").stream(_request()))
        self.assertEqual(caught.exception.category, "upstream")
        self.assertEqual(caught.exception.status_code, 503)

        async def empty(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"", headers={"content-type": "text/event-stream"})

        sink = CollectingUsageSink()
        registry = _registry(empty, sink)
        with self.assertRaises(UpstreamError) as caught:
            await _collect(registry.chat("官neon").stream(_request()))
        self.assertEqual(caught.exception.category, "upstream")
        self.assertEqual(caught.exception.code, "empty_stream")
        self.assertEqual(len(sink.records), 1)

    async def test_cancellation_before_and_during_stream_is_classified(self):
        frames = [
            {"candidates": [{"content": {"parts": [{"text": "first"}]}}]},
            {"candidates": [{"content": {"parts": [{"text": "second"}]}, "finishReason": "STOP"}]},
        ]

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=_sse(*frames), headers={"content-type": "text/event-stream"})

        cancel_event = asyncio.Event()
        cancel_event.set()
        sink = CollectingUsageSink()
        provider = _registry(handler, sink).chat("官neon")
        with self.assertRaises(ProviderCancelledError) as caught:
            await _collect(provider.stream(_request(cancel_event=cancel_event)))
        self.assertEqual(caught.exception.category, "cancelled")
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "cancelled")

        # Mid-stream: set the caller's signal after the first visible chunk.
        cancel_event = asyncio.Event()
        sink = CollectingUsageSink()
        provider = _registry(handler, sink).chat("官neon")
        stream = provider.stream(_request(cancel_event=cancel_event))
        first = await stream.__anext__()
        self.assertEqual(first.text, "first")
        cancel_event.set()
        with self.assertRaises(ProviderCancelledError):
            await stream.__anext__()
        await stream.aclose()
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "cancelled")

    async def test_unknown_model_is_a_config_error(self):
        sink = CollectingUsageSink()

        async def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("unknown model must not reach the transport")

        registry = _registry(handler, sink)
        with self.assertRaises(ConfigError):
            registry.chat("不存在的模型")

    async def test_bad_request_is_classified(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": {"message": "bad payload"}})

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        with self.assertRaises(BadRequestError) as caught:
            await _collect(registry.chat("官neon").stream(_request()))
        self.assertEqual(caught.exception.category, "bad_request")
        self.assertFalse(caught.exception.retryable)


class HttpJsonClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_normalize_url_keeps_one_v1_segment(self):
        self.assertEqual(
            normalize_url("https://relay.example", "/chat/completions"),
            "https://relay.example/v1/chat/completions",
        )
        self.assertEqual(
            normalize_url("https://relay.example/v1", "/chat/completions"),
            "https://relay.example/v1/chat/completions",
        )
        self.assertEqual(
            normalize_url("https://relay.example/v1/chat/completions", "/chat/completions"),
            "https://relay.example/v1/chat/completions",
        )
        self.assertEqual(normalize_url("", "/chat/completions"), "")

    async def test_retries_retry_after_and_stops_after_first_data_byte(self):
        calls = []
        delays = []

        async def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(429, headers={"retry-after": "0.1"}, json={"error": {"message": "wait"}})
            return httpx.Response(200, content=_sse({"ok": True}), headers={"content-type": "text/event-stream"})

        async def fake_sleep(delay):
            delays.append(delay)

        client = HttpJsonClient(
            transport=httpx.MockTransport(handler), max_retries=2, sleep=fake_sleep
        )
        events = [line async for line in client.iter_sse("POST", "https://gemini.example/stream", json={})]
        await client.aclose()
        self.assertEqual(events, [json.dumps({"ok": True})])
        self.assertEqual(len(calls), 2)
        self.assertEqual(delays, [0.1])

    async def test_no_retry_after_data_bytes(self):
        class BreakingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"first": 1}\n\n'
                raise httpx.ReadError("connection dropped")

            async def aclose(self) -> None:
                return None

        calls = []

        class BreakingTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                calls.append(request)
                return httpx.Response(
                    200,
                    stream=BreakingStream(),
                    headers={"content-type": "text/event-stream"},
                )

        client = HttpJsonClient(transport=BreakingTransport(), max_retries=3)
        received = []
        with self.assertRaises(UpstreamError):
            async for line in client.iter_sse("POST", "https://gemini.example/stream", json={}):
                received.append(line)
        await client.aclose()
        self.assertEqual(received, [json.dumps({"first": 1})])
        self.assertEqual(len(calls), 1)


class ModelCatalogTests(unittest.TestCase):
    def test_builtin_gemini_models_expose_capabilities_and_legacy_view(self):
        catalog = ModelCatalog()
        for key in ("官3.8h", "官hydrogen", "官neon", "官Argon", "官Carbon"):
            self.assertIn(key, catalog)
            info = catalog.get(key)
            self.assertEqual(info.provider, "gemini")
            self.assertTrue(info.vision)
            self.assertTrue(info.audio)
            self.assertFalse(info.video)
        legacy = catalog.legacy_view()
        self.assertEqual(legacy["官neon"]["provider"], "gemini")
        self.assertEqual(legacy["官neon"]["model"], "gemini-4-neon")
        self.assertTrue(legacy["官neon"]["vision"])
        self.assertTrue(legacy["官neon"]["audio"])
        self.assertEqual(legacy["官neon"]["thinking_level"], "low")

    def test_config_models_stays_a_compatible_read_only_view(self):
        import config

        catalog = ModelCatalog()
        legacy = catalog.legacy_view()
        for key, cfg in config.BUILTIN_MODELS.items():
            if cfg.get("provider") != "gemini":
                continue
            self.assertEqual(legacy[key]["provider"], "gemini")
            self.assertEqual(legacy[key]["model"], cfg["model"])
            self.assertEqual(legacy[key]["vision"], cfg.get("vision", True))
            self.assertEqual(legacy[key]["audio"], cfg.get("audio", False))
            self.assertEqual(legacy[key].get("thinking_level"), cfg.get("thinking_level"))
        # P3-T12: the effective catalog is the runtime source of truth.
        self.assertFalse(hasattr(config, "MODELS"))
        self.assertIn("官neon", config.model_catalog_entries())


class ProviderImportTests(unittest.TestCase):
    def test_providers_import_does_not_import_config_or_start_work(self):
        legacy_business_module = "ai_" + "providers"
        code = (
            "import sys;"
            f"sys.path.insert(0, r'{ROOT}');"
            "import providers;"
            "assert 'config' not in sys.modules, 'providers imported config';"
            f"assert {legacy_business_module!r} not in sys.modules, "
            "'providers imported the legacy business module';"
            "assert 'generation_control' not in sys.modules;"
            "print('ok')"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
