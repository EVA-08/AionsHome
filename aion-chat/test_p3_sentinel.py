"""P3-T4 contract tests: text/vision sentinels through the Chat contract.

Everything here is offline.  Routes are resolved through the single
``build_registry`` seam and exercised through ``ProviderRegistry.sentinel``;
HTTP uses ``httpx.MockTransport`` and the Codex route uses a fake CLI event
factory, so no test reaches the network, a CLI, or the real data directory.
"""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers import (  # noqa: E402
    AuthError,
    ChatMessage,
    ChatPart,
    ChatRequest,
    TextChunk,
    aggregate_events,
    build_registry,
)
from providers.cli import CliEvent  # noqa: E402
from providers.usage import CollectingUsageSink  # noqa: E402

SENTINEL_SECRET = "SENTINEL_SECRET_ABC123"
GEMINI_FREE_KEY = "GEMINI_FREE_KEY_XYZ789"


async def _no_sleep_async(*_args, **_kwargs) -> None:
    return None


def _openai_sse(*frames: dict) -> bytes:
    return "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames).encode(
        "utf-8"
    )


def _gemini_sse(*frames: dict) -> bytes:
    return "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames).encode(
        "utf-8"
    )


def _openai_route(**overrides):
    route = {
        "route": "original",
        "provider": "openai_compatible",
        "use_openai": True,
        "base_url": "https://sentinel.test/v1",
        "api_key": SENTINEL_SECRET,
        "model": "Qwen/Qwen3.6-35B-A3B",
    }
    route.update(overrides)
    return route


def _gemini_route(**overrides):
    route = {
        "route": "original",
        "provider": "gemini",
        "use_openai": False,
        "base_url": "",
        "api_key": GEMINI_FREE_KEY,
        "model": "gemini-3.1-flash-lite",
    }
    route.update(overrides)
    return route


def _codex_route(**overrides):
    route = {
        "route": "codex_luna",
        "provider": "codex",
        "model": "gpt-6-luna",
        "use_openai": False,
        "ready": True,
    }
    route.update(overrides)
    return route


def _text_request(route, prompt="描述一下"):
    return ChatRequest(
        model=route.model,
        messages=(ChatMessage(role="user", content=prompt),),
        max_tokens=route.max_tokens,
        metadata=route.metadata,
    )


def _vision_request(route, prompt="看图", data=b"fake-jpeg"):
    return ChatRequest(
        model=route.model,
        messages=(
            ChatMessage(
                role="user",
                content=prompt,
                parts=(
                    ChatPart(kind="text", text=prompt),
                    ChatPart(kind="image", data=data, mime_type="image/jpeg"),
                ),
            ),
        ),
        max_tokens=route.max_tokens,
        metadata=route.metadata,
    )


def _registry(handler, sink, *, transports=None):
    options = {
        "http": httpx.MockTransport(handler),
        "max_retries": 0,
        "sleep": _no_sleep_async,
    }
    options.update(transports or {})
    return build_registry(
        {},
        lambda _name: "",
        models={},
        transports=options,
        usage_sink=sink,
    )


class SentinelOriginalRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_text_uses_custom_openai_adapter_and_one_usage_record(self):
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": " 一只猫 "}}]},
            )

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        route = registry.sentinel(_openai_route())

        self.assertEqual(route.provider.provider_id, "custom_openai")
        result = await route.provider.complete(_text_request(route))

        self.assertEqual(result.text, " 一只猫 ")
        payload = json.loads(seen[0].content)
        self.assertEqual(payload["model"], "Qwen/Qwen3.6-35B-A3B")
        self.assertEqual(payload["messages"], [{"role": "user", "content": "描述一下"}])
        self.assertEqual(payload["max_tokens"], 4096)
        self.assertIs(payload["enable_thinking"], False)
        self.assertEqual(str(seen[0].url), "https://sentinel.test/v1/chat/completions")
        self.assertEqual(seen[0].headers["Authorization"], f"Bearer {SENTINEL_SECRET}")
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].provider, "custom_openai")
        self.assertEqual(sink.records[0].outcome, "success")

    async def test_vision_uses_custom_openai_image_part_and_one_usage_record(self):
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "一只橘猫"}}]},
            )

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        route = registry.sentinel(_openai_route())
        result = await route.provider.complete(_vision_request(route))

        self.assertEqual(result.text, "一只橘猫")
        payload = json.loads(seen[0].content)
        content = payload["messages"][0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "看图"})
        self.assertEqual(
            content[1],
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/jpeg;base64,"
                    + base64.b64encode(b"fake-jpeg").decode()
                },
            },
        )
        self.assertEqual(len(sink.records), 1)

    async def test_original_route_without_custom_uses_gemini_free_key(self):
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                content=_gemini_sse(
                    {
                        "candidates": [
                            {"content": {"parts": [{"text": "画面正常"}]}}
                        ]
                    }
                ),
                headers={"content-type": "text/event-stream"},
            )

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        route = registry.sentinel(_gemini_route())

        self.assertEqual(route.provider.provider_id, "gemini")
        self.assertEqual(route.model, "gemini-3.1-flash-lite")
        result = await route.provider.complete(_text_request(route))

        self.assertEqual(result.text, "画面正常")
        self.assertIn(f"key={GEMINI_FREE_KEY}", str(seen[0].url))
        self.assertNotIn(SENTINEL_SECRET, str(seen[0].url))
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].provider, "gemini")

    async def test_auth_failure_is_classified_and_redacted(self):
        async def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={"error": {"message": f"invalid key {SENTINEL_SECRET}"}},
            )

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        route = registry.sentinel(_openai_route())

        with self.assertRaises(AuthError) as caught:
            await route.provider.complete(_text_request(route))

        error = caught.exception
        self.assertEqual(error.category, "auth")
        self.assertNotIn(SENTINEL_SECRET, str(error))
        self.assertNotIn(SENTINEL_SECRET, repr(error))
        self.assertNotIn(SENTINEL_SECRET, error.detail)
        self.assertNotIn(SENTINEL_SECRET, error.raw_body)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "error")
        self.assertEqual(sink.records[0].error_category, "auth")


class SentinelCodexRouteTests(unittest.IsolatedAsyncioTestCase):
    def _registry(self, factory, sink):
        return build_registry(
            {},
            lambda _name: "",
            models={},
            transports={
                "cli": factory,
                "codex_sentinel": {
                    "temp_workspace": True,
                    "prompt_builder": lambda messages: (
                        list(messages)[0].get("content", "") if messages else ""
                    ),
                },
            },
            usage_sink=sink,
        )

    async def test_text_uses_codex_chat_adapter_and_one_usage_record(self):
        seen = []

        def factory(request):
            async def stream():
                seen.append(request)
                yield CliEvent("text_delta", text="  ")
                yield CliEvent("text_delta", text='{"call_core": false}')
                yield CliEvent("exit", exit_code=0)

            return stream()

        sink = CollectingUsageSink()
        registry = self._registry(factory, sink)
        route = registry.sentinel(_codex_route())

        self.assertEqual(route.provider.provider_id, "codex_cli")
        self.assertEqual(route.model, "gpt-6-luna")
        events = [event async for event in route.provider.stream(_text_request(route))]
        result = aggregate_events(events)

        self.assertEqual(result.text.strip(), '{"call_core": false}')
        self.assertEqual(seen[0].model, "gpt-6-luna")
        self.assertEqual(seen[0].prompt, "描述一下")
        self.assertEqual(tuple(seen[0].image_paths), ())
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].provider, "codex_cli")
        self.assertEqual(sink.records[0].model, "gpt-6-luna")

    async def test_vision_stages_image_bytes_into_a_temp_file(self):
        seen = []
        staged_payload = []

        def factory(request):
            async def stream():
                seen.append(request)
                staged_payload.append(
                    Path(request.image_paths[0]).read_bytes()
                    if request.image_paths
                    else b""
                )
                yield CliEvent("text_delta", text="一只橘猫")
                yield CliEvent("exit", exit_code=0)

            return stream()

        sink = CollectingUsageSink()
        registry = self._registry(factory, sink)
        route = registry.sentinel(_codex_route())
        events = [
            event
            async for event in route.provider.stream(
                _vision_request(route, data=b"fake-jpeg-bytes")
            )
        ]
        result = aggregate_events(events)

        self.assertEqual(result.text, "一只橘猫")
        self.assertEqual(len(seen[0].image_paths), 1)
        self.assertEqual(staged_payload[0], b"fake-jpeg-bytes")
        staged = Path(seen[0].image_paths[0])
        self.assertFalse(staged.exists(), "the temporary image must be cleaned up")
        self.assertEqual(len(sink.records), 1)


class SentinelBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_provider_route_is_a_config_error(self):
        from providers import ConfigError

        async def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        registry = _registry(handler, CollectingUsageSink())
        with self.assertRaises(ConfigError):
            registry.sentinel({"provider": "does-not-exist", "model": "m"}).provider  # noqa: B018


if __name__ == "__main__":
    unittest.main()
