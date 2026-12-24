"""P3-T3 contract tests: the CLI chat adapters behind the Provider Registry.

Everything here is offline.  The Registry is built through the single
``build_registry`` seam with an injectable ``cli`` event-stream factory, so no
test starts Codex or agy, touches the network, or reads the real data dir.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers import (
    ActivityChunk,
    CancelledError as ProviderCancelledError,
    ChatMessage,
    ChatPart,
    ChatRequest,
    ConfigError,
    ReasoningChunk,
    StatusChunk,
    TextChunk,
    UpstreamError,
    UsageChunk,
    aggregate_events,
    build_registry,
)
from providers.cli import CliEvent, CliRequest, CliTransport, CliTransportError
from providers.usage import CollectingUsageSink

MODELS = {
    "Cx": {"provider": "codex_cli", "model": "gpt-5.6-sol", "vision": True},
    "Agy": {"provider": "antigravity_acp", "model": "gemini-4-neon", "vision": True, "audio": True},
}


def _request(model: str = "gpt-5.6-sol", **kwargs) -> ChatRequest:
    values = {
        "model": model,
        "messages": (
            ChatMessage(role="user", content="你好", parts=(ChatPart(kind="text", text="你好"),)),
        ),
    }
    values.update(kwargs)
    return ChatRequest(**values)


def _registry(factory, sink, *, codex=None, acp=None, models=None):
    return build_registry(
        {},
        lambda _name: "",
        models=models or MODELS,
        transports={"cli": factory, "codex": codex or {}, "acp": acp or {}},
        usage_sink=sink,
    )


async def _collect(source):
    return [event async for event in source]


def _factory(events, *, on_close=None, gate=None, provider_error=None):
    """Build an async event factory driven by a list of events."""
    async def stream(request):
        try:
            for index, event in enumerate(events):
                if gate is not None and index > 0:
                    await gate.wait()
                yield event
            if provider_error is not None:
                raise provider_error
        finally:
            if on_close is not None:
                on_close.set()
    return stream


class FakeAntigravityError(RuntimeError):
    pass


class CodexCliChatContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_maps_text_reasoning_usage_activity_and_one_usage_record(self):
        events = [
            CliEvent("activity"),
            CliEvent("reasoning_delta", text="先想"),
            CliEvent("text_delta", text="你"),
            CliEvent("text_delta", text="好"),
            CliEvent(
                "usage",
                usage={
                    "input_tokens": 10,
                    "cached_input_tokens": 2,
                    "output_tokens": 7,
                    "reasoning_output_tokens": 3,
                    "total_tokens": 17,
                },
            ),
            CliEvent("exit", exit_code=0),
        ]
        sink = CollectingUsageSink()
        provider = _registry(_factory(events), sink).chat("Cx")

        chunks = await _collect(provider.stream(_request()))

        self.assertEqual([type(chunk) for chunk in chunks], [
            ActivityChunk, ReasoningChunk, TextChunk, TextChunk, UsageChunk,
        ])
        result = aggregate_events(chunks)
        self.assertEqual(result.text, "你好")
        self.assertEqual(result.reasoning, "先想")
        self.assertEqual(result.usage.total_tokens, 17)
        self.assertEqual(result.usage.prompt_tokens, 10)
        self.assertEqual(result.usage.completion_tokens, 7)
        self.assertEqual(result.usage.raw["cached_input_tokens"], 2)
        self.assertEqual(result.usage.raw["reasoning_output_tokens"], 3)

        self.assertEqual(len(sink.records), 1)
        record = sink.records[0]
        self.assertEqual(record.capability, "chat")
        self.assertEqual(record.provider, "codex_cli")
        self.assertEqual(record.model, "gpt-5.6-sol")
        self.assertEqual(record.outcome, "success")
        self.assertEqual(record.total_tokens, 17)

    async def test_missing_binary_is_a_config_error(self):
        sink = CollectingUsageSink()
        registry = _registry(
            _factory([CliEvent("text_delta", text="never")]),
            sink,
            codex={"script_provider": lambda: None},
        )
        with self.assertRaises(ConfigError) as caught:
            await _collect(registry.chat("Cx").stream(_request()))
        self.assertIn("未找到 Codex CLI", str(caught.exception))
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].error_category, "config")

    async def test_missing_instructions_file_is_a_config_error(self):
        sink = CollectingUsageSink()
        registry = _registry(
            _factory([CliEvent("text_delta", text="never")]),
            sink,
            codex={
                "script_provider": lambda: "codex.js",
                "instructions_file_provider": lambda: Path("does-not-exist.md"),
            },
        )
        with self.assertRaises(ConfigError) as caught:
            await _collect(registry.chat("Cx").stream(_request()))
        self.assertIn("陪伴模式基础指令文件缺失", str(caught.exception))

    async def test_nonzero_exit_is_an_upstream_error(self):
        sink = CollectingUsageSink()
        registry = _registry(
            _factory([CliEvent("text_delta", text="partial"), CliEvent("exit", exit_code=9)]),
            sink,
        )
        with self.assertRaises(UpstreamError) as caught:
            await _collect(registry.chat("Cx").stream(_request()))
        self.assertEqual(caught.exception.category, "upstream")
        self.assertIn("9", str(caught.exception))
        self.assertEqual(sink.records[0].outcome, "error")

    async def test_protocol_break_is_an_upstream_error(self):
        sink = CollectingUsageSink()
        registry = _registry(
            _factory([], provider_error=CliTransportError("upstream", "连接已关闭")),
            sink,
        )
        with self.assertRaises(UpstreamError) as caught:
            await _collect(registry.chat("Cx").stream(_request()))
        self.assertIn("连接已关闭", str(caught.exception))

    async def test_empty_event_stream_is_an_upstream_error(self):
        sink = CollectingUsageSink()
        registry = _registry(_factory([]), sink)
        with self.assertRaises(UpstreamError) as caught:
            await _collect(registry.chat("Cx").stream(_request()))
        self.assertEqual(caught.exception.code, "empty_stream")

    async def test_codex_provider_forwards_audio_only_when_supported_and_no_path_ref_in_prompt(self):
        from providers.chat.codex import CodexChatProvider

        seen = []

        async def factory(request):
            seen.append(request)
            yield CliEvent("text_delta", text="听到了")
            yield CliEvent("exit", exit_code=0)

        provider = CodexChatProvider(
            CliTransport(factory),
            audio_paths_collector=lambda _messages: ("C:/audio/voice.wav",),
            audio_supported=lambda model: model == "gpt-6.3-astra",
        )
        audio = Path("C:/audio/voice.wav")
        request = ChatRequest(
            model="gpt-6.3-astra",
            messages=(ChatMessage(role="user", content="听一下"),),
            metadata={
                "cli_messages": [{
                    "role": "user",
                    "content": "听一下",
                    "attachments": ["/uploads/voice.wav"],
                }]
            },
        )
        chunks = await _collect(provider.stream(request))

        self.assertEqual([chunk.text for chunk in chunks if isinstance(chunk, TextChunk)], ["听到了"])
        self.assertEqual(seen[0].audio_paths, ("C:/audio/voice.wav",))
        self.assertIn("[User]\n听一下", seen[0].prompt)
        self.assertNotIn("@", seen[0].prompt)
        self.assertNotIn(str(audio), seen[0].prompt)

        seen.clear()
        unsupported = ChatRequest(
            model="gpt-6.2-sol",
            messages=request.messages,
            metadata=request.metadata,
        )
        await _collect(provider.stream(unsupported))
        self.assertEqual(seen[0].audio_paths, ())

    async def test_codex_provider_advertises_audio_capability(self):
        from providers.chat.codex import CodexChatProvider

        self.assertIn("audio", CodexChatProvider.capabilities)

    async def test_cancel_event_terminates_stream_and_records_cancelled(self):
        closed = asyncio.Event()
        sink = CollectingUsageSink()
        registry = _registry(_factory([CliEvent("text_delta", text="first")], on_close=closed), sink)
        cancel_event = asyncio.Event()
        provider = registry.chat("Cx")

        stream = provider.stream(_request(cancel_event=cancel_event))
        first = await stream.__anext__()
        self.assertEqual(first.text, "first")
        cancel_event.set()
        with self.assertRaises(ProviderCancelledError):
            await stream.__anext__()
        await asyncio.wait_for(closed.wait(), 1)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "cancelled")

    async def test_closing_the_consumer_releases_the_concurrency_slot_and_closes_source(self):
        closed = asyncio.Event()
        gate = asyncio.Event()
        sink = CollectingUsageSink()
        registry = _registry(
            _factory(
                [CliEvent("text_delta", text="ok"), CliEvent("exit", exit_code=0)],
                on_close=closed,
                gate=gate,
            ),
            sink,
            codex={"max_concurrency": 1},
        )
        provider = registry.chat("Cx")

        stream = provider.stream(_request())
        first = await stream.__anext__()
        self.assertEqual(first.text, "ok")
        await stream.aclose()
        await asyncio.wait_for(closed.wait(), 1)

        # The same adapter's single slot must be free: a second call would
        # hang forever if closing leaked the semaphore.
        second = provider.stream(_request())
        first_event = await asyncio.wait_for(second.__anext__(), 2)
        self.assertEqual(first_event.text, "ok")
        await second.aclose()
        self.assertEqual(sink.records[0].outcome, "cancelled")


class AcpCliChatContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_preserves_status_reasoning_usage_and_visible_text(self):
        events = [
            CliEvent("reasoning_delta", text="想一下"),
            CliEvent("text_delta", text="在的"),
            CliEvent(
                "usage",
                usage={
                    "inputTokens": 12,
                    "input_tokens": 12,
                    "outputTokens": 4,
                    "output_tokens": 4,
                    "totalTokens": 16,
                    "total_tokens": 16,
                    "cachedReadTokens": 3,
                    "cached_input_tokens": 3,
                    "thoughtTokens": 2,
                    "reasoning_output_tokens": 2,
                },
            ),
            CliEvent("activity"),
            CliEvent("exit", exit_code=0),
        ]
        sink = CollectingUsageSink()
        provider = _registry(_factory(events), sink).chat("Agy")

        chunks = await _collect(provider.stream(_request(model="gemini-4-neon")))

        self.assertIsInstance(chunks[0], StatusChunk)
        self.assertEqual(chunks[0].text, "正在回复🚀…")
        self.assertEqual([type(chunk) for chunk in chunks[1:]], [
            ReasoningChunk, TextChunk, UsageChunk, ActivityChunk,
        ])
        result = aggregate_events(chunks)
        self.assertEqual(result.text, "在的")
        self.assertEqual(result.reasoning, "想一下")
        self.assertEqual(result.usage.total_tokens, 16)
        self.assertEqual(result.usage.raw["cached_input_tokens"], 3)
        self.assertEqual(result.usage.raw["reasoning_output_tokens"], 2)
        self.assertEqual(result.usage.raw["inputTokens"], 12)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].provider, "antigravity_acp")
        self.assertEqual(sink.records[0].outcome, "success")

    async def test_missing_binary_is_a_config_error(self):
        def preflight():
            raise FakeAntigravityError("未找到 agy CLI")

        sink = CollectingUsageSink()
        registry = _registry(
            _factory([CliEvent("text_delta", text="never")]),
            sink,
            acp={"preflight": preflight},
        )
        with self.assertRaises(ConfigError) as caught:
            await _collect(registry.chat("Agy").stream(_request(model="gemini-4-neon")))
        self.assertIn("未找到 agy CLI", str(caught.exception))
        self.assertEqual(sink.records[0].error_category, "config")

    async def test_protocol_break_is_an_upstream_error(self):
        sink = CollectingUsageSink()
        registry = _registry(
            _factory([], provider_error=CliTransportError("upstream", "ACP 响应格式不符合预期（ValueError）")),
            sink,
        )
        with self.assertRaises(UpstreamError) as caught:
            await _collect(registry.chat("Agy").stream(_request(model="gemini-4-neon")))
        self.assertIn("ACP 响应格式不符合预期", str(caught.exception))


class CliTransportBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_codex_factory_forwards_audio_paths_to_app_server(self):
        from unittest.mock import patch

        from codex_app_server import CodexAppServerEvent
        from providers.cli import _stream_codex_app_server

        captured = {}

        async def fake_stream(*_args, **kwargs):
            captured.update(kwargs)
            yield CodexAppServerEvent("completed")

        request = CliRequest(
            provider="codex_cli",
            model="gpt-6.3-astra",
            prompt="[User]\n听一下",
            command=("node", "codex.js", "app-server", "--stdio"),
            image_paths=("C:/images/one.png",),
            audio_paths=("C:/audio/voice.wav",),
            reasoning_summary="auto",
        )
        with patch("codex_app_server.stream_codex_app_server", fake_stream):
            events = await _collect(_stream_codex_app_server(request))

        self.assertEqual(events[-1].kind, "exit")
        self.assertEqual(captured["image_paths"], ["C:/images/one.png"])
        self.assertEqual(captured["audio_paths"], ["C:/audio/voice.wav"])

    async def test_injected_factory_receives_provider_neutral_request(self):
        seen = []

        async def factory(request):
            seen.append(request)
            yield CliEvent("text_delta", text="hi")
            yield CliEvent("exit", exit_code=0)

        sink = CollectingUsageSink()
        provider = _registry(factory, sink).chat("Cx")
        await _collect(provider.stream(_request()))

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].provider, "codex_cli")
        self.assertEqual(seen[0].model, "gpt-5.6-sol")
        self.assertIn("[User]\n你好", seen[0].prompt)

    async def test_cli_transport_defaults_do_not_import_cli_modules_at_import_time(self):
        code = (
            "import sys;"
            f"sys.path.insert(0, r'{ROOT}');"
            "import providers;"
            "import providers.cli;"
            "assert 'codex_app_server' not in sys.modules, 'codex imported';"
            "assert 'antigravity_acp' not in sys.modules, 'acp imported';"
            "assert 'antigravity_cli' not in sys.modules, 'agy imported';"
            "assert 'config' not in sys.modules, 'config imported';"
            "print('ok')"
        )
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
