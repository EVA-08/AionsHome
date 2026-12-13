"""P3-T2 contract tests: Vertex and OpenAI-compatible HTTP chat adapters.

Everything is offline.  The registry is built through ``build_registry`` with
an ``httpx.MockTransport``, a collecting ``UsageSink`` and injectable Vertex
token/endpoint acquisition.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers import (  # noqa: E402
    AuthError,
    BadRequestError,
    CancelledError as ProviderCancelledError,
    ConfigError,
    RateLimitError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    build_registry,
)
from providers.chat.contracts import (  # noqa: E402
    ChatMessage,
    ChatPart,
    ChatRequest,
    ReasoningChunk,
    TextChunk,
    UsageChunk,
    aggregate_events,
)
from providers.usage import CollectingUsageSink  # noqa: E402

SECRET = "RELAY_SECRET_ABC123"
VERTEX_TOKEN = "VERTEX_TOKEN_XYZ789"
VERTEX_MODEL = "gemini-4-argon"


def _openai_sse(*frames: dict) -> bytes:
    return "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames).encode(
        "utf-8"
    )


def _gemini_sse(*frames: dict) -> bytes:
    return _openai_sse(*frames)


async def _no_sleep_async(*_args, **_kwargs) -> None:
    return None


def _openai_route(**overrides):
    route = {
        "provider": "custom_openai",
        "model": "unit-model",
        "base_url": "https://relay.example",
    }
    route.update(overrides)
    return route


def _vertex_route():
    return {"provider": "vertex", "model": VERTEX_MODEL, "vision": True, "audio": True}


def _secret_getter(name: str) -> str:
    if name == "gemini_key":
        return "GEMINI_SECRET"
    if name.startswith("custom_openai:"):
        return SECRET
    return ""


def _request(model: str, **kwargs) -> ChatRequest:
    values = {
        "model": model,
        "messages": (ChatMessage(role="user", content="你好"),),
        "max_tokens": 64,
    }
    values.update(kwargs)
    return ChatRequest(**values)


def _registry(
    handler,
    sink,
    *,
    models=None,
    config_snapshot=None,
    probes=None,
    max_retries=0,
    secret_getter=_secret_getter,
):
    return build_registry(
        config_snapshot or {},
        secret_getter,
        models=models,
        transports={
            "http": httpx.MockTransport(handler),
            "max_retries": max_retries,
            "sleep": _no_sleep_async,
        },
        probes=probes or {},
        usage_sink=sink,
    )


async def _collect(source):
    return [event async for event in source]


class OpenAIChatAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_normalizes_every_base_url_form_and_records_one_usage(self):
        frames = [
            {"choices": [{"delta": {"reasoning_content": "先想"}}]},
            {"choices": [{"delta": {"content": "你好"}}]},
            {
                "choices": [{"delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            },
        ]
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                content=_openai_sse(*frames),
                headers={"content-type": "text/event-stream"},
            )

        for suffix in ("", "/v1", "/v1/chat/completions"):
            with self.subTest(suffix=suffix):
                seen.clear()
                models = {"relay": _openai_route(base_url=f"https://relay.example{suffix}")}
                sink = CollectingUsageSink()
                registry = _registry(handler, sink, models=models)
                events = await _collect(registry.chat("relay").stream(_request("unit-model")))

                self.assertEqual(
                    [type(event) for event in events],
                    [ReasoningChunk, TextChunk, UsageChunk],
                )
                result = aggregate_events(events)
                self.assertEqual(result.text, "你好")
                self.assertEqual(result.reasoning, "先想")
                self.assertEqual(result.usage.total_tokens, 5)

                sent = seen[0]
                self.assertEqual(str(sent.url), "https://relay.example/v1/chat/completions")
                self.assertEqual(sent.headers["authorization"], f"Bearer {SECRET}")
                payload = json.loads(sent.content)
                self.assertEqual(payload["model"], "unit-model")
                self.assertTrue(payload["stream"])
                self.assertEqual(payload["max_tokens"], 64)
                self.assertNotIn("max_completion_tokens", payload)
                self.assertEqual(
                    payload["messages"],
                    [{"role": "user", "content": "你好"}],
                )

                self.assertEqual(len(sink.records), 1)
                record = sink.records[0]
                self.assertEqual(record.provider, "custom_openai")
                self.assertEqual(record.model, "unit-model")
                self.assertEqual(record.outcome, "success")
                self.assertEqual(record.total_tokens, 5)
                rendered = f"{record.metadata} {record.error_message} {record.provider}"
                self.assertNotIn(SECRET, rendered)

    async def test_payload_token_and_reasoning_rules_match_legacy(self):
        cases = (
            ("https://api.openai.com/v1", True, "high", "max_completion_tokens", False),
            ("https://api.openai.com/v1", False, "none", "max_completion_tokens", True),
            ("https://relay.example/v1", False, "max", "max_tokens", True),
            ("https://relay.example", True, "high", "max_tokens", False),
        )
        for base_url, use_default, effort, token_field, has_effort in cases:
            with self.subTest(base_url=base_url, use_default=use_default):
                seen = []

                async def handler(request: httpx.Request) -> httpx.Response:
                    seen.append(request)
                    return httpx.Response(
                        200,
                        content=b"data: [DONE]\n\n",
                        headers={"content-type": "text/event-stream"},
                    )

                models = {
                    "relay": _openai_route(
                        base_url=base_url,
                        use_default_reasoning_effort=use_default,
                        reasoning_effort=effort,
                    )
                }
                sink = CollectingUsageSink()
                registry = _registry(handler, sink, models=models)
                await _collect(registry.chat("relay").stream(_request("unit-model")))

                payload = json.loads(seen[0].content)
                self.assertEqual(payload.get(token_field), 64)
                self.assertFalse(
                    "max_tokens" in payload and "max_completion_tokens" in payload
                )
                if has_effort:
                    self.assertEqual(payload["reasoning_effort"], effort)
                else:
                    self.assertNotIn("reasoning_effort", payload)
                self.assertNotIn("temperature", payload)

    async def test_multimodal_parts_map_to_openai_payload(self):
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                content=b"data: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            )

        models = {"relay": _openai_route()}
        sink = CollectingUsageSink()
        registry = _registry(handler, sink, models=models)
        request = ChatRequest(
            model="unit-model",
            messages=(
                ChatMessage(
                    role="user",
                    content="看",
                    parts=(
                        ChatPart(kind="text", text="看"),
                        ChatPart(kind="image", data=b"img", mime_type="image/png"),
                        ChatPart(kind="audio", data=b"wav", mime_type="audio/wav"),
                        ChatPart(kind="video", data=b"vid", mime_type="video/mp4"),
                    ),
                ),
            ),
        )
        await _collect(registry.chat("relay").stream(request))
        payload = json.loads(seen[0].content)
        content = payload["messages"][0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "看"})
        self.assertEqual(
            content[1], {"type": "image_url", "image_url": {"url": "data:image/png;base64,aW1n"}}
        )
        self.assertEqual(
            content[2], {"type": "input_audio", "input_audio": {"data": "d2F2", "format": "wav"}}
        )
        self.assertEqual(
            content[3], {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,dmlk"}}
        )

    async def test_non_streaming_complete_returns_content_tool_calls_and_usage(self):
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {"name": "search", "arguments": '{"q":"x"}'},
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
                },
            )

        models = {"relay": _openai_route()}
        sink = CollectingUsageSink()
        registry = _registry(handler, sink, models=models)
        tools = ({"type": "function", "function": {"name": "search"}},)
        request = ChatRequest(
            model="unit-model",
            messages=(ChatMessage(role="user", content="查一下"),),
            tools=tools,
            max_tokens=32,
        )
        result = await registry.chat("relay").complete(request)

        payload = json.loads(seen[0].content)
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["tools"], list(tools))
        self.assertEqual(payload["max_tokens"], 32)
        self.assertIsNone(result.raw["message"]["content"])
        self.assertEqual(result.tool_calls[0].id, "call_1")
        self.assertEqual(result.tool_calls[0].raw["function"]["name"], "search")
        self.assertEqual(result.usage.total_tokens, 5)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].total_tokens, 5)


class OpenAIErrorClassificationTests(unittest.IsolatedAsyncioTestCase):
    async def _assert_error(
        self,
        handler,
        expected,
        *,
        model="unit-model",
        models=None,
        expected_code="",
        max_retries=0,
    ):
        sink = CollectingUsageSink()
        registry = _registry(handler, sink, models=models or {"relay": _openai_route()}, max_retries=max_retries)
        with self.assertRaises(expected) as caught:
            await _collect(registry.chat("relay").stream(_request(model)))
        error = caught.exception
        if expected_code:
            self.assertEqual(error.code, expected_code)
        rendered = f"{error} {error!r} {error.detail}"
        self.assertNotIn(SECRET, rendered)
        self.assertNotIn("Authorization", rendered)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "error")
        self.assertEqual(sink.records[0].error_category, error.category)
        self.assertNotIn(SECRET, str(sink.records[0].error_message))
        return error

    async def test_auth_rate_limit_bad_request_and_upstream_statuses(self):
        for status, expected in (
            (401, AuthError),
            (403, AuthError),
            (429, RateLimitError),
            (400, BadRequestError),
            (422, BadRequestError),
            (500, UpstreamError),
            (503, UpstreamError),
        ):
            with self.subTest(status=status):
                async def handler(request: httpx.Request) -> httpx.Response:
                    return httpx.Response(
                        status,
                        json={"error": {"message": f"failed with {SECRET}"}},
                    )

                error = await self._assert_error(handler, expected)
                self.assertEqual(error.status_code, status)

    async def test_timeout_empty_and_unparseable_are_classified(self):
        async def timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("upstream never answered", request=request)

        await self._assert_error(timeout_handler, ProviderTimeoutError)

        async def empty_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"", headers={"content-type": "text/event-stream"})

        await self._assert_error(empty_handler, UpstreamError, expected_code="empty_stream")

        async def garbage_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"not json", headers={"content-type": "application/json"})

        models = {"relay": _openai_route()}
        sink = CollectingUsageSink()
        registry = _registry(garbage_handler, sink, models=models)
        with self.assertRaises(UpstreamError) as caught:
            await registry.chat("relay").complete(_request("unit-model"))
        self.assertEqual(caught.exception.code, "invalid_json")
        self.assertEqual(len(sink.records), 1)

    async def test_cancel_before_and_during_stream_records_cancelled(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=_openai_sse(
                    {"choices": [{"delta": {"content": "first"}}]},
                    {"choices": [{"delta": {"content": "second"}, "finish_reason": "stop"}]},
                ),
                headers={"content-type": "text/event-stream"},
            )

        cancel_event = asyncio.Event()
        cancel_event.set()
        sink = CollectingUsageSink()
        registry = _registry(handler, sink, models={"relay": _openai_route()})
        with self.assertRaises(ProviderCancelledError):
            await _collect(registry.chat("relay").stream(_request("unit-model", cancel_event=cancel_event)))
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "cancelled")

        cancel_event = asyncio.Event()
        sink = CollectingUsageSink()
        registry = _registry(handler, sink, models={"relay": _openai_route()})
        stream = registry.chat("relay").stream(_request("unit-model", cancel_event=cancel_event))
        first = await stream.__anext__()
        self.assertEqual(first.text, "first")
        cancel_event.set()
        with self.assertRaises(ProviderCancelledError):
            await stream.__anext__()
        await stream.aclose()
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "cancelled")


class VertexChatAdapterTests(unittest.IsolatedAsyncioTestCase):
    def _vertex_registry(self, handler, sink, *, path_exists=True, token_provider=None):
        async def endpoint_provider(model):
            return (
                f"https://vertex.example/v1/projects/unit-project/locations/global/"
                f"publishers/google/models/{model}:streamGenerateContent?alt=sse",
                {"Authorization": f"Bearer {VERTEX_TOKEN}"},
            )

        snapshot = {"models": {"vertex_credentials_path": "C:/cred/vertex.json"}}
        probes = {
            "path_exists": lambda path: path_exists,
            "vertex_endpoint_provider": endpoint_provider,
        }
        if token_provider is not None:
            probes["vertex_token_provider"] = token_provider
        return _registry(
            handler,
            sink,
            models={"vertex": _vertex_route()},
            config_snapshot=snapshot,
            probes=probes,
        )

    async def test_vertex_stream_matches_gemini_payload_and_records_usage(self):
        frames = [
            {"candidates": [{"content": {"parts": [{"thought": True, "text": "先想"}]}}]},
            {
                "candidates": [
                    {"content": {"parts": [{"text": "正文"}]}, "finishReason": "STOP"}
                ],
                "usageMetadata": {
                    "promptTokenCount": 3,
                    "candidatesTokenCount": 2,
                    "totalTokenCount": 5,
                },
            },
        ]
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                content=_gemini_sse(*frames),
                headers={"content-type": "text/event-stream"},
            )

        sink = CollectingUsageSink()
        registry = self._vertex_registry(handler, sink)
        statuses = {status.provider: status for status in registry.statuses()}
        self.assertTrue(statuses["vertex"].ready)

        events = await _collect(registry.chat("vertex").stream(_request(VERTEX_MODEL)))
        self.assertEqual([type(event) for event in events], [ReasoningChunk, TextChunk, UsageChunk])
        result = aggregate_events(events)
        self.assertEqual(result.text, "正文")
        self.assertEqual(result.reasoning, "先想")
        self.assertEqual(result.usage.total_tokens, 5)

        sent = seen[0]
        self.assertIn(f"/models/{VERTEX_MODEL}:streamGenerateContent", str(sent.url))
        self.assertEqual(sent.headers["authorization"], f"Bearer {VERTEX_TOKEN}")
        payload = json.loads(sent.content)
        self.assertEqual(payload["contents"][0]["parts"], [{"text": "你好"}])
        self.assertEqual(payload["generationConfig"], {"maxOutputTokens": 64})

        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].provider, "vertex")
        self.assertEqual(sink.records[0].model, VERTEX_MODEL)
        self.assertEqual(sink.records[0].total_tokens, 5)

    async def test_missing_credentials_reports_not_ready_and_config_error(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("missing credentials must not reach transport")

        sink = CollectingUsageSink()
        registry = _registry(
            handler,
            sink,
            models={"vertex": _vertex_route()},
            config_snapshot={"models": {"vertex_credentials_path": "C:/missing/vertex.json"}},
            probes={"path_exists": lambda path: False},
        )
        status = next(item for item in registry.statuses() if item.provider == "vertex")
        self.assertFalse(status.ready)
        self.assertIn("凭证", status.reason)

        with self.assertRaises(ConfigError) as caught:
            await _collect(registry.chat("vertex").stream(_request(VERTEX_MODEL)))
        self.assertIn("FileNotFoundError", caught.exception.detail)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].error_category, "config")

    async def test_injected_token_provider_seam(self):
        calls = []

        def token_provider():
            calls.append(True)
            return "unit-project", VERTEX_TOKEN

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=_gemini_sse(
                    {
                        "candidates": [
                            {"content": {"parts": [{"text": "OK"}]}, "finishReason": "STOP"}
                        ],
                        "usageMetadata": {"totalTokenCount": 1},
                    }
                ),
                headers={"content-type": "text/event-stream"},
            )

        sink = CollectingUsageSink()
        registry = _registry(
            handler,
            sink,
            models={"vertex": _vertex_route()},
            config_snapshot={"models": {"vertex_credentials_path": "C:/cred/vertex.json"}},
            probes={
                "path_exists": lambda path: True,
                "vertex_token_provider": token_provider,
            },
        )
        events = await _collect(registry.chat("vertex").stream(_request(VERTEX_MODEL)))
        self.assertEqual(calls, [True])
        self.assertEqual(aggregate_events(events).text, "OK")


class StreamAiVisibleEquivalenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_ai_custom_openai_keeps_status_activity_and_meta(self):
        import ai_providers
        from chat_runtime import entrypoints, registry as runtime_registry
        from stream_safety import StreamActivity

        response = b"".join(
            [
                b'data: {"choices":[{"delta":{"reasoning_content":"\xe5\x88\x86\xe6\x9e\x90"}}]}\n\n',
                b'data: {"choices":[{"delta":{"content":"\xe4\xbd\xa0\xe5\xa5\xbd"}}]}\n\n',
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}}\n\n',
                b"data: [DONE]\n\n",
            ]
        )
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=response))
        )
        meta = {}
        route = {
            "provider": "custom_openai",
            "model": "unit-model",
            "base_url": "https://relay.example/v1",
            "api_key": SECRET,
        }
        with (
            patch.object(entrypoints, "model_config", side_effect=lambda key: route if key == "unit-relay" else None),
            patch.object(runtime_registry, "model_catalog_entries", return_value={"unit-relay": route}),
            patch.object(entrypoints, "resolve_model_key", side_effect=lambda key: key),
            patch.object(entrypoints, "is_model_deprecated", return_value=False),
            patch("providers.http.httpx.AsyncClient", return_value=client),
        ):
            chunks = [
                chunk
                async for chunk in ai_providers.stream_ai(
                    [{"role": "user", "content": "你好"}],
                    "unit-relay",
                    meta,
                    include_device_context=False,
                )
            ]

        self.assertTrue(chunks[0].startswith(ai_providers.CLI_STATUS_PREFIX))
        self.assertIn("正在思考", chunks[0])
        self.assertEqual(sum(isinstance(chunk, StreamActivity) for chunk in chunks), 1)
        self.assertEqual(chunks[-1], "你好")
        self.assertEqual(meta["reasoning_content"], "分析")
        self.assertEqual(meta["total_tokens"], 3)
        self.assertNotIn(SECRET, json.dumps(meta, ensure_ascii=False))

    async def test_stream_ai_vertex_auth_failure_keeps_legacy_visible_text(self):
        import ai_providers
        from chat_runtime import entrypoints, registry as runtime_registry

        from providers.chat.vertex import VertexChatProvider

        route = {"provider": "vertex", "model": VERTEX_MODEL}
        with (
            patch.object(entrypoints, "model_config", side_effect=lambda key: route if key == "unit-vertex" else None),
            patch.object(runtime_registry, "model_catalog_entries", return_value={"unit-vertex": route}),
            patch.object(entrypoints, "resolve_model_key", side_effect=lambda key: key),
            patch.object(entrypoints, "is_model_deprecated", return_value=False),
            patch.object(
                VertexChatProvider, "_token_endpoint",
                side_effect=FileNotFoundError("missing credentials"),
            ),
        ):
            chunks = [
                chunk
                async for chunk in ai_providers.stream_ai(
                    [{"role": "user", "content": "你好"}],
                    "unit-vertex",
                    include_device_context=False,
                )
            ]
        self.assertEqual(len(chunks), 1)
        self.assertIn("[Gemini错误] Vertex 认证失败", chunks[0])
        self.assertIn("FileNotFoundError", chunks[0])
        self.assertIn("请检查本机凭证", chunks[0])


if __name__ == "__main__":
    unittest.main()
