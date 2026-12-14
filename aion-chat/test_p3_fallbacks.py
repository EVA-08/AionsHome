"""P3 review remediation: explicit fallback and no-replay rules per capability.

Every test is offline.  The business entry points are driven through a real
``ProviderRegistry`` with fake adapters so each attempt's usage record and the
Cancelled/BadRequest no-replay rule are observable at the same seam.
"""

from __future__ import annotations

import io
import unittest
import wave
from unittest.mock import AsyncMock, patch

from providers import (
    BadRequestError,
    CancelledError as ProviderCancelledError,
    CollectingUsageSink,
    EmbeddingResult,
    ImageCapabilities,
    ImageResult,
    ModelCatalog,
    ProviderRegistry,
    TextChunk,
    UpstreamError,
)
from providers.asr.types import AsrResult
from providers.tts.contracts import TtsAudio


def _wav() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\0\0" * 400)
    return buf.getvalue()


class _FakeAsr:
    def __init__(self, provider_id, *, error=None):
        self.provider_id = provider_id
        self.error = error
        self.calls = 0

    async def transcribe(self, request):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return AsrResult(text=f"{self.provider_id}-text", provider=self.provider_id)


class _FakeEmbedding:
    def __init__(self, provider_id, *, error=None):
        self.provider_id = provider_id
        self.error = error
        self.calls = 0

    async def embed(self, request):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return EmbeddingResult(vectors=[[0.5]], model="unit")


class _FakeTts:
    def __init__(self, provider_id, *, error=None):
        self.provider_id = provider_id
        self.default_model = "unit"
        self.error = error
        self.calls = 0

    async def synthesize(self, request):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return TtsAudio(data=b"tts-bytes", format="mp3", provider=self.provider_id)


class _FakeImage:
    provider_id = ""

    def __init__(self, provider_id, *, error=None):
        self.provider_id = provider_id
        self.error = error
        self.calls = 0
        self.capabilities = ImageCapabilities(provider_id=provider_id)

    async def generate(self, request, progress=None):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return ImageResult(data=b"image-bytes", mime_type="image/png", model="unit")


class AsrFallbackTests(unittest.IsolatedAsyncioTestCase):
    def _registry(self, first, second, sink):
        return ProviderRegistry(
            catalog=ModelCatalog(),
            get_secret=lambda _name: "key",
            adapters={},
            asr_adapters={"openai": first, "dashscope": second},
            config_snapshot={"models": {"fallbacks": {"asr": ["dashscope"]}}},
            usage_sink=sink,
        )

    async def test_explicit_fallback_tries_each_provider_with_its_own_usage(self):
        import asr

        first = _FakeAsr("openai", error=UpstreamError("bad", provider="openai", capability="asr"))
        second = _FakeAsr("dashscope")
        sink = CollectingUsageSink()
        registry = self._registry(first, second, sink)
        config = {
            "asr_provider": "openai",
            "asr_base_url": "https://fixture.test/v1",
            "asr_model": "whisper-1",
            "asr_api_key": "key",
        }
        with patch.object(asr, "get_asr_config", return_value=config), \
                patch.object(asr, "_asr_registry", return_value=registry), \
                patch.object(asr, "SETTINGS", {}), \
                patch.object(asr, "integration_enabled", return_value=True), \
                patch.object(asr, "get_secret", return_value="key"), \
                patch.object(asr, "get_key", return_value="key"):
            text = await asr.transcribe_audio(_wav())

        self.assertEqual(text, "dashscope-text")
        self.assertEqual(first.calls, 1)
        self.assertEqual(second.calls, 1)
        self.assertEqual([r.provider for r in sink.records], ["openai", "dashscope"])

    async def test_bad_request_is_never_replayed(self):
        import asr

        first = _FakeAsr(
            "openai",
            error=BadRequestError("参数无效", provider="openai", capability="asr"),
        )
        second = _FakeAsr("dashscope")
        sink = CollectingUsageSink()
        registry = self._registry(first, second, sink)
        config = {
            "asr_provider": "openai",
            "asr_base_url": "https://fixture.test/v1",
            "asr_model": "whisper-1",
            "asr_api_key": "key",
        }
        with patch.object(asr, "get_asr_config", return_value=config), \
                patch.object(asr, "_asr_registry", return_value=registry), \
                patch.object(asr, "SETTINGS", {}), \
                patch.object(asr, "integration_enabled", return_value=True), \
                patch.object(asr, "get_secret", return_value="key"), \
                patch.object(asr, "get_key", return_value="key"):
            with self.assertRaises(RuntimeError):
                await asr.transcribe_audio(_wav())

        self.assertEqual(first.calls, 1)
        self.assertEqual(second.calls, 0)
        self.assertEqual(len(sink.records), 1)


class EmbeddingFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_fallback_and_cancelled_no_replay(self):
        import memory

        first = _FakeEmbedding(
            "custom_openai",
            error=UpstreamError("bad", provider="custom_openai", capability="embedding"),
        )
        second = _FakeEmbedding("gemini")
        sink = CollectingUsageSink()
        registry = ProviderRegistry(
            catalog=ModelCatalog(),
            get_secret=lambda _name: "",
            adapters={},
            embedding_adapters={"custom_openai": first, "gemini": second},
            config_snapshot={"models": {"fallbacks": {"embedding": ["gemini"]}}},
            usage_sink=sink,
        )
        with patch.object(memory, "get_embedding_config", return_value={
            "api_key": "key", "use_openai": True, "model": "unit",
        }), patch.object(memory, "_embedding_runtime", return_value=registry):
            self.assertEqual(await memory.get_embedding("hello"), [0.5])

        self.assertEqual(first.calls, 1)
        self.assertEqual(second.calls, 1)
        self.assertEqual([r.provider for r in sink.records], ["custom_openai", "gemini"])

        cancelled = _FakeEmbedding(
            "custom_openai",
            error=ProviderCancelledError(
                "取消", provider="custom_openai", capability="embedding"
            ),
        )
        fallback = _FakeEmbedding("gemini")
        sink = CollectingUsageSink()
        registry = ProviderRegistry(
            catalog=ModelCatalog(),
            get_secret=lambda _name: "",
            adapters={},
            embedding_adapters={"custom_openai": cancelled, "gemini": fallback},
            config_snapshot={"models": {"fallbacks": {"embedding": ["gemini"]}}},
            usage_sink=sink,
        )
        with patch.object(memory, "get_embedding_config", return_value={
            "api_key": "key", "use_openai": True, "model": "unit",
        }), patch.object(memory, "_embedding_runtime", return_value=registry):
            self.assertIsNone(await memory.get_embedding("hello"))
        self.assertEqual(fallback.calls, 0)


class TtsFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_fallback_uses_the_same_voice_id(self):
        import tts

        first = _FakeTts(
            "siliconflow",
            error=UpstreamError("bad", provider="siliconflow", capability="tts"),
        )
        second = _FakeTts("edge")
        sink = CollectingUsageSink()
        registry = ProviderRegistry(
            catalog=ModelCatalog(),
            get_secret=lambda _name: "",
            adapters={},
            tts_adapters={"siliconflow": first, "edge": second},
            config_snapshot={"models": {"fallbacks": {"tts": ["edge"]}}},
            usage_sink=sink,
        )
        with patch.object(tts, "_tts_registry", return_value=registry), \
                patch.object(tts, "get_key", return_value="key"), \
                patch.object(tts, "integration_enabled", return_value=True):
            audio = await tts._request_tts_audio("你好", "voice-id")

        self.assertEqual(audio, b"tts-bytes")
        self.assertEqual([r.provider for r in sink.records], ["siliconflow", "edge"])


class ImageFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_fallback_runs_the_selected_provider_order(self):
        import image_gen

        first = _FakeImage(
            "openai_api",
            error=UpstreamError("bad", provider="openai_api", capability="image"),
        )
        second = _FakeImage("gemini")
        sink = CollectingUsageSink()
        registry = ProviderRegistry(
            catalog=ModelCatalog(),
            get_secret=lambda _name: "",
            adapters={},
            image_adapters={"openai_api": first, "gemini": second},
            config_snapshot={"models": {"fallbacks": {"image": ["gemini"]}}},
            usage_sink=sink,
        )
        preset = {
            "id": "unit", "name": "Unit", "base_url": "https://relay.invalid/v1",
            "api_key": "key", "model": "unit-image",
        }
        with patch.object(image_gen, "_runtime_image_registry", return_value=registry), \
                patch.object(image_gen.config, "configured_fallbacks",
                             return_value=("gemini",)), \
                patch.object(image_gen, "resolve_openai_image_preset", return_value=preset), \
                patch.object(image_gen, "_prepare_image_references", return_value=((), None)), \
                patch.object(image_gen, "save_generated_image", AsyncMock(return_value="album/x.png")):
            path = await image_gen.generate_image("draw", provider="openai_api")

        self.assertEqual(path, "album/x.png")
        self.assertEqual(first.calls, 1)
        self.assertEqual(second.calls, 1)
        self.assertEqual([r.provider for r in sink.records], ["openai_api", "gemini"])


class ChatFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_ai_does_not_replay_bad_request_on_fallback(self):
        import chat_runtime
        from chat_runtime import entrypoints

        calls = []

        class Bound:
            def __init__(self, provider):
                self.provider = provider

            async def stream(self, request):
                calls.append(self.provider)
                if self.provider == "gemini":
                    raise BadRequestError(
                        "参数无效",
                        provider="gemini",
                        capability="chat",
                        status_code=400,
                    )
                yield TextChunk("should-not-run")

        class Registry:
            class catalog:
                @staticmethod
                def get(_name):
                    return None

            @staticmethod
            def fallback_chain(_capability, primary=None):
                return (primary, "unit-b")

            @staticmethod
            def chat_by_provider(provider, *, model="", model_key=""):
                return Bound(provider)

        async def builder(*_args, **_kwargs):
            return object()

        def route(key):
            return {
                "unit-a": {"provider": "gemini", "model": "unit-a"},
                "unit-b": {"provider": "custom_openai", "model": "unit-b"},
            }[key]

        with patch.object(entrypoints, "model_config", side_effect=route), \
                patch.object(entrypoints, "resolve_model_key", side_effect=lambda key: key), \
                patch.object(entrypoints, "is_model_deprecated", return_value=False), \
                patch.object(entrypoints, "_runtime_registry", return_value=Registry()), \
                patch.object(entrypoints, "_request_builder", return_value=builder):
            chunks = [chunk async for chunk in chat_runtime.stream_ai(
                [{"role": "user", "content": "hi"}], "unit-a",
                include_device_context=False,
            )]

        self.assertEqual(calls, ["gemini"])
        self.assertTrue(any("[Gemini错误 400]" in str(chunk) for chunk in chunks))
        self.assertNotIn("should-not-run", "".join(str(c) for c in chunks))
