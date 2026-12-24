"""P3-T10 contract tests: Codex and Flow AI image adapters.

Everything here is offline.  The Registry is built through ``build_registry``
with an injected ``cli`` event-stream factory, so no test starts Codex or agy,
opens a socket, or reads the real data directory.
"""

from __future__ import annotations

import asyncio
import base64
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import image_gen
from album import AlbumStore
from providers import (
    BadRequestError,
    ConfigError,
    ImageRequest,
    UpstreamError,
    build_registry,
)
from providers.cli import CliEvent, CliRequest, CliTransportError
from providers.image import ImageReference
from providers.image.codex import CodexImageProvider
from providers.image.flowai import FlowAIImageProvider
from providers.usage import CollectingUsageSink

PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
ENABLED = {
    "integrations": {
        "codex_image": {"enabled": True},
        "flowwall_image": {"enabled": True},
    }
}


def _registry(factory, sink, *, snapshot=None, codex_image=None, flowai_image=None):
    return build_registry(
        snapshot or ENABLED,
        lambda _name: "",
        transports={
            "http": httpx.MockTransport(lambda request: httpx.Response(500)),
            "max_retries": 0,
            "cli": factory,
            "codex_image": codex_image or {},
            "flowai_image": flowai_image or {},
        },
        usage_sink=sink,
    )


def _codex_options(tmp, *, semaphore=None, backup_delay=0.02, timeout=2.0):
    return {
        "script_provider": lambda: "codex.js",
        "command_builder": lambda workspace, use_http: (
            "codex-image-http" if use_http else "codex-image-default",
        ),
        "environment_builder": lambda: {"CODEX_HOME": str(tmp)},
        "semaphore_factory": (lambda: semaphore) if semaphore is not None else (
            lambda: asyncio.Semaphore(2)
        ),
        "timeout_provider": lambda: timeout,
        "backup_delay_provider": lambda: backup_delay,
    }


def _image_event(data: bytes = PIXEL_PNG) -> CliEvent:
    return CliEvent(
        "image",
        image={
            "status": "completed",
            "result": base64.b64encode(data).decode("ascii"),
        },
    )


def _request(model: str = "codex/image-generation", **kwargs) -> ImageRequest:
    return ImageRequest(prompt="draw a lantern", model=model, **kwargs)


class CodexImageContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_returns_bytes_progress_and_one_usage_record(self):
        seen = []

        async def factory(request):
            seen.append(request)
            yield CliEvent("image_started")
            yield _image_event()
            yield CliEvent("exit", exit_code=0)

        progress = []
        sink = CollectingUsageSink()
        with tempfile.TemporaryDirectory() as tmp:
            anchor = Path(tmp) / "anchor.png"
            anchor.write_bytes(b"anchor-bytes")
            registry = _registry(
                factory, sink, codex_image=_codex_options(tmp)
            )
            result = await registry.image("codex").generate(
                _request(
                    references=(
                        ImageReference(
                            path=str(anchor),
                            name="Aion",
                            kind="character",
                            label_indexed="参考图 1 对应人物：Aion。",
                        ),
                    )
                ),
                progress.append,
            )

        self.assertEqual(result.data, PIXEL_PNG)
        self.assertEqual(result.mime_type, "image/png")
        self.assertEqual(result.output_format, "png")
        self.assertEqual(result.model, "codex/image-generation")
        self.assertEqual(seen[0].provider, "codex_image")
        self.assertTrue(seen[0].image_results)
        self.assertEqual(seen[0].reasoning_summary, "none")
        self.assertIn("参考图 1 对应人物：Aion。", seen[0].prompt)
        self.assertEqual(seen[0].image_paths, (str(anchor.resolve()),))
        self.assertIn({"type": "image_started"}, progress)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].provider, "codex")
        self.assertEqual(sink.records[0].model, "codex/image-generation")
        self.assertEqual(sink.records[0].outcome, "success")

    async def test_backup_attempt_starts_after_delay_and_first_success_wins(self):
        closed = []
        attempts = []

        async def factory(request):
            attempt = len(attempts) + 1
            attempts.append(attempt)
            try:
                if attempt == 1:
                    yield CliEvent("image_started")
                    await asyncio.Event().wait()
                else:
                    yield _image_event()
            finally:
                closed.append(attempt)

        sink = CollectingUsageSink()
        with tempfile.TemporaryDirectory() as tmp:
            registry = _registry(
                factory,
                sink,
                codex_image=_codex_options(tmp, backup_delay=0.02, timeout=2.0),
            )
            result = await registry.image("codex").generate(_request())

        self.assertEqual(result.data, PIXEL_PNG)
        self.assertEqual(attempts, [1, 2])
        self.assertCountEqual(closed, [1, 2])
        self.assertEqual(len(sink.records), 1)

    async def test_failure_is_upstream_and_never_switches_route(self):
        calls = []

        async def factory(request):
            calls.append(request)
            raise CliTransportError("upstream", "provider exploded")
            yield  # pragma: no cover - keeps this an async generator

        sink = CollectingUsageSink()
        with tempfile.TemporaryDirectory() as tmp:
            registry = _registry(factory, sink, codex_image=_codex_options(tmp))
            with self.assertRaises(UpstreamError) as caught:
                await registry.image("codex").generate(_request())

        self.assertIn("provider exploded", str(caught.exception))
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "error")
        self.assertEqual(sink.records[0].error_category, "upstream")

    async def test_missing_cli_and_login_dir_are_config_errors(self):
        async def factory(request):  # pragma: no cover - must not be reached
            yield _image_event()

        sink = CollectingUsageSink()
        with tempfile.TemporaryDirectory() as tmp:
            registry = _registry(
                factory,
                sink,
                codex_image={**_codex_options(tmp), "script_provider": lambda: None},
            )
            with self.assertRaises(ConfigError) as caught:
                await registry.image("codex").generate(_request())
            self.assertIn("未找到 Codex CLI", str(caught.exception))
            self.assertEqual(caught.exception.category, "config")

            registry = _registry(
                factory,
                sink,
                codex_image={
                    **_codex_options(tmp),
                    "environment_builder": lambda: {"CODEX_HOME": str(Path(tmp) / "missing")},
                },
            )
            with self.assertRaises(ConfigError) as caught:
                await registry.image("codex").generate(_request())
            self.assertIn("登录目录", str(caught.exception))

        self.assertEqual(len(sink.records), 2)
        self.assertTrue(all(r.outcome == "error" for r in sink.records))

    async def test_cancel_closes_stream_and_releases_the_concurrency_slot(self):
        started = asyncio.Event()
        closed = asyncio.Event()
        call_count = 0

        async def factory(request):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                try:
                    yield CliEvent("image_started")
                    started.set()
                    await asyncio.Event().wait()
                finally:
                    closed.set()
            else:
                yield _image_event()

        sink = CollectingUsageSink()
        with tempfile.TemporaryDirectory() as tmp:
            provider = _registry(
                factory,
                sink,
                codex_image=_codex_options(
                    tmp, semaphore=asyncio.Semaphore(1), timeout=5.0
                ),
            ).image("codex")

            task = asyncio.create_task(provider.generate(_request()))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(closed.wait(), 2)
            self.assertEqual(sink.records[0].outcome, "cancelled")

            # The single slot must be free again.
            result = await asyncio.wait_for(provider.generate(_request()), 2)
            self.assertEqual(result.data, PIXEL_PNG)
            self.assertEqual(len(sink.records), 2)

    async def test_reference_compression_preserves_order_and_originals(self):
        sent = []
        sizes = []
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            rng = random.Random(10)
            paths = [root / "portrait.png", root / "transparent.png", root / "tiny.png"]
            for mode, path in zip(("RGB", "RGBA"), paths):
                Image.frombytes(mode, (700, 500), rng.randbytes(700 * 500 * len(mode))).save(path)
            paths[-1].write_bytes(PIXEL_PNG)
            originals = [path.read_bytes() for path in paths]

            async def factory(request):
                sent.extend(Path(path) for path in request.image_paths)
                sizes.extend(path.stat().st_size for path in sent)
                for path in sent:
                    self.assertTrue(path.is_file())
                self.assertTrue(Image.open(sent[1]).getbands()[-1] == "A")
                yield _image_event()

            with tempfile.TemporaryDirectory() as workspace:
                registry = _registry(
                    factory,
                    CollectingUsageSink(),
                    codex_image=_codex_options(workspace),
                )
                references = tuple(
                    ImageReference(path=str(path), name=path.stem)
                    for path in paths
                )
                await registry.image("codex").generate(
                    _request(references=references)
                )

            self.assertEqual(len(sent), 3)
            self.assertNotEqual(sent[0], paths[0])
            self.assertNotEqual(sent[1], paths[1])
            self.assertEqual(sent[2], paths[2])
            self.assertTrue(all(size < 500_000 for size in sizes[:2]))
            self.assertEqual(originals, [path.read_bytes() for path in paths])
            self.assertFalse(any(path.exists() for path in sent[:2]))


class FlowAIImageContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_forwards_job_metadata_progress_and_one_usage_record(self):
        seen = []
        jobs = []

        async def on_job(job_id):
            jobs.append(job_id)

        async def factory(request):
            seen.append(request)
            await request.metadata["on_flow_job"]("job-1")
            yield CliEvent("status", text="submitted:job-1")
            yield CliEvent(
                "image", image={"data": PIXEL_PNG, "mime_type": "image/png"}
            )

        progress = []
        sink = CollectingUsageSink()
        registry = _registry(factory, sink)
        result = await registry.image("flowai").generate(
            ImageRequest(
                prompt="two friends",
                model="gpt_image2_5_flare",
                references=(
                    ImageReference(
                        path="anchor-1.png",
                        name="Aion",
                        label_indexed="参考图 1 对应人物：Aion。",
                    ),
                ),
                metadata={"flow_job_id": "resume-ticket", "on_flow_job": on_job},
            ),
            progress.append,
        )

        self.assertEqual(result.data, PIXEL_PNG)
        self.assertEqual(result.model, "flowai/gpt_image2_5_flare")
        self.assertEqual(jobs, ["job-1"])
        self.assertEqual(seen[0].provider, "flowai_image")
        self.assertEqual(seen[0].model, "gpt_image2_5_flare")
        self.assertEqual(seen[0].metadata["flow_job_id"], "resume-ticket")
        self.assertIs(seen[0].metadata["on_flow_job"], on_job)
        self.assertIn("参考图 1 对应人物：Aion。", seen[0].prompt)
        self.assertIn({"type": "status", "text": "submitted:job-1"}, progress)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].provider, "flowai")
        self.assertEqual(sink.records[0].model, "gpt_image2_5_flare")
        self.assertEqual(sink.records[0].outcome, "success")

    async def test_per_model_reference_limits_come_from_capabilities(self):
        calls = []

        async def factory(request):
            calls.append(request)
            yield CliEvent("image", image={"data": PIXEL_PNG})

        sink = CollectingUsageSink()
        provider = _registry(factory, sink).image("flowai")
        self.assertEqual(provider.capabilities_for_model("gpt_image2_5_flare").max_references, 16)
        self.assertEqual(provider.capabilities_for_model("seedream_5_5").max_references, 10)
        self.assertIsNone(provider.capabilities_for_model("future_model").max_references)

        references = tuple(ImageReference(path=f"r{i}.png") for i in range(17))
        with self.assertRaises(BadRequestError) as caught:
            await provider.generate(
                ImageRequest(prompt="x", model="gpt_image2_5_flare", references=references)
            )
        self.assertEqual(caught.exception.code, "reference_limit")
        self.assertIn("16", str(caught.exception))
        self.assertEqual(calls, [])
        self.assertEqual(sink.records[0].error_category, "bad_request")

        eleven = tuple(ImageReference(path=f"r{i}.png") for i in range(11))
        with self.assertRaises(BadRequestError) as caught:
            await provider.generate(
                ImageRequest(prompt="x", model="seedream_5_5", references=eleven)
            )
        self.assertIn("10", str(caught.exception))
        self.assertEqual(calls, [])

    async def test_failure_is_upstream_and_never_switches_route(self):
        calls = []

        async def factory(request):
            calls.append(request)
            raise ValueError("Flow AI 生图任务失败，可重新生成")
            yield  # pragma: no cover - keeps this an async generator

        sink = CollectingUsageSink()
        provider = _registry(factory, sink).image("flowai")
        with self.assertRaises(UpstreamError) as caught:
            await provider.generate(
                ImageRequest(prompt="x", model="gpt_image2_5_flare")
            )
        self.assertIn("任务失败", str(caught.exception))
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(sink.records), 1)
        self.assertEqual(sink.records[0].outcome, "error")

    async def test_login_failure_is_a_config_error(self):
        async def factory(request):
            raise CliTransportError(
                "config", "请在本机 Codex 重新登录 Flow AI（flowwall）"
            )
            yield  # pragma: no cover - keeps this an async generator

        sink = CollectingUsageSink()
        provider = _registry(factory, sink).image("flowai")
        with self.assertRaises(ConfigError) as caught:
            await provider.generate(
                ImageRequest(prompt="x", model="gpt_image2_5_flare")
            )
        self.assertEqual(caught.exception.category, "config")
        self.assertIn("登录", str(caught.exception))
        self.assertEqual(sink.records[0].error_category, "config")

    async def test_cancel_closes_stream_and_records_cancelled(self):
        started = asyncio.Event()
        closed = asyncio.Event()

        async def factory(request):
            try:
                yield CliEvent("status", text="submitted:job-1")
                started.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        sink = CollectingUsageSink()
        provider = _registry(factory, sink).image("flowai")
        task = asyncio.create_task(
            provider.generate(ImageRequest(prompt="x", model="gpt_image2_5_flare"))
        )
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(closed.wait(), 2)
        self.assertEqual(sink.records[0].outcome, "cancelled")


class CliImageTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_codex_default_transport_maps_image_events_only_when_requested(self):
        import codex_app_server

        async def fake_stream(*args, image_results=False, **kwargs):
            self.assertTrue(image_results)
            from codex_app_server import CodexAppServerEvent

            yield CodexAppServerEvent("image_started")
            yield CodexAppServerEvent("image", image={"status": "completed"})
            yield CodexAppServerEvent("completed")

        with patch.object(codex_app_server, "stream_codex_app_server", fake_stream):
            events = [
                event
                async for event in providers_cli_stream(
                    CliRequest(provider="codex_cli", image_results=True)
                )
            ]
        self.assertEqual(
            [event.kind for event in events],
            ["image_started", "image", "exit"],
        )

    async def test_image_providers_are_registered_and_import_without_config(self):
        import subprocess

        code = (
            "import sys;"
            f"sys.path.insert(0, r'{ROOT}');"
            "import providers;"
            "import providers.image.codex, providers.image.flowai;"
            "assert 'config' not in sys.modules, 'config imported';"
            "assert 'codex_image_gen' not in sys.modules, 'codex_image_gen imported';"
            "assert 'flowai_image_gen' not in sys.modules, 'flowai_image_gen imported';"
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

        sink = CollectingUsageSink()

        async def factory(request):
            yield _image_event()

        registry = build_registry(ENABLED, lambda _name: "", transports={"cli": factory}, usage_sink=sink)
        self.assertIsInstance(registry._image_adapters["codex"], CodexImageProvider)
        self.assertIsInstance(registry._image_adapters["flowai"], FlowAIImageProvider)


async def providers_cli_stream(request):
    """Small wrapper so the test can import the real default factory lazily."""
    from providers.cli import CliTransport

    async for event in CliTransport().stream(request):
        yield event


class ImageBusinessIntegrationTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_codex_generate_image_saves_album_and_attachment(self):
        async def factory(request):
            yield _image_event()

        sink = CollectingUsageSink()
        with tempfile.TemporaryDirectory() as workspace:
            registry = _registry(
                factory, sink, codex_image=_codex_options(workspace)
            )
            with patch.object(
                image_gen, "SETTINGS", {"image_gen_provider": "codex"}
            ):
                result, data, store = await self._run_with_album(
                    registry, lambda: image_gen.generate_image("draw a tiny lantern")
                )

        self.assertTrue(result.startswith("album/"))
        self.assertEqual(data, PIXEL_PNG)
        self.assertEqual(
            store.list_photos()["photos"][0]["model"], "codex/image-generation"
        )
        attachment = image_gen.generated_image_attachment(result)
        self.assertEqual(attachment["url"], f"/uploads/{result}")
        self.assertEqual(len(sink.records), 1)

    async def test_flowai_generate_image_forwards_job_callback_and_saves(self):
        jobs = []

        async def on_job(job_id):
            jobs.append(job_id)

        async def factory(request):
            await request.metadata["on_flow_job"]("job-42")
            yield CliEvent("image", image={"data": PIXEL_PNG})

        registry = _registry(factory, CollectingUsageSink())
        with patch.object(
            image_gen,
            "SETTINGS",
            {"image_gen_provider": "flowai", "flowai_image_model": "seedream_5_5"},
        ):
            result, data, store = await self._run_with_album(
                registry,
                lambda: image_gen.generate_image(
                    "draw a fox", flow_job_id=None, on_flow_job=on_job
                ),
            )

        self.assertEqual(jobs, ["job-42"])
        self.assertEqual(data, PIXEL_PNG)
        self.assertEqual(store.list_photos()["photos"][0]["model"], "flowai/seedream_5_5")

    async def test_cli_failure_returns_none_without_falling_back_to_gemini(self):
        calls = []

        async def factory(request):
            calls.append(request)
            raise CliTransportError("upstream", "boom")
            yield  # pragma: no cover - keeps this an async generator

        sink = CollectingUsageSink()
        with tempfile.TemporaryDirectory() as workspace:
            registry = _registry(
                factory, sink, codex_image=_codex_options(workspace)
            )
            with (
                patch.object(image_gen, "SETTINGS", {"image_gen_provider": "codex"}),
                patch.object(image_gen, "_runtime_image_registry", lambda: registry),
                patch.object(
                    image_gen,
                    "_generate_gemini_image",
                    side_effect=AssertionError("must not fall back"),
                ) as gemini,
            ):
                result = await image_gen.generate_image("draw a dog")

        self.assertIsNone(result)
        self.assertEqual(len(calls), 1)
        gemini.assert_not_called()
        self.assertEqual(sink.records[0].outcome, "error")


if __name__ == "__main__":
    unittest.main()
