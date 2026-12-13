"""P3-T5 contract tests: the TTS capability through the Provider Registry.

Everything is offline: ``httpx.MockTransport`` supplies HTTP responses, a fake
``edge_tts.Communicate`` supplies the free route, and a collecting usage sink
observes the Registry boundary.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import providers
import tts
from providers import (
    AuthError,
    BadRequestError,
    CancelledError as ProviderCancelledError,
    RateLimitError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    build_registry,
)
from providers.tts.contracts import TtsRequest
from providers.usage import CollectingUsageSink

MINIMAX_SECRET = "MINIMAX_SECRET_ABC123"
ELEVENLABS_SECRET = "ELEVENLABS_SECRET_XYZ789"
SILICON_SECRET = "SILICON_SECRET_123"


async def _no_sleep(*_args, **_kwargs) -> None:
    return None


def _snapshot(*, minimax=False, elevenlabs=False, expressive=False) -> dict:
    return {
        "integrations": {
            "minimax_tts": {"enabled": minimax, "model": "speech-2.6-hd"},
            "elevenlabs": {
                "enabled": elevenlabs,
                "expressive_voice_enabled": expressive,
                "model": "eleven_v4",
            },
        },
        "core": {"edge_tts_favorites": []},
    }


def _registry(handler, sink, *, snapshot=None, secrets=None, edge_communicate=None):
    return build_registry(
        snapshot or _snapshot(),
        lambda name: (secrets or {}).get(name, ""),
        transports={
            "http": httpx.MockTransport(handler),
            "sleep": _no_sleep,
            "edge_communicate": edge_communicate,
        },
        probes={"find_spec": lambda name: True},
        usage_sink=sink,
    )


def _request(text="你好。", voice="", **kwargs) -> TtsRequest:
    return TtsRequest(text=text, voice=voice, **kwargs)


class RegistryRoutingTests(unittest.TestCase):
    def test_voice_prefixes_route_to_adapters_and_strip_the_prefix(self):
        async def handler(request):
            return httpx.Response(500, json={"error": {"message": "unused"}})

        registry = _registry(handler, CollectingUsageSink())
        for voice, provider_id, provider_voice in (
            ("speech:paid", "siliconflow", "speech:paid"),
            ("edge:zh-CN-XiaoxiaoNeural", "edge", "zh-CN-XiaoxiaoNeural"),
            ("minimax:CloneVoice001", "minimax", "CloneVoice001"),
            ("elevenlabs:voice_A", "elevenlabs", "voice_A"),
        ):
            bound = registry.tts(voice)
            self.assertEqual(bound.provider_id, provider_id)
            self.assertEqual(bound.voice, provider_voice)

    def test_statuses_expose_enabled_ready_and_explainable_reasons(self):
        async def handler(request):
            return httpx.Response(500)

        registry = _registry(
            handler,
            CollectingUsageSink(),
            snapshot=_snapshot(minimax=True, elevenlabs=False),
            secrets={"minimax_tts_key": MINIMAX_SECRET, "siliconflow_key": SILICON_SECRET},
        )
        statuses = {item.provider: item for item in registry.statuses()}
        self.assertTrue(statuses["siliconflow"].ready)
        self.assertTrue(statuses["edge"].ready)
        self.assertTrue(statuses["minimax"].enabled)
        self.assertTrue(statuses["minimax"].ready)
        self.assertFalse(statuses["elevenlabs"].enabled)
        self.assertEqual(statuses["elevenlabs"].reason, "未开启")
        self.assertNotIn(MINIMAX_SECRET, statuses["minimax"].reason)

    def test_missing_optional_edge_dependency_is_not_ready(self):
        async def handler(request):
            return httpx.Response(500)

        registry = build_registry(
            _snapshot(),
            lambda name: "",
            transports={"http": httpx.MockTransport(handler)},
            probes={"find_spec": lambda name: False},
        )
        statuses = {item.provider: item for item in registry.statuses()}
        self.assertFalse(statuses["edge"].ready)
        self.assertEqual(
            statuses["edge"].reason,
            "缺少依赖组：语音（sounddevice、webrtcvad、numpy、edge_tts）",
        )


class SiliconFlowContractTests(unittest.IsolatedAsyncioTestCase):
    def _provider(self, handler, sink, secrets=None):
        registry = _registry(
            handler,
            sink,
            secrets=secrets or {"siliconflow_key": SILICON_SECRET},
        )
        return registry.tts("speech:existing-custom-voice")

    async def test_success_maps_payload_and_records_one_usage(self):
        seen = []

        async def handler(request):
            seen.append(request)
            return httpx.Response(200, content=b"paid-mp3")

        sink = CollectingUsageSink()
        audio = await self._provider(handler, sink).synthesize(_request())
        self.assertEqual(audio.data, b"paid-mp3")
        self.assertEqual(audio.format, "mp3")
        self.assertEqual(len(seen), 1)
        sent = seen[0]
        self.assertEqual(sent.url, "https://api.siliconflow.cn/v1/audio/speech")
        self.assertEqual(sent.headers["authorization"], f"Bearer {SILICON_SECRET}")
        body = json.loads(sent.content)
        self.assertEqual(body["voice"], "speech:existing-custom-voice")
        self.assertEqual(body["model"], "FunAudioLLM/CosyVoice2-0.5B")
        self.assertEqual(body["gain"], 0.0)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].capability, "tts")
        self.assertEqual(sink.records[0].provider, "siliconflow")
        self.assertEqual(sink.records[0].outcome, "success")

    async def test_auth_rate_timeout_and_upstream_are_classified(self):
        cases = [
            (401, AuthError, "auth"),
            (429, RateLimitError, "rate_limit"),
            (503, UpstreamError, "upstream"),
        ]
        for status, error_type, category in cases:
            async def handler(request, _status=status):
                return httpx.Response(
                    _status, json={"error": {"message": f"bad {SILICON_SECRET}"}}
                )

            sink = CollectingUsageSink()
            with self.assertRaises(error_type) as caught:
                await self._provider(handler, sink).synthesize(_request())
            error = caught.exception
            self.assertEqual(error.category, category)
            self.assertEqual(error.status_code, status)
            rendered = f"{error} {error!r} {error.detail}"
            self.assertNotIn(SILICON_SECRET, rendered)
            self.assertEqual(len(sink.records), 1)
            self.assertEqual(sink.records[0].outcome, "error")
            self.assertEqual(sink.records[0].error_category, category)

        async def timeout(request):
            raise httpx.ReadTimeout("never answered", request=request)

        sink = CollectingUsageSink()
        with self.assertRaises(ProviderTimeoutError) as caught:
            await self._provider(timeout, sink).synthesize(_request())
        self.assertEqual(caught.exception.category, "timeout")
        self.assertEqual(sink.records[0].error_category, "timeout")

    async def test_cancel_is_classified_without_a_request(self):
        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(200, content=b"no")

        sink = CollectingUsageSink()
        cancel = asyncio.Event()
        cancel.set()
        with self.assertRaises(ProviderCancelledError):
            await self._provider(handler, sink).synthesize(
                _request(cancel_event=cancel)
            )
        self.assertEqual(calls, [])
        self.assertEqual(sink.records[0].outcome, "cancelled")
        self.assertEqual(sink.records[0].error_category, "cancelled")

    async def test_voice_catalog_is_listed_by_the_adapter(self):
        seen = []

        async def handler(request):
            seen.append(request)
            return httpx.Response(
                200, json={"result": [{"uri": "speech:v", "customName": "V"}]}
            )

        registry = _registry(
            handler,
            CollectingUsageSink(),
            secrets={"siliconflow_key": SILICON_SECRET},
        )
        voices = await registry.tts_by_provider("siliconflow").list_voices()
        self.assertEqual(voices, [{"uri": "speech:v", "customName": "V"}])
        self.assertEqual(seen[0].method, "GET")
        self.assertEqual(
            seen[0].headers["authorization"], f"Bearer {SILICON_SECRET}"
        )

    async def test_missing_key_is_a_config_failure(self):
        async def handler(request):
            raise AssertionError("missing key must not reach the transport")

        sink = CollectingUsageSink()
        registry = _registry(handler, sink, secrets={})
        with self.assertRaises(providers.ConfigError) as caught:
            await registry.tts("voice").synthesize(_request())
        self.assertEqual(caught.exception.category, "config")
        self.assertEqual(len(sink.records), 1)


class MinimaxContractTests(unittest.IsolatedAsyncioTestCase):
    def _provider(self, handler, sink, *, enabled=True, secrets=None):
        registry = _registry(
            handler,
            sink,
            snapshot=_snapshot(minimax=enabled),
            secrets=secrets or {"minimax_tts_key": MINIMAX_SECRET},
        )
        return registry.tts("minimax:CloneVoice001")

    async def test_success_decodes_hex_and_keeps_the_official_payload(self):
        seen = []

        async def handler(request):
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "data": {"audio": b"minimax-mp3".hex(), "status": 2},
                    "base_resp": {"status_code": 0, "status_msg": "success"},
                },
            )

        sink = CollectingUsageSink()
        audio = await self._provider(handler, sink).synthesize(_request())
        self.assertEqual(audio.data, b"minimax-mp3")
        sent = seen[0]
        self.assertEqual(sent.url, "https://api.minimax.cn/v1/t2a_v2")
        self.assertEqual(sent.headers["authorization"], f"Bearer {MINIMAX_SECRET}")
        body = json.loads(sent.content)
        self.assertEqual(body["model"], "speech-2.6-hd")
        self.assertEqual(body["voice_setting"]["voice_id"], "CloneVoice001")
        self.assertEqual(body["output_format"], "hex")
        self.assertEqual(body["audio_setting"]["format"], "mp3")
        self.assertEqual(len(sink.records), 1)

    async def test_auth_rate_timeout_and_upstream_are_classified(self):
        for status, error_type, category in (
            (401, AuthError, "auth"),
            (429, RateLimitError, "rate_limit"),
            (503, UpstreamError, "upstream"),
        ):
            async def handler(request, _status=status):
                return httpx.Response(_status, json={"error": {"message": "bad"}})

            sink = CollectingUsageSink()
            with self.assertRaises(error_type) as caught:
                await self._provider(handler, sink).synthesize(_request())
            self.assertEqual(caught.exception.category, category)
            self.assertEqual(len(sink.records), 1)
            self.assertEqual(sink.records[0].error_category, category)

        async def timeout(request):
            raise httpx.ReadTimeout("never answered", request=request)

        sink = CollectingUsageSink()
        with self.assertRaises(ProviderTimeoutError):
            await self._provider(timeout, sink).synthesize(_request())

        async def invalid(request):
            return httpx.Response(200, json={"data": {}, "base_resp": {"status_code": 1}})

        sink = CollectingUsageSink()
        with self.assertRaises(UpstreamError) as caught:
            await self._provider(invalid, sink).synthesize(_request())
        self.assertNotIn(MINIMAX_SECRET, f"{caught.exception} {caught.exception.detail}")

    async def test_disabled_integration_is_skipped_but_recorded(self):
        async def handler(request):
            raise AssertionError("disabled MiniMax must not reach the transport")

        sink = CollectingUsageSink()
        with self.assertRaises(providers.ConfigError) as caught:
            await self._provider(handler, sink, enabled=False).synthesize(_request())
        self.assertEqual(caught.exception.category, "config")
        self.assertIn("未开启", str(caught.exception))
        self.assertEqual(sink.records[0].error_category, "config")

    async def test_cancel_is_classified(self):
        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(500)

        sink = CollectingUsageSink()
        cancel = asyncio.Event()
        cancel.set()
        with self.assertRaises(ProviderCancelledError):
            await self._provider(handler, sink).synthesize(
                _request(cancel_event=cancel)
            )
        self.assertEqual(calls, [])
        self.assertEqual(sink.records[0].outcome, "cancelled")


class ElevenLabsContractTests(unittest.IsolatedAsyncioTestCase):
    def _provider(self, handler, sink, *, enabled=True, secrets=None):
        registry = _registry(
            handler,
            sink,
            snapshot=_snapshot(elevenlabs=enabled),
            secrets=secrets or {"elevenlabs_tts_key": ELEVENLABS_SECRET},
        )
        return registry.tts("elevenlabs:voice_A")

    async def test_success_maps_model_and_output_format(self):
        seen = []

        async def handler(request):
            seen.append(request)
            return httpx.Response(
                200,
                content=b"eleven-mp3",
                headers={"content-type": "audio/mpeg"},
            )

        sink = CollectingUsageSink()
        audio = await self._provider(handler, sink).synthesize(_request())
        self.assertEqual(audio.data, b"eleven-mp3")
        sent = seen[0]
        self.assertEqual(sent.url.path, "/v1/text-to-speech/voice_A")
        self.assertEqual(sent.url.params["output_format"], "mp3_44100_128")
        self.assertEqual(sent.headers["xi-api-key"], ELEVENLABS_SECRET)
        self.assertEqual(json.loads(sent.content), {"text": "你好。", "model_id": "eleven_v4"})
        self.assertEqual(len(sink.records), 1)

    async def test_errors_are_classified_and_never_retried(self):
        for status, error_type, category in (
            (401, AuthError, "auth"),
            (429, RateLimitError, "rate_limit"),
            (503, UpstreamError, "upstream"),
        ):
            calls = []

            async def handler(request, _status=status):
                calls.append(request)
                return httpx.Response(_status, json={"error": {"message": ELEVENLABS_SECRET}})

            sink = CollectingUsageSink()
            with self.assertRaises(error_type) as caught:
                await self._provider(handler, sink).synthesize(_request())
            self.assertEqual(caught.exception.category, category)
            self.assertEqual(len(calls), 1)
            self.assertNotIn(ELEVENLABS_SECRET, f"{caught.exception} {caught.exception.detail}")
            self.assertEqual(sink.records[0].error_category, category)

        calls = []

        async def timeout(request):
            calls.append(request)
            raise httpx.ReadTimeout("never answered", request=request)

        sink = CollectingUsageSink()
        with self.assertRaises(ProviderTimeoutError):
            await self._provider(timeout, sink).synthesize(_request())
        self.assertEqual(len(calls), 1)

    async def test_invalid_audio_and_cancel_are_upstream_and_cancelled(self):
        async def empty(request):
            return httpx.Response(200, content=b"", headers={"content-type": "audio/mpeg"})

        sink = CollectingUsageSink()
        with self.assertRaises(UpstreamError) as caught:
            await self._provider(empty, sink).synthesize(_request())
        self.assertEqual(caught.exception.category, "upstream")

        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(200, content=b"mp3", headers={"content-type": "audio/mpeg"})

        sink = CollectingUsageSink()
        cancel = asyncio.Event()
        cancel.set()
        with self.assertRaises(ProviderCancelledError):
            await self._provider(handler, sink).synthesize(_request(cancel_event=cancel))
        self.assertEqual(calls, [])
        self.assertEqual(sink.records[0].outcome, "cancelled")

    async def test_disabled_integration_is_skipped(self):
        async def handler(request):
            raise AssertionError("disabled ElevenLabs must not reach the transport")

        sink = CollectingUsageSink()
        with self.assertRaises(providers.ConfigError) as caught:
            await self._provider(handler, sink, enabled=False).synthesize(_request())
        self.assertIn("未开启", str(caught.exception))
        self.assertEqual(sink.records[0].error_category, "config")


class EdgeContractTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _communicate(chunks):
        class FakeCommunicate:
            def __init__(self, **_kwargs):
                self.kwargs = _kwargs

            async def stream(self):
                for chunk in chunks:
                    yield chunk

        return FakeCommunicate

    async def test_success_never_reads_paid_credentials(self):
        def explode(_name):
            raise AssertionError("free Edge must not read paid credentials")

        chunks = [
            {"type": "WordBoundary", "text": "晚安"},
            {"type": "audio", "data": b"mp3-first"},
            {"type": "audio", "data": b"mp3-last"},
        ]
        registry = build_registry(
            _snapshot(),
            explode,
            transports={
                "http": httpx.MockTransport(lambda request: httpx.Response(500)),
                "edge_communicate": self._communicate(chunks),
            },
            usage_sink=CollectingUsageSink(),
        )
        audio = await registry.tts("edge:zh-CN-XiaoxiaoNeural").synthesize(
            _request()
        )
        self.assertEqual(audio.data, b"mp3-firstmp3-last")
        self.assertEqual(audio.format, "mp3")

    async def test_invalid_voice_empty_audio_upstream_and_cancel(self):
        registry = _registry(
            lambda request: httpx.Response(500),
            CollectingUsageSink(),
            edge_communicate=self._communicate([]),
        )
        with self.assertRaises(BadRequestError):
            await registry.tts("edge:not-a-voice").synthesize(_request())
        with self.assertRaises(UpstreamError) as caught:
            await registry.tts("edge:zh-CN-XiaoxiaoNeural").synthesize(_request())
        self.assertIn("Edge 未返回音频", str(caught.exception))

        class Broken:
            def __init__(self, **_kwargs):
                pass

            async def stream(self):
                raise RuntimeError("edge offline")
                yield  # pragma: no cover

        registry = _registry(
            lambda request: httpx.Response(500),
            CollectingUsageSink(),
            edge_communicate=Broken,
        )
        with self.assertRaises(UpstreamError):
            await registry.tts("edge:zh-CN-XiaoxiaoNeural").synthesize(_request())

        cancel = asyncio.Event()
        cancel.set()
        with self.assertRaises(ProviderCancelledError):
            await registry.tts("edge:zh-CN-XiaoxiaoNeural").synthesize(
                _request(cancel_event=cancel)
            )

    async def test_timeout_is_classified(self):
        class Slow:
            def __init__(self, **_kwargs):
                pass

            async def stream(self):
                await asyncio.sleep(10)
                yield {"type": "audio", "data": b"never"}  # pragma: no cover

        registry = build_registry(
            _snapshot(),
            lambda name: "",
            transports={
                "http": httpx.MockTransport(lambda request: httpx.Response(500)),
                "edge_communicate": Slow,
                "edge_timeout": 0.01,
            },
            usage_sink=CollectingUsageSink(),
        )
        with self.assertRaises(ProviderTimeoutError):
            await registry.tts("edge:zh-CN-XiaoxiaoNeural").synthesize(_request())


class DelegationEquivalenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_entry_and_streamer_return_same_bytes_and_cache_events(self):
        async def handler(request):
            return httpx.Response(200, content=b"same-mp3")

        with patch.object(tts, "get_key", return_value="silicon-key"), \
                patch.object(tts, "_TTS_HTTP_TRANSPORT", httpx.MockTransport(handler)):
            legacy = await tts._request_tts_audio("你好。", "speech:voice")
            self.assertEqual(legacy, b"same-mp3")

            with tempfile.TemporaryDirectory() as tmp:
                events = asyncio.Queue()
                streamer = tts.TTSStreamer(
                    "delegation",
                    "speech:voice",
                    sse_queue=events,
                    cache_dir=Path(tmp),
                    cache_max_bytes=None,
                )
                streamer.feed("你好。")
                await streamer.flush()
                self.assertEqual((Path(tmp) / "delegation_s0.mp3").read_bytes(), b"same-mp3")
                event = await events.get()
                self.assertEqual(event["type"], "tts_chunk")
                self.assertEqual(event["data"]["url"], "/api/tts/audio/delegation_s0")

    async def test_old_minimax_entry_delegates_to_the_same_payload(self):
        seen = []

        async def handler(request):
            seen.append(request)
            return httpx.Response(
                200,
                json={"data": {"audio": b"mm".hex()}, "base_resp": {"status_code": 0}},
            )

        keys = {"minimax": "plan-key", "siliconflow": ""}
        with patch.object(tts, "get_key", side_effect=lambda provider: keys[provider]), \
                patch.object(tts, "integration_enabled", return_value=True), \
                patch.object(tts, "SETTINGS", {"minimax_tts_model": "speech-2.6-hd"}), \
                patch.object(tts, "_TTS_HTTP_TRANSPORT", httpx.MockTransport(handler)):
            audio = await tts._request_tts_audio("你好。", "minimax:CloneVoice001")
        self.assertEqual(audio, b"mm")
        body = json.loads(seen[0].content)
        self.assertEqual(body["voice_setting"]["voice_id"], "CloneVoice001")
        self.assertEqual(body["model"], "speech-2.6-hd")

    async def test_old_edge_entry_uses_the_registry_without_credentials(self):
        chunks = [{"type": "audio", "data": b"edge-mp3"}]

        class FakeCommunicate:
            def __init__(self, **_kwargs):
                pass

            async def stream(self):
                for chunk in chunks:
                    yield chunk

        with patch("edge_tts.Communicate", FakeCommunicate), \
                patch.object(tts, "get_key", side_effect=AssertionError("no paid key")):
            audio = await tts._request_tts_audio("你好。", "edge:zh-CN-XiaoxiaoNeural")
        self.assertEqual(audio, b"edge-mp3")


class ProviderTtsImportTests(unittest.TestCase):
    def test_import_does_not_import_config_or_edge_tts(self):
        code = (
            "import sys;"
            f"sys.path.insert(0, r'{ROOT}');"
            "import providers;"
            "assert 'config' not in sys.modules, 'providers imported config';"
            "assert 'edge_tts' not in sys.modules, 'providers imported edge_tts';"
            "from providers.tts import TtsRequest, split_voice;"
            "assert split_voice('edge:x') == ('edge', 'x');"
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
