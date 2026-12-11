"""Offline checks for shared transcription settings and provider protocols."""
import asyncio
import importlib.util
import io
import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx


def wav_audio():
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b'\0\0' * 1600)
    return buf.getvalue()


class AsrTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('asr'), 'Shared ASR provider is missing')
        import asr
        self.asr = asr

    async def test_legacy_and_custom_openai_use_correct_key_url_and_model(self):
        client = AsyncMock()
        client.post.return_value = httpx.Response(200, json={'text': ' 你好😀 '}, request=httpx.Request('POST', 'https://fixture.test'))
        with patch.object(self.asr.httpx, 'AsyncClient') as factory, \
                patch.object(self.asr, 'SETTINGS', {'siliconflow_key': 'old-key'}), \
                patch.object(self.asr, 'get_secret', return_value=''), \
                patch.object(self.asr, 'get_key', return_value='old-key'):
            factory.return_value.__aenter__.return_value = client
            self.assertEqual(await self.asr.transcribe_audio(wav_audio()), '你好')
            self.assertEqual(client.post.call_args.args[0], 'https://api.siliconflow.cn/v1/audio/transcriptions')
            self.assertEqual(client.post.call_args.kwargs['headers']['Authorization'], 'Bearer old-key')
        config = {'asr_provider': 'openai', 'asr_base_url': 'https://fixture.test/v1/', 'asr_model': 'whisper-1', 'siliconflow_key': 'old-key'}
        with patch.object(self.asr.httpx, 'AsyncClient') as factory, \
                patch.object(self.asr, 'SETTINGS', config), \
                patch.object(self.asr, 'get_secret', return_value='new-key'):
            factory.return_value.__aenter__.return_value = client
            await self.asr.transcribe_audio(wav_audio())
        self.assertEqual(client.post.call_args.args[0], 'https://fixture.test/v1/audio/transcriptions')
        self.assertEqual(client.post.call_args.kwargs['data']['model'], 'whisper-1')
        self.assertEqual(client.post.call_args.kwargs['headers']['Authorization'], 'Bearer new-key')

    async def test_paraformer_waits_for_start_and_joins_only_final_sentences(self):
        def event(name, sentence=None):
            return json.dumps({'header': {'event': name}, 'payload': {'output': {'sentence': sentence or {}}}})
        socket = AsyncMock()
        socket.recv.side_effect = [event('task-started'),
            event('result-generated', {'text': '错的中间结果', 'sentence_end': False}),
            event('result-generated', {'text': '你好。', 'sentence_end': True}),
            event('result-generated', {'text': 'Hello.', 'sentence_end': True}),
            event('task-finished')]
        config = {'asr_provider': 'dashscope'}
        with patch.object(self.asr, 'SETTINGS', config), \
                patch.object(self.asr, 'get_secret', return_value='fixture'), \
                patch.object(self.asr, 'integration_enabled', return_value=True), \
                patch.object(self.asr, 'connect') as factory:
            factory.return_value.__aenter__.return_value = socket
            self.assertEqual(await self.asr.transcribe_audio(wav_audio()), '你好。Hello.')
        sent = [call.args[0] for call in socket.send.call_args_list]
        start = json.loads(sent[0])
        self.assertEqual(start['payload']['model'], 'paraformer-realtime-v2')
        self.assertEqual(start['payload']['parameters'], {'format': 'pcm', 'sample_rate': 16000, 'language_hints': ['zh', 'en']})
        self.assertEqual(sent[1], b'\0\0' * 1600)
        self.assertEqual(json.loads(sent[-1])['header']['action'], 'finish-task')
        self.assertEqual(factory.call_args.kwargs['additional_headers']['Authorization'], 'Bearer fixture')

    async def test_provider_failure_and_incomplete_config_are_not_silent_fallbacks(self):
        with patch.object(self.asr, 'SETTINGS', {'siliconflow_key': 'old-key'}), \
                patch.object(self.asr, 'get_secret', return_value='new-key'):
            with self.assertRaisesRegex(ValueError, '完整'):
                await self.asr.transcribe_audio(wav_audio())
        socket = AsyncMock()
        socket.recv.return_value = json.dumps({'header': {'event': 'task-failed', 'error_code': 'InvalidApiKey', 'error_message': 'bad key'}})
        with patch.object(self.asr, 'SETTINGS', {'asr_provider': 'dashscope'}), \
                patch.object(self.asr, 'get_secret', return_value='fixture'), \
                patch.object(self.asr, 'integration_enabled', return_value=True), \
                patch.object(self.asr, 'connect') as factory:
            factory.return_value.__aenter__.return_value = socket
            with self.assertRaisesRegex(RuntimeError, 'InvalidApiKey'):
                await self.asr.transcribe_audio(wav_audio())
        self.assertEqual(socket.send.await_count, 1)
        async def stalled_receive():
            await asyncio.sleep(10)
        socket.recv.side_effect = stalled_receive
        with patch.object(self.asr, 'SETTINGS', {'asr_provider': 'dashscope'}), \
                patch.object(self.asr, 'get_secret', return_value='fixture'), \
                patch.object(self.asr, 'integration_enabled', return_value=True), \
                patch.object(self.asr, 'connect') as factory:
            factory.return_value.__aenter__.return_value = socket
            with self.assertRaisesRegex(RuntimeError, '超时'):
                await self.asr.transcribe_audio(wav_audio(), timeout=0.02)

    async def test_upload_routes_and_desktop_wakeup_use_shared_transcriber(self):
        from fastapi import UploadFile
        from routes import voice as routes
        import numpy as np
        import voice
        # (endpoint, default filename, default mime, endpoint timeout or None when the transcriber default applies)
        cases = (
            (routes.remote_asr, 'audio.wav', 'audio/wav', 15),
            (routes.transcribe_voice_message, 'voice.webm', 'audio/webm', None),
        )
        with patch.object(routes, 'transcribe_audio', new_callable=AsyncMock, return_value='你好') as recognize:
            for endpoint, default_name, default_mime, timeout in cases:
                result = await endpoint(UploadFile(filename=None, file=io.BytesIO(wav_audio())))
                self.assertEqual(result, {'text': '你好'})
                self.assertEqual(recognize.call_args.args, (wav_audio(), default_name, default_mime))
                if timeout is None:
                    self.assertNotIn('timeout', recognize.call_args.kwargs)
                else:
                    self.assertEqual(recognize.call_args.kwargs, {'timeout': timeout})
                upload = UploadFile(filename='fixture.wav', file=io.BytesIO(wav_audio()), headers={'content-type': 'audio/x-fixture'})
                self.assertEqual(await endpoint(upload), {'text': '你好'})
                self.assertEqual(recognize.call_args.args[1:], ('fixture.wav', 'audio/x-fixture'))
            recognize.side_effect = RuntimeError('fixture error')
            for endpoint, *_ in cases:
                result = await endpoint(UploadFile(filename='fixture.wav', file=io.BytesIO(wav_audio())))
                self.assertEqual(result, {'text': '', 'error': 'fixture error'})
        with patch.object(voice, 'transcribe_audio', new_callable=AsyncMock, return_value='你好') as recognize:
            result = await asyncio.to_thread(voice.voice._asr, np.zeros(1600, dtype=np.int16))
            self.assertEqual(result, '你好')
            self.assertEqual(recognize.call_args.args[0], wav_audio())

    async def test_settings_roundtrip_and_invalid_save_preserves_current_settings(self):
        import config
        from routes import settings

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.object(config, 'DATA_DIR', root), \
                    patch.object(config, 'CONFIG_PATH', root / 'config.json'), \
                    patch.object(config, 'SECRETS_PATH', root / 'secrets.json'), \
                    patch.object(config, 'SETTINGS_PATH', root / 'settings.json'):
                config.apply_settings({'siliconflow_key': 'existing'})

                await settings.update_settings(settings.SettingsUpdate(asr_provider='dashscope', asr_api_key='fixture'))
                result = await settings.get_settings()
                self.assertEqual(result.get('asr_provider'), 'dashscope')
                self.assertEqual(result.get('asr_model'), 'paraformer-realtime-v2')
                self.assertEqual(config.get_secret('siliconflow_key'), 'existing')
                self.assertEqual(config.get_secret('asr_api_key'), 'fixture')
                previous = dict(config.config_snapshot_flat())
                with self.assertRaises(settings.HTTPException):
                    await settings.update_settings(settings.SettingsUpdate(asr_base_url='https://fixture.test'))
                self.assertEqual(config.config_snapshot_flat(), previous)
                with self.assertRaises(settings.HTTPException):
                    await settings.update_settings(settings.SettingsUpdate(asr_api_key='changed-key', minimax_tts_model='unsupported'))
                self.assertEqual(config.config_snapshot_flat(), previous)
                self.assertEqual(config.get_secret('asr_api_key'), 'fixture')

        config.reload_settings()


if __name__ == '__main__':
    unittest.main()
