import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from codex_chat_profile import prepare_chat_model_catalog


def _write_cache(path, payload, mtime_ns):
    path.write_text(json.dumps(payload), encoding='utf-8')
    os.utime(path, ns=(mtime_ns, mtime_ns))


class ChatModelCatalogTests(unittest.TestCase):
    def test_newer_desktop_catalog_supplies_new_models_to_companion_chat(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chat_home = root / 'chat'
            chat_home.mkdir()
            old = chat_home / 'models_cache.json'
            old.write_text(json.dumps({'models': [{'slug': 'gpt-6-sol'}]}), encoding='utf-8')
            desktop = root / 'desktop-models.json'
            desktop.write_text(json.dumps({'models': [{
                'slug': 'gpt-6.1-sol', 'tool_mode': 'code_mode_only',
                'input_modalities': ['text', 'image'],
            }]}), encoding='utf-8')
            os.utime(old, ns=(1_000_000_000, 1_000_000_000))
            os.utime(desktop, ns=(2_000_000_000, 2_000_000_000))
            target = prepare_chat_model_catalog(chat_home, 'node', 'unused', source_cache=desktop)
            model = json.loads(target.read_text(encoding='utf-8'))['models'][0]
            self.assertEqual(model['slug'], 'gpt-6.1-sol')
            self.assertEqual(model['input_modalities'], ['text', 'image'])
            self.assertEqual(model['tool_mode'], 'disabled')
            self.assertEqual(model['experimental_supported_tools'], [])

    def test_catalog_refreshes_when_its_source_changes_during_server_lifetime(self):
        with tempfile.TemporaryDirectory() as directory:
            chat_home = Path(directory)
            cache = chat_home / 'models_cache.json'
            cache.write_text(json.dumps({'models': [{'slug': 'gpt-6-sol'}]}), encoding='utf-8')
            os.utime(cache, ns=(1_000_000_000, 1_000_000_000))
            prepare_chat_model_catalog(chat_home, 'node', 'unused')
            cache.write_text(json.dumps({'models': [{'slug': 'gpt-6.1-sol'}]}), encoding='utf-8')
            os.utime(cache, ns=(2_000_000_000, 2_000_000_000))
            target = prepare_chat_model_catalog(chat_home, 'node', 'unused')
            self.assertEqual(json.loads(target.read_text(encoding='utf-8'))['models'][0]['slug'], 'gpt-6.1-sol')

    def test_newer_mtime_older_client_desktop_cache_does_not_drop_astra_audio_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chat_home = root / 'chat'
            chat_home.mkdir()
            chat_cache = chat_home / 'models_cache.json'
            _write_cache(chat_cache, {
                'client_version': '0.177.3',
                'models': [{
                    'slug': 'gpt-6.3-astra',
                    'input_modalities': ['text', 'image', 'audio'],
                    'tool_mode': 'code_mode_only',
                }],
            }, 1_000_000_000)
            desktop_cache = root / 'desktop-models.json'
            _write_cache(desktop_cache, {
                'client_version': '0.177.0',
                'models': [{'slug': 'gpt-6.2-sol', 'input_modalities': ['text', 'image']}],
            }, 2_000_000_000)

            target = prepare_chat_model_catalog(chat_home, 'node', 'unused', source_cache=desktop_cache)
            models = {m['slug']: m for m in json.loads(target.read_text(encoding='utf-8'))['models']}
            self.assertIn('gpt-6.3-astra', models)
            self.assertIn('gpt-6.2-sol', models)
            self.assertEqual(models['gpt-6.3-astra']['input_modalities'], ['text', 'image', 'audio'])
            self.assertEqual(models['gpt-6.3-astra']['tool_mode'], 'disabled')

    def test_multiple_caches_merge_by_numeric_client_version_and_slug(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chat_home = root / 'chat'
            chat_home.mkdir()
            chat_cache = chat_home / 'models_cache.json'
            _write_cache(chat_cache, {
                'client_version': '0.177.10-beta',
                'models': [
                    {'slug': 'shared', 'context_window': 17710},
                    {'slug': 'newer-only', 'source_marker': 'chat'},
                ],
            }, 1_000_000_000)
            desktop_cache = root / 'desktop-models.json'
            _write_cache(desktop_cache, {
                'client_version': '0.177.9',
                'models': [
                    {'slug': 'shared', 'context_window': 1779},
                    {'slug': 'desktop-only', 'source_marker': 'desktop'},
                ],
            }, 2_000_000_000)

            target = prepare_chat_model_catalog(chat_home, 'node', 'unused', source_cache=desktop_cache)
            models = json.loads(target.read_text(encoding='utf-8'))['models']
            slugs = [model['slug'] for model in models]
            by_slug = {model['slug']: model for model in models}

            self.assertEqual(slugs.count('shared'), 1)
            self.assertEqual(by_slug['shared']['context_window'], 17710)
            self.assertEqual(by_slug['newer-only']['source_marker'], 'chat')
            self.assertEqual(by_slug['desktop-only']['source_marker'], 'desktop')
            self.assertEqual(by_slug['shared']['tool_mode'], 'disabled')

    def test_equal_client_version_uses_newer_cache_mtime(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chat_home = root / 'chat'
            chat_home.mkdir()
            chat_cache = chat_home / 'models_cache.json'
            _write_cache(chat_cache, {
                'client_version': '0.177.3',
                'models': [{'slug': 'shared', 'source_marker': 'chat'}],
            }, 1_000_000_000)
            desktop_cache = root / 'desktop-models.json'
            _write_cache(desktop_cache, {
                'client_version': '0.177.3',
                'models': [
                    {'slug': 'shared', 'source_marker': 'desktop'},
                    {'slug': 'desktop-only', 'source_marker': 'desktop'},
                ],
            }, 2_000_000_000)

            target = prepare_chat_model_catalog(chat_home, 'node', 'unused', source_cache=desktop_cache)
            by_slug = {
                model['slug']: model
                for model in json.loads(target.read_text(encoding='utf-8'))['models']
            }

            self.assertEqual(by_slug['shared']['source_marker'], 'desktop')
            self.assertIn('desktop-only', by_slug)

    def test_any_cache_source_change_rebuilds_merged_catalog(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chat_home = root / 'chat'
            chat_home.mkdir()
            chat_cache = chat_home / 'models_cache.json'
            desktop_cache = root / 'desktop-models.json'
            _write_cache(chat_cache, {
                'client_version': '0.177.3',
                'models': [{'slug': 'chat-v1'}],
            }, 3_000_000_000)
            _write_cache(desktop_cache, {
                'client_version': '0.177.0',
                'models': [{'slug': 'desktop-v1'}],
            }, 2_000_000_000)

            first = prepare_chat_model_catalog(
                chat_home, 'node', 'unused', source_cache=desktop_cache,
            )
            self.assertEqual(
                {m['slug'] for m in json.loads(first.read_text(encoding='utf-8'))['models']},
                {'chat-v1', 'desktop-v1'},
            )

            _write_cache(desktop_cache, {
                'client_version': '0.177.1',
                'models': [{'slug': 'desktop-v2'}],
            }, 4_000_000_000)
            second = prepare_chat_model_catalog(
                chat_home, 'node', 'unused', source_cache=desktop_cache,
            )
            self.assertEqual(
                {m['slug'] for m in json.loads(second.read_text(encoding='utf-8'))['models']},
                {'chat-v1', 'desktop-v2'},
            )

            _write_cache(chat_cache, {
                'client_version': '0.177.4',
                'models': [{'slug': 'chat-v2'}],
            }, 5_000_000_000)
            third = prepare_chat_model_catalog(
                chat_home, 'node', 'unused', source_cache=desktop_cache,
            )
            self.assertEqual(
                {m['slug'] for m in json.loads(third.read_text(encoding='utf-8'))['models']},
                {'chat-v2', 'desktop-v2'},
            )

    def test_single_cache_and_bundled_catalog_behavior_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            chat_home = Path(directory)
            cache = chat_home / 'models_cache.json'
            _write_cache(cache, {
                'client_version': '0.177.3',
                'models': [{
                    'slug': 'gpt-6-sol',
                    'tool_mode': 'code_mode_only',
                    'supports_search_tool': True,
                }],
            }, 1_000_000_000)

            target = prepare_chat_model_catalog(chat_home, 'node', 'unused')
            model = json.loads(target.read_text(encoding='utf-8'))['models'][0]
            self.assertEqual(model['slug'], 'gpt-6-sol')
            self.assertEqual(model['tool_mode'], 'disabled')
            self.assertFalse(model['supports_search_tool'])

        with tempfile.TemporaryDirectory() as directory:
            empty_home = Path(directory)
            bundled = mock.Mock()
            bundled.stdout = json.dumps({
                'models': [{'slug': 'bundled-sol', 'tool_mode': 'code_mode_only'}],
            }).encode('utf-8')
            with mock.patch('codex_chat_profile.subprocess.run', return_value=bundled) as run:
                target = prepare_chat_model_catalog(
                    empty_home, 'fake-node', 'fake-script.js',
                )

            run.assert_called_once()
            self.assertEqual(
                run.call_args.args[0],
                ['fake-node', 'fake-script.js', 'debug', 'models', '--bundled'],
            )
            model = json.loads(target.read_text(encoding='utf-8'))['models'][0]
            self.assertEqual(model['slug'], 'bundled-sol')
            self.assertEqual(model['tool_mode'], 'disabled')


if __name__ == '__main__':
    unittest.main()
