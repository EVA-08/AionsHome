"""P3-T6 contract tests: the shared ASR provider seam.

Everything here is offline: the registry is built through the single
``build_registry`` seam with an ``httpx.MockTransport`` and a fake WebSocket
connection factory, and every call records exactly one ``UsageRecord``.
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import unittest
import wave
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers import (
    AuthError,
    CancelledError as ProviderCancelledError,
    RateLimitError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    build_registry,
)
from providers.asr.types import AsrRequest
from providers.usage import CollectingUsageSink

API_KEY = "ASR_SECRET_KEY_ABC123"
MODEL = "FunAudioLLM/SenseVoiceSmall"
BASE_URL = "https://fixture.test/v1"
DASHSCOPE_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"


def wav_audio(frames: int = 4000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\0\0" * frames)
    return buf.getvalue()


def pcm_of(content: bytes) -> bytes:
    with wave.open(io.BytesIO(content), "rb") as audio:
        return audio.readframes(audio.getnframes())


async def _no_sleep_async(*_args, **_kwargs) -> None:
    return None


def _request(**overrides) -> AsrRequest:
    values = {
        "content": wav_audio(),
        "model": MODEL,
        "provider": "openai",
        "base_url": BASE_URL,
        "api_key": API_KEY,
        "filename": "audio.wav",
        "mime": "audio/wav",
        "timeout": 30.0,
    }
    values.update(overrides)
    return AsrRequest(**values)


def _registry(handler, sink, *, ws=None):
    return build_registry(
        {},
        lambda name: "",
        transports={
            "http": httpx.MockTransport(handler),
            "ws": ws,
            "max_retries": 0,
            "sleep": _no_sleep_async,
        },
        usage_sink=sink,
    )


class FakeSocket:
    def __init__(self, events):
        self.sent = []
        self._events = list(events)

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        if not self._events:
            from websockets.exceptions import ConnectionClosedError

            raise ConnectionClosedError(None, None)
        item = self._events.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeConnection:
    def __init__(self, socket):
        self.socket = socket

    async def __aenter__(self):
        return self.socket

    async def __aexit__(self, *_exc):
        return False


def _event(name, sentence=None):
    return json.dumps(
        {"header": {"event": name}, "payload": {"output": {"sentence": sentence or {}}}}
    )


class AsrRegistryContractTests(unittest.IsolatedAsyncioTestCase):
    def _ws(self, socket, calls=None):
        def factory(url, **kwargs):
            if calls is not None:
                calls.append((url, kwargs))
            return FakeConnection(socket)

        return factory

    async def test_openai_success_maps_multipart_and_records_one_usage(self):
        seen = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"text": " 你好😀 "})

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)

        result = await registry.asr("openai").transcribe(_request())

        self.assertEqual(result.text, " 你好😀 ")
        self.assertEqual(result.provider, "openai")
        self.assertEqual(result.model, MODEL)
        self.assertEqual(len(seen), 1)
        sent = seen[0]
        self.assertEqual(sent.method, "POST")
        self.assertEqual(sent.url.path, "/v1/audio/transcriptions")
        self.assertEqual(sent.headers["authorization"], f"Bearer {API_KEY}")
        body = sent.content
        self.assertIn(b'name="file"; filename="audio.wav"', body)
        self.assertIn(b"audio/wav", body)
        self.assertIn(wav_audio(), body)
        self.assertIn(b'name="model"', body)
        self.assertIn(MODEL.encode(), body)
        self.assertIn(b'name="language"', body)
        self.assertIn(b"\r\n\r\nzh\r\n", body)

        self.assertEqual(len(sink.records), 1)
        record = sink.records[0]
        self.assertEqual(record.capability, "asr")
        self.assertEqual(record.provider, "openai")
        self.assertEqual(record.model, MODEL)
        self.assertEqual(record.outcome, "success")
        self.assertIsNone(record.error_category)

    async def test_openai_auth_and_rate_limit_are_classified_without_secrets(self):
        async def unauthorized(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401, json={"error": {"message": f"API key {API_KEY} invalid"}}
            )

        sink = CollectingUsageSink()
        registry = _registry(unauthorized, sink)
        with self.assertRaises(AuthError) as caught:
            await registry.asr("openai").transcribe(_request())
        error = caught.exception
        self.assertEqual(error.category, "auth")
        self.assertEqual(error.status_code, 401)
        self.assertFalse(error.retryable)
        rendered = f"{error} {error!r} {error.detail}"
        self.assertNotIn(API_KEY, rendered)
        self.assertNotIn("Authorization", rendered)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "error")
        self.assertEqual(sink.records[0].error_category, "auth")

        async def limited(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429, headers={"retry-after": "0"}, json={"error": {"message": "slow"}}
            )

        sink = CollectingUsageSink()
        registry = _registry(limited, sink)
        with self.assertRaises(RateLimitError) as caught:
            await registry.asr("openai").transcribe(_request())
        self.assertEqual(caught.exception.category, "rate_limit")
        self.assertEqual(caught.exception.retry_after, 0.0)
        self.assertEqual(sink.records[0].error_category, "rate_limit")

    async def test_openai_timeout_and_upstream_errors_are_classified(self):
        async def slow(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("upstream never answered", request=request)

        sink = CollectingUsageSink()
        with self.assertRaises(ProviderTimeoutError) as caught:
            await _registry(slow, sink).asr("openai").transcribe(_request())
        self.assertEqual(caught.exception.category, "timeout")
        self.assertEqual(sink.records[0].error_category, "timeout")

        async def failing(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})

        sink = CollectingUsageSink()
        with self.assertRaises(UpstreamError) as caught:
            await _registry(failing, sink).asr("openai").transcribe(_request())
        self.assertEqual(caught.exception.category, "upstream")
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(sink.records[0].error_category, "upstream")

        async def bad_json(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"not json")

        sink = CollectingUsageSink()
        with self.assertRaises(UpstreamError):
            await _registry(bad_json, sink).asr("openai").transcribe(_request())
        self.assertEqual(sink.records[0].error_category, "upstream")

    async def test_openai_cancel_short_circuits_and_records_cancelled(self):
        calls = []

        async def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json={"text": "never"})

        cancel = asyncio.Event()
        cancel.set()
        sink = CollectingUsageSink()
        with self.assertRaises(ProviderCancelledError) as caught:
            await _registry(handler, sink).asr("openai").transcribe(
                _request(cancel_event=cancel)
            )
        self.assertEqual(caught.exception.category, "cancelled")
        self.assertEqual(calls, [])
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "cancelled")

    async def test_dashscope_success_maps_frames_and_records_one_usage(self):
        socket = FakeSocket(
            [
                _event("task-started"),
                _event("result-generated", {"text": "中间结果", "sentence_end": False}),
                _event("result-generated", {"text": "你好。", "sentence_end": True}),
                _event("result-generated", {"text": "Hello.", "sentence_end": True}),
                _event("result-generated", {"text": "心跳", "sentence_end": True, "heartbeat": True}),
                _event("task-finished"),
            ]
        )
        calls = []
        sink = CollectingUsageSink()
        registry = _registry(
            lambda request: httpx.Response(500, json={}),
            sink,
            ws=self._ws(socket, calls),
        )

        result = await registry.asr("dashscope").transcribe(
            _request(provider="dashscope", base_url=DASHSCOPE_URL, model="paraformer-realtime-v2")
        )

        self.assertEqual(result.text, "你好。Hello.")
        self.assertEqual(result.provider, "dashscope")
        self.assertEqual(len(calls), 1)
        url, kwargs = calls[0]
        self.assertEqual(url, DASHSCOPE_URL)
        self.assertEqual(kwargs["additional_headers"], {"Authorization": f"Bearer {API_KEY}"})
        self.assertEqual(kwargs["open_timeout"], 10)
        self.assertEqual(kwargs["close_timeout"], 2)

        start = json.loads(socket.sent[0])
        self.assertEqual(start["header"]["action"], "run-task")
        self.assertEqual(start["payload"]["model"], "paraformer-realtime-v2")
        self.assertEqual(
            start["payload"]["parameters"],
            {"format": "pcm", "sample_rate": 16000, "language_hints": ["zh", "en"]},
        )
        audio = b"".join(part for part in socket.sent[1:-1] if isinstance(part, bytes))
        self.assertEqual(audio, pcm_of(wav_audio()))
        self.assertTrue(all(len(part) <= 3200 for part in socket.sent[1:-1] if isinstance(part, bytes)))
        self.assertEqual(json.loads(socket.sent[-1])["header"]["action"], "finish-task")

        self.assertEqual(len(sink.records), 1)
        record = sink.records[0]
        self.assertEqual(record.capability, "asr")
        self.assertEqual(record.provider, "dashscope")
        self.assertEqual(record.model, "paraformer-realtime-v2")
        self.assertEqual(record.outcome, "success")

    async def test_dashscope_task_failed_maps_auth_and_upstream(self):
        auth_socket = FakeSocket(
            [
                json.dumps(
                    {
                        "header": {
                            "event": "task-failed",
                            "error_code": "InvalidApiKey",
                            "error_message": f"bad key {API_KEY}",
                        }
                    }
                )
            ]
        )
        sink = CollectingUsageSink()
        registry = _registry(
            lambda request: httpx.Response(500, json={}), sink, ws=self._ws(auth_socket)
        )
        with self.assertRaises(AuthError) as caught:
            await registry.asr("dashscope").transcribe(
                _request(provider="dashscope", base_url=DASHSCOPE_URL)
            )
        self.assertEqual(caught.exception.category, "auth")
        rendered = f"{caught.exception} {caught.exception!r} {caught.exception.detail}"
        self.assertIn("InvalidApiKey", rendered)
        self.assertNotIn(API_KEY, rendered)
        self.assertEqual(sink.records[0].error_category, "auth")
        self.assertEqual(auth_socket.sent and json.loads(auth_socket.sent[0])["header"]["action"], "run-task")

        upstream_socket = FakeSocket(
            [
                json.dumps(
                    {
                        "header": {
                            "event": "task-failed",
                            "error_code": "InternalError",
                            "error_message": "boom",
                        }
                    }
                )
            ]
        )
        sink = CollectingUsageSink()
        registry = _registry(
            lambda request: httpx.Response(500, json={}),
            sink,
            ws=self._ws(upstream_socket),
        )
        with self.assertRaises(UpstreamError):
            await registry.asr("dashscope").transcribe(
                _request(provider="dashscope", base_url=DASHSCOPE_URL)
            )
        self.assertEqual(sink.records[0].error_category, "upstream")

    async def test_dashscope_timeout_close_and_cancel_are_classified(self):
        def timing_out(url, **kwargs):
            raise TimeoutError("handshake timed out")

        sink = CollectingUsageSink()
        registry = _registry(
            lambda request: httpx.Response(500, json={}), sink, ws=timing_out
        )
        with self.assertRaises(ProviderTimeoutError):
            await registry.asr("dashscope").transcribe(
                _request(provider="dashscope", base_url=DASHSCOPE_URL)
            )
        self.assertEqual(sink.records[0].error_category, "timeout")

        closed_socket = FakeSocket(
            [
                __import__("websockets.exceptions", fromlist=["ConnectionClosedError"]).ConnectionClosedError(
                    None, None
                )
            ]
        )
        sink = CollectingUsageSink()
        registry = _registry(
            lambda request: httpx.Response(500, json={}), sink, ws=self._ws(closed_socket)
        )
        with self.assertRaises(UpstreamError):
            await registry.asr("dashscope").transcribe(
                _request(provider="dashscope", base_url=DASHSCOPE_URL)
            )
        self.assertEqual(sink.records[0].error_category, "upstream")

        cancel = asyncio.Event()
        cancel.set()
        socket = FakeSocket([_event("task-started")])
        sink = CollectingUsageSink()
        registry = _registry(
            lambda request: httpx.Response(500, json={}), sink, ws=self._ws(socket)
        )
        with self.assertRaises(ProviderCancelledError):
            await registry.asr("dashscope").transcribe(
                _request(provider="dashscope", base_url=DASHSCOPE_URL, cancel_event=cancel)
            )
        self.assertEqual(socket.sent, [])
        self.assertEqual(sink.records[0].outcome, "cancelled")

    async def test_dashscope_normalizes_non_wav_audio_before_sending(self):
        socket = FakeSocket([_event("task-started"), _event("task-finished")])
        sink = CollectingUsageSink()
        registry = _registry(
            lambda request: httpx.Response(500, json={}), sink, ws=self._ws(socket)
        )
        # A non-WAV payload must go through FFmpeg; without it the legacy
        # visible error is preserved rather than a silent failure.
        from unittest.mock import patch

        with patch("providers.asr.base.shutil.which", return_value=None):
            with self.assertRaises(RuntimeError) as caught:
                await registry.asr("dashscope").transcribe(
                    _request(provider="dashscope", base_url=DASHSCOPE_URL, content=b"not-a-wav")
                )
        self.assertIn("FFmpeg", str(caught.exception))
        self.assertEqual(sink.records[0].outcome, "error")


class AsrReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashscope_readiness_matches_integration_registry_semantics(self):
        def registry(snapshot, secret):
            return build_registry(snapshot, lambda name: secret if name == "asr_api_key" else "")

        disabled = registry({}, "")
        status = disabled.asr_status("dashscope")
        self.assertFalse(status.enabled)
        self.assertFalse(status.ready)
        self.assertEqual(status.reason, "未开启")

        enabled = registry(
            {"integrations": {"dashscope_asr": {"enabled": True}}}, ""
        )
        status = enabled.asr_status("dashscope")
        self.assertTrue(status.enabled)
        self.assertFalse(status.ready)
        self.assertEqual(status.reason, "缺少语音转文字 API Key")

        ready = registry(
            {"integrations": {"dashscope_asr": {"enabled": True}}}, API_KEY
        )
        status = ready.asr_status("dashscope")
        self.assertTrue(status.ready)
        self.assertEqual(status.reason, "")


if __name__ == "__main__":
    unittest.main()
