import unittest
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import config
import flowai_image_gen as flowai
import chatroom_image_retry as retry
import image_gen
from providers.image import flowai_session
from routes import settings


@pytest.fixture(autouse=True)
def _enable_flowwall_image_integration(monkeypatch):
    """These tests exercise generation, not the integration switch."""
    monkeypatch.setattr(flowai, "integration_enabled", lambda _name: True)


class FlowImageTests(unittest.IsolatedAsyncioTestCase):
    async def test_settings_and_dispatch_presets_and_custom_id(self):
        from providers.image.contracts import ImageResult
        from providers.image.flowai import FlowAIImageProvider

        with tempfile.TemporaryDirectory() as td, \
                patch.object(config, 'DATA_DIR', Path(td)), \
                patch.object(settings.manager, 'broadcast', new_callable=AsyncMock), \
                patch.object(FlowAIImageProvider, 'generate', new_callable=AsyncMock) as generate, \
                patch.object(image_gen, 'save_generated_image', new_callable=AsyncMock) as save:
            config.reload_settings()
            generate.return_value = ImageResult(data=b'image')
            save.return_value = 'album/test.jpg'
            for model in ('gpt_image2_5_flare', 'seedream_5_5', 'future_image_v1'):
                await settings.update_settings(settings.SettingsUpdate(image_gen_provider='flowai', flowai_image_model=f' {model} '))
                self.assertEqual((await settings.get_settings())['flowai_image_model'], model)
                path = await image_gen.generate_image('scene', False, 'connor')
                self.assertEqual(path, 'album/test.jpg')
                self.assertEqual(generate.await_args.args[0].model, model)
            await settings.update_settings(settings.SettingsUpdate(image_gen_provider='codex'))
            self.assertEqual(
                config.config_snapshot_flat()['flowai_image_model'], 'future_image_v1'
            )

    async def test_group_retry_resumes_only_the_selected_models_job(self):
        from providers.image.contracts import ImageResult
        from providers.image.flowai import FlowAIImageProvider

        snapshots = []
        seen = []

        async def remember(payload):
            snapshots.append(payload)

        async def fake_generate(self, request, progress=None):
            model = request.model
            flow_job_id = request.metadata.get('flow_job_id')
            seen.append((model, flow_job_id))
            if not flow_job_id:
                await request.metadata['on_flow_job'](f'job-{model}')
                raise TimeoutError()
            return ImageResult(data=b'completed')

        with patch.object(image_gen, "SETTINGS", {'image_gen_provider': 'flowai', 'flowai_image_model': 'seedream_5_5'}), \
                patch.object(retry, "SETTINGS", {'image_gen_provider': 'flowai'}), \
                patch('system_logs._publish', new_callable=AsyncMock), \
                patch.object(FlowAIImageProvider, 'generate', fake_generate), \
                patch.object(image_gen, 'save_generated_image', new_callable=AsyncMock, return_value='album/completed.jpg'):
            payload = await retry.snapshot('scene', [], False, 'connor')
            with self.assertRaises(TimeoutError):
                await retry.generate(payload, on_snapshot=remember)
            with patch.object(image_gen, "SETTINGS", {'image_gen_provider': 'flowai', 'flowai_image_model': 'gpt_image2_5_flare'}):
                with self.assertRaises(TimeoutError):
                    await retry.generate(snapshots[-1], on_snapshot=remember)
                self.assertEqual(await retry.generate(snapshots[-1]), 'album/completed.jpg')
            self.assertEqual(seen, [('seedream_5_5', None), ('gpt_image2_5_flare', None),
                                    ('gpt_image2_5_flare', 'job-gpt_image2_5_flare')])

    def test_old_saved_model_upgrades_but_cannot_be_selected(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(config, 'DATA_DIR', Path(tmp)):
            config.reload_settings()
            for model in ('jimeng_imgref_v4.5', 'seedream_5_0_flash', 'grok_imagine_image_2_0'):
                config.apply_settings({'image_gen_provider': 'flowai', 'flowai_image_model': model})
                self.assertEqual(config.load_settings()['flowai_image_model'], 'seedream_5_5')
                with self.assertRaises(ValueError):
                    settings.SettingsUpdate(flowai_image_model=model)
            config.apply_settings({'flowai_image_model': 'future_image_v1'})
            self.assertEqual(config.load_settings()['flowai_image_model'], 'future_image_v1')
            with self.assertRaises(ValueError):
                settings.SettingsUpdate(flowai_image_model='   ')
        config.reload_settings()

    async def test_model_reference_limits_apply_before_upload(self):
        for model, limit in [('seedream_5_5', 10), ('gpt_image2_5_flare', 16)]:
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, str(limit)):
                await flowai.generate_flowai_image('合照', False, 'connor', model=model, references=[{}] * (limit + 1))

    async def test_flow_requests_new_models_and_only_polls_existing_retired_jobs(self):
        call = AsyncMock()
        @asynccontextmanager
        async def session():
            yield call

        submitted = {'generation_id': 'ticket'}
        done = {'status': 'completed', 'urls': ['https://www.flowwall.ai/test.jpg']}
        with patch.object(flowai_session, '_flow_session', session), \
                patch.object(flowai_session, '_download_image', new_callable=AsyncMock), \
                patch.object(flowai, 'save_generated_image', new_callable=AsyncMock):
            call.side_effect = [submitted, done]
            await flowai.generate_flowai_image('画树', False, '', model='seedream_5_5')
            self.assertEqual(call.await_args_list[0].args, ('generate_image', {
                'prompt': '画树', 'model': 'seedream_5_5', 'resolution': '1K'}))
            call.reset_mock()
            call.side_effect = [{'model': 'future_image_v1', 'reference_image_limit': 2}, submitted, done]
            await flowai.generate_flowai_image('画树', False, '', model='future_image_v1')
            self.assertEqual(call.await_args_list[1].args, ('generate_image', {
                'prompt': '画树', 'model': 'future_image_v1'}))
            call.reset_mock()
            call.side_effect = [{'model': 'future_image_v1', 'reference_image_limit': 2}]
            with self.assertRaisesRegex(ValueError, '2 张'):
                await flowai.generate_flowai_image('画树', False, '', model='future_image_v1', references=[{}] * 3)
            call.assert_awaited_once_with('get_node_kind_details', {'kind': 'image', 'model': 'future_image_v1'})
            call.reset_mock()
            call.side_effect = [done]
            await flowai.generate_flowai_image('画树', False, '', model='jimeng_imgref_v4.5', flow_job_id='ticket')
            call.assert_awaited_once_with('get_generation_status', {'generation_id': 'ticket'})
