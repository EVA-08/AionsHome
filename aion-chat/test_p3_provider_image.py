"""P3-T9 contract tests: the image provider capability.

Everything is offline: registries are built through ``build_registry`` with an
``httpx.MockTransport`` and a collecting ``UsageSink``.  The business-layer
tests assert that the old ``generate_image`` entry still produces the same
album result, filename shape and message attachment.
"""

from __future__ import annotations

import base64
import io
import json
import sys
import tempfile
import unittest
from contextlib import contextmanager
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import album
import image_gen
from album import AlbumStore
from providers import (
    AuthError,
    BadRequestError,
    ConfigError,
    ImageRequest,
    RateLimitError,
    TimeoutError as ProviderTimeoutError,
    UpstreamError,
    build_registry,
)
from providers.image import ImageReference
from providers.usage import CollectingUsageSink

GEMINI_SECRET = "GEMINI_IMAGE_SECRET_XYZ"
GEMINI_MODEL = "gemini-3.1-flash-lite-image"
PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def sample_image() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (12, 9), "coral").save(buffer, "PNG")
    return buffer.getvalue()


async def _no_sleep_async(*_args, **_kwargs) -> None:
    return None


def _registry(handler, sink=None, *, secret=GEMINI_SECRET):
    return build_registry(
        {},
        lambda name: secret if name == "gemini_key" else "",
        transports={
            "http": httpx.MockTransport(handler),
            "max_retries": 0,
            "sleep": _no_sleep_async,
        },
        usage_sink=sink,
    )


def _gemini_response(data: bytes = PIXEL_PNG, mime: str = "image/png") -> dict:
    return {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": mime,
                                "data": base64.b64encode(data).decode("ascii"),
                            }
                        }
                    ]
                }
            }
        ]
    }


class ImageProviderContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_gemini_success_payload_result_and_one_usage_record(self):
        requests = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json=_gemini_response())

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        provider = registry.image("gemini")
        result = await provider.generate(
            ImageRequest(prompt="draw a lantern", model=GEMINI_MODEL)
        )

        self.assertEqual(result.data, PIXEL_PNG)
        self.assertEqual(result.mime_type, "image/png")
        self.assertEqual(result.output_format, "png")
        self.assertTrue(provider.capabilities.supports_output("png"))
        self.assertFalse(provider.capabilities.supports_gif)

        sent = requests[0]
        self.assertEqual(sent.url.params["key"], GEMINI_SECRET)
        self.assertIn(f"/models/{GEMINI_MODEL}:generateContent", sent.url.path)
        payload = json.loads(sent.content)
        self.assertEqual(payload["contents"][0]["parts"], [{"text": "draw a lantern"}])
        self.assertEqual(
            payload["generationConfig"], {"responseModalities": ["IMAGE", "TEXT"]}
        )
        self.assertTrue(payload["safetySettings"])

        self.assertEqual(len(sink.records), 1)
        record = sink.records[0]
        self.assertEqual(record.capability, "image")
        self.assertEqual(record.provider, "gemini")
        self.assertEqual(record.model, GEMINI_MODEL)
        self.assertEqual(record.outcome, "success")

    async def test_gemini_references_keep_inline_labels_and_mime(self):
        requests = []
        with tempfile.TemporaryDirectory() as tmpdir:
            anchor = Path(tmpdir) / "anchor.png"
            anchor.write_bytes(b"anchor-bytes")

            async def handler(request: httpx.Request) -> httpx.Response:
                requests.append(request)
                return httpx.Response(200, json=_gemini_response())

            registry = _registry(handler)
            reference = ImageReference(
                path=str(anchor),
                name="Aion",
                label_inline="下面的参考照片对应人物：Aion。",
                label_indexed="参考图 1 对应人物：Aion。",
                mime_type="image/png",
            )
            await registry.image("gemini").generate(
                ImageRequest(
                    prompt="portrait",
                    model=GEMINI_MODEL,
                    references=(reference,),
                )
            )

        parts = json.loads(requests[0].content)["contents"][0]["parts"]
        self.assertEqual(parts[0], {"text": "portrait"})
        self.assertEqual(parts[1], {"text": "下面的参考照片对应人物：Aion。"})
        self.assertEqual(parts[2]["inlineData"]["mimeType"], "image/png")
        self.assertEqual(
            base64.b64decode(parts[2]["inlineData"]["data"]), b"anchor-bytes"
        )

    async def test_openai_generations_decodes_base64(self):
        requests = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={"data": [{"b64_json": base64.b64encode(sample_image()).decode()}]},
            )

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        result = await registry.image("openai_api").generate(
            ImageRequest(
                prompt="draw dog",
                model="MiniMax-H3-Image",
                base_url="https://relay.invalid/v1",
                api_key="relay-secret",
            )
        )

        self.assertEqual(result.data, sample_image())
        self.assertEqual(result.mime_type, "image/png")
        request = requests[0]
        self.assertEqual(str(request.url), "https://relay.invalid/v1/images/generations")
        self.assertEqual(request.headers["authorization"], "Bearer relay-secret")
        self.assertEqual(
            json.loads(request.content),
            {"model": "MiniMax-H3-Image", "prompt": "draw dog", "n": 1},
        )
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].provider, "openai_api")

    async def test_openai_edits_send_numbered_labels_and_reference_files(self):
        requests = []
        with tempfile.TemporaryDirectory() as tmpdir:
            paths = []
            for index, name in enumerate(("角色甲", "角色乙")):
                path = Path(tmpdir) / f"{index}.png"
                path.write_bytes(name.encode("utf-8"))
                paths.append(path)

            async def handler(request: httpx.Request) -> httpx.Response:
                requests.append(request)
                return httpx.Response(
                    200,
                    json={"data": [{"b64_json": base64.b64encode(sample_image()).decode()}]},
                )

            references = tuple(
                ImageReference(
                    path=str(path),
                    name=name,
                    label_inline="inline label",
                    label_indexed=f"参考图 {index} 对应人物：{name}。",
                    mime_type="image/png",
                )
                for index, (path, name) in enumerate(zip(paths, ("角色甲", "角色乙")), 1)
            )
            await _registry(handler).image("openai_api").generate(
                ImageRequest(
                    prompt="两人喝茶",
                    model="gpt-image-2.6-flare",
                    base_url="https://relay.invalid/v1",
                    api_key="relay-secret",
                    references=references,
                )
            )

        request = requests[0]
        self.assertEqual(request.url.path, "/v1/images/edits")
        mime = BytesParser(policy=default).parsebytes(
            ("Content-Type: " + request.headers["content-type"] + "\r\n\r\n").encode()
            + request.content
        )
        fields, files = {}, []
        for part in mime.iter_parts():
            name = part.get_param("name", header="content-disposition")
            value = part.get_payload(decode=True)
            if part.get_filename():
                files.append((name, value))
            else:
                fields[name] = value.decode("utf-8")
        self.assertEqual(
            files,
            [
                ("image[]", "角色甲".encode("utf-8")),
                ("image[]", "角色乙".encode("utf-8")),
            ],
        )
        self.assertIn("参考图 1 对应人物：角色甲。", fields["prompt"])
        self.assertIn("参考图 2 对应人物：角色乙。", fields["prompt"])
        self.assertTrue(fields["prompt"].endswith("两人喝茶"))

    async def test_xai_edits_send_json_image_objects(self):
        requests = []
        with tempfile.TemporaryDirectory() as tmpdir:
            references = []
            for index in (1, 2):
                path = Path(tmpdir) / f"anchor-{index}.png"
                path.write_bytes(sample_image())
                references.append(
                    ImageReference(
                        path=str(path),
                        label_indexed=f"参考图 {index}。",
                        mime_type="image/png",
                    )
                )

            async def handler(request: httpx.Request) -> httpx.Response:
                requests.append(request)
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"b64_json": base64.b64encode(sample_image()).decode()}
                        ]
                    },
                )

            await _registry(handler).image("openai_api").generate(
                ImageRequest(
                    prompt="两人喝茶",
                    model="grok-imagine-image-2.0",
                    base_url="https://api.x.ai/v1/images/generations",
                    api_key="xai-secret",
                    references=tuple(references),
                )
            )

        request = requests[0]
        self.assertEqual(request.url.path, "/v1/images/edits")
        payload = json.loads(request.content)
        self.assertEqual(payload["model"], "grok-imagine-image-2.0")
        self.assertEqual(payload["n"], 1)
        self.assertEqual(len(payload["images"]), 2)
        self.assertEqual(payload["images"][0]["type"], "image_url")
        self.assertTrue(
            payload["images"][0]["url"].startswith("data:image/png;base64,")
        )
        self.assertIn("参考图 1。", payload["prompt"])
        self.assertTrue(payload["prompt"].endswith("两人喝茶"))

    async def test_gif_capability_and_frame_parameters(self):
        requests = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "output_format": "gif",
                    "data": [{"b64_json": base64.b64encode(b"GIF89a").decode()}],
                },
            )

        registry = _registry(handler)
        provider = registry.image("openai_api")
        self.assertTrue(provider.capabilities.supports_gif)
        self.assertIn("gpt-image-2.6-flare", provider.capabilities.gif_models)

        result = await provider.generate(
            ImageRequest(
                prompt="blink",
                model="gpt-image-2.6-flare",
                base_url="https://relay.invalid/v1",
                api_key="relay-secret",
                output_format="gif",
            )
        )
        self.assertEqual(result.mime_type, "image/gif")
        fields = json.loads(requests[0].content)
        self.assertEqual(fields["output_format"], "gif")
        self.assertEqual(fields["frame_count"], 9)
        self.assertEqual(fields["frame_duration_ms"], 200)
        self.assertEqual(fields["size"], "auto")

    async def test_openai_chat_completions_markdown_image(self):
        requests = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            encoded = base64.b64encode(sample_image()).decode()
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": f"![img](data:image/png;base64,{encoded})"}}
                    ]
                },
            )

        result = await _registry(handler).image("openai_api").generate(
            ImageRequest(
                prompt="draw cat",
                model="relay-chat-model",
                base_url="https://relay.invalid/v1",
                api_key="relay-secret",
            )
        )
        self.assertEqual(result.data, sample_image())
        request = requests[0]
        self.assertEqual(request.url.path, "/v1/chat/completions")
        content = json.loads(request.content)["messages"][0]["content"]
        self.assertEqual(content, [{"type": "text", "text": "draw cat"}])

    async def test_official_openai_stream_retries_once_and_decodes_completed_event(self):
        calls = []
        final = base64.b64encode(sample_image()).decode()

        async def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if len(calls) == 1:
                raise httpx.RemoteProtocolError("dropped", request=request)
            events = (
                "data: " + json.dumps({"type": "image_generation.partial_image",
                                       "b64_json": "cGFydGlhbA=="}) + "\n\n"
                "data: " + json.dumps({"type": "image_generation.completed",
                                       "b64_json": final}) + "\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=events.encode(),
            )

        result = await _registry(handler).image("openai_api").generate(
            ImageRequest(
                prompt="draw moon",
                model="gpt-image-2.6-flare",
                base_url="https://api.openai.com/v1",
                api_key="openai-secret",
            )
        )
        self.assertEqual(result.data, sample_image())
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1].extensions["timeout"]["read"], 90)
        self.assertEqual(
            json.loads(calls[1].content),
            {
                "model": "gpt-image-2.6-flare",
                "prompt": "draw moon",
                "n": 1,
                "stream": True,
                "partial_images": 2,
            },
        )

    async def test_official_openai_stream_falls_back_to_a_json_body(self):
        calls = []

        async def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={"data": [{"b64_json": base64.b64encode(sample_image()).decode()}]},
            )

        result = await _registry(handler).image("openai_api").generate(
            ImageRequest(
                prompt="draw moon",
                model="gpt-image-2.6-flare",
                base_url="https://api.openai.com/v1",
                api_key="openai-secret",
            )
        )
        self.assertEqual(result.data, sample_image())
        self.assertEqual(len(calls), 1)

    async def test_auth_rate_limit_timeout_and_upstream_are_normalized(self):
        cases = [
            (401, AuthError, "auth", False),
            (403, AuthError, "auth", False),
            (429, RateLimitError, "rate_limit", True),
            (503, UpstreamError, "upstream", True),
            (400, BadRequestError, "bad_request", False),
        ]
        for status, error_type, category, retryable in cases:
            with self.subTest(status=status):
                async def handler(request: httpx.Request, _status=status):
                    return httpx.Response(
                        _status,
                        json={"error": {"message": f"failure with {GEMINI_SECRET}"}},
                    )

                sink = CollectingUsageSink()
                registry = _registry(handler, sink)
                with self.assertRaises(error_type) as caught:
                    await registry.image("gemini").generate(
                        ImageRequest(prompt="x", model=GEMINI_MODEL)
                    )
                error = caught.exception
                self.assertEqual(error.category, category)
                self.assertEqual(error.status_code, status)
                self.assertEqual(error.retryable, retryable)
                rendered = f"{error} {error!r} {error.detail}"
                self.assertNotIn(GEMINI_SECRET, rendered)
                self.assertEqual(len(sink.records), 1)
                self.assertEqual(sink.records[0].outcome, "error")
                self.assertEqual(sink.records[0].error_category, category)

    async def test_timeout_is_classified_and_secret_free(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("upstream never answered", request=request)

        sink = CollectingUsageSink()
        registry = _registry(handler, sink)
        with self.assertRaises(ProviderTimeoutError) as caught:
            await registry.image("openai_api").generate(
                ImageRequest(
                    prompt="x",
                    model="MiniMax-H3-Image",
                    base_url="https://relay.invalid/v1",
                    api_key="relay-secret",
                )
            )
        error = caught.exception
        self.assertEqual(error.category, "timeout")
        self.assertTrue(error.retryable)
        self.assertNotIn("relay-secret", f"{error} {error!r} {error.detail}")
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].error_category, "timeout")

    async def test_rejection_code_is_preserved_without_raw_body(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "moderation_blocked",
                        "message": "private prompt and relay-secret",
                    }
                },
            )

        registry = _registry(handler)
        with self.assertRaises(BadRequestError) as caught:
            await registry.image("openai_api").generate(
                ImageRequest(
                    prompt="private prompt",
                    model="gpt-image-2.6-flare",
                    base_url="https://relay.invalid/v1",
                    api_key="relay-secret",
                )
            )
        error = caught.exception
        self.assertEqual(error.code, "moderation_blocked")
        self.assertNotIn("relay-secret", f"{error} {error!r} {error.detail}")

    async def test_missing_credentials_are_config_errors(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("missing config must not reach the transport")

        registry = _registry(handler, secret="")
        with self.assertRaises(ConfigError):
            await registry.image("gemini").generate(
                ImageRequest(prompt="x", model=GEMINI_MODEL)
            )

        registry = _registry(handler)
        with self.assertRaises(ConfigError):
            await registry.image("openai_api").generate(
                ImageRequest(prompt="x", model="m", base_url="https://relay.invalid/v1")
            )

    async def test_no_silent_cross_provider_fallback(self):
        calls = []

        async def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(503, json={"error": {"message": "overloaded"}})

        registry = _registry(handler)
        with self.assertRaises(UpstreamError):
            await registry.image("openai_api").generate(
                ImageRequest(
                    prompt="x",
                    model="MiniMax-H3-Image",
                    base_url="https://relay.invalid/v1",
                    api_key="relay-secret",
                )
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].url.host, "relay.invalid")


@contextmanager
def _preset_env(presets, *, provider="existing", active_id="default"):
    data = {
        "image_gen_provider": provider,
        "image_gen_api_presets": [
            {key: value for key, value in item.items() if key != "api_key"}
            for item in presets
        ],
        "image_gen_active_preset_id": active_id,
    }
    keys = {
        f"image_gen_api_presets.{item['id']}.api_key": item.get("api_key", "")
        for item in presets
    }
    with patch.object(image_gen, "SETTINGS", data), patch(
        "image_gen.get_secret", side_effect=lambda name: keys.get(name, "")
    ), patch(
        "image_gen.get_key",
        side_effect=lambda provider: "gem-secret" if provider == "gemini" else "",
    ):
        yield data


class ImageBusinessEquivalenceTests(unittest.IsolatedAsyncioTestCase):
    async def _run_with_album(self, registry, coroutine_factory):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AlbumStore(Path(tmp.name))
        with (
            patch.object(image_gen, "_runtime_image_registry", lambda: registry),
            patch("album.get_album_store", return_value=store),
        ):
            result = await coroutine_factory()
        saved = store.images_dir / Path(result).name
        self.assertTrue(saved.is_file())
        return result, saved.read_bytes(), store

    async def test_gemini_entry_keeps_album_filename_and_attachment_shape(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_gemini_response())

        registry = _registry(handler)
        with _preset_env([], provider="gemini"):
            result, data, store = await self._run_with_album(
                registry, lambda: image_gen.generate_image("draw a tiny lantern")
            )

        self.assertTrue(result.startswith("album/"))
        self.assertEqual(data, PIXEL_PNG)
        self.assertEqual(store.list_photos()["photos"][0]["prompt"], "draw a tiny lantern")
        attachment = image_gen.generated_image_attachment(result)
        self.assertEqual(attachment["type"], "image")
        self.assertEqual(attachment["url"], f"/uploads/{result}")

    async def test_openai_entry_keeps_album_filename_and_attachment_shape(self):
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"data": [{"b64_json": base64.b64encode(sample_image()).decode()}]},
            )

        registry = _registry(handler)
        preset = {
            "id": "default",
            "name": "Relay",
            "base_url": "https://relay.invalid/v1",
            "api_key": "relay-secret",
            "model": "gpt-image-2.6-flare",
        }
        with _preset_env([preset]):
            result, data, store = await self._run_with_album(
                registry, lambda: image_gen.generate_image("draw a dog")
            )

        self.assertTrue(result.startswith("album/"))
        self.assertEqual(data, sample_image())
        self.assertEqual(store.list_photos()["photos"][0]["model"], "gpt-image-2.6-flare")
        attachment = image_gen.generated_image_attachment(result)
        self.assertEqual(attachment["url"], f"/uploads/{result}")

    async def test_openai_failure_does_not_fall_back_to_gemini(self):
        calls = []

        async def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(500, json={"error": {"message": "boom"}})

        registry = _registry(handler)
        preset = {
            "id": "default",
            "name": "Relay",
            "base_url": "https://relay.invalid/v1",
            "api_key": "relay-secret",
            "model": "gpt-image-2.6-flare",
        }
        with _preset_env([preset]), patch.object(
            image_gen, "_runtime_image_registry", lambda: registry
        ):
            result = await image_gen.generate_image("draw a dog")

        self.assertIsNone(result)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].url.host, "relay.invalid")

    async def test_gif_rejection_happens_before_any_provider_call(self):
        calls = []

        async def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json=_gemini_response())

        registry = _registry(handler)
        with _preset_env([], provider="gemini"), patch.object(
            image_gen, "_runtime_image_registry", lambda: registry
        ):
            with self.assertRaises(ValueError) as caught:
                await image_gen.generate_image(
                    "draw", provider="gemini", output_format="gif", raise_errors=True
                )
        self.assertIn("不支持 GIF", str(caught.exception))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
