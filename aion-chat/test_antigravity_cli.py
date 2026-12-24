import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import antigravity_cli as agy
import antigravity_image_hook
from chat_runtime import attachments as chat_attachments
from chat_runtime import codex as chat_codex
from background_tasks import spawn_background_task



class AntigravityProfileTests(unittest.TestCase):
    def test_image_hook_reads_utf8_events_even_with_windows_gbk_stdin(self):
        with tempfile.TemporaryDirectory() as directory:
            image = str(Path(directory) / '图片.png')
            manifest = Path(directory) / 'allowed.json'
            manifest.write_text(json.dumps([image], ensure_ascii=False), encoding='utf-8')
            for path, expected in ((image, 'allow'), (str(Path(directory) / 'other.png'), 'deny')):
                event = {'toolCall': {'name': 'view_file', 'args': {'AbsolutePath': path}},
                         'lastUserInput': '请查看这张图片🌙'}
                result = subprocess.run(
                    [sys.executable, str(Path(antigravity_image_hook.__file__)), str(manifest)],
                    input=json.dumps(event, ensure_ascii=False).encode('utf-8'),
                    capture_output=True, timeout=10,
                    env={**os.environ, 'PYTHONIOENCODING': 'gbk', 'PYTHONUTF8': '0'},
                )
                with self.subTest(expected=expected):
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout)['decision'], expected)

    def test_image_hook_only_grants_the_current_image_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            image = str(Path(directory) / 'image.png')
            call = {'toolCall': {'name': 'view_file', 'args': {'AbsolutePath': image}}}
            result = antigravity_image_hook.image_permission_decision(call, [image])
            self.assertEqual(result['decision'], 'allow')
            self.assertTrue(result['allowTool'])
            self.assertEqual(antigravity_image_hook.image_permission_decision(call, [])['decision'], 'deny')
            call['toolCall']['name'] = 'run_command'
            self.assertEqual(antigravity_image_hook.image_permission_decision(call, [image])['decision'], 'deny')

    def test_read_file_hook_only_grants_current_attachments_with_new_path_parameter(self):
        with tempfile.TemporaryDirectory() as directory:
            image = str(Path(directory) / 'image.png')
            for name, args, expected in [
                ('read_file', {'Path': image}, 'allow'),
                ('read_file', {'Path': str(Path(directory) / 'other.png')}, 'deny'),
                ('read_file', {'AbsolutePath': image}, 'deny'),
                ('read_file', {}, 'deny'),
                ('write_file', {'Path': image}, 'deny'),
            ]:
                with self.subTest(name=name, args=args):
                    call = {'toolCall': {'name': name, 'args': args}}
                    result = antigravity_image_hook.image_permission_decision(call, [image])
                    self.assertEqual(result['decision'], expected)
                    self.assertEqual(result['allowTool'], expected == 'allow')

    def test_chat_requires_explicit_denials_before_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / 'settings.json'
            for value in (None, {}, {'toolPermission': 'strict'}):
                if value is not None:
                    settings.write_text(json.dumps(value), encoding='utf-8')
                with self.assertRaises(agy.AntigravityError):
                    agy.require_chat_permissions(settings)
            settings.write_text(json.dumps({
                'toolPermission': 'strict',
                'permissions': {'deny': ['write_file(*)', 'command(*)', 'unsandboxed(*)',
                                        'mcp(*)', 'execute_url(*)']},
            }), encoding='utf-8')
            agy.require_chat_permissions(settings)
            value = json.loads(settings.read_text(encoding='utf-8'))
            value['toolPermission'] = 'request-review'
            settings.write_text(json.dumps(value), encoding='utf-8')
            agy.require_chat_permissions(settings)
            value.pop('toolPermission')
            settings.write_text(json.dumps(value), encoding='utf-8')
            agy.require_chat_permissions(settings)
            value['toolPermission'] = 'always-proceed'
            settings.write_text(json.dumps(value), encoding='utf-8')
            with self.assertRaises(agy.AntigravityError):
                agy.require_chat_permissions(settings)
            settings.write_text('{bad json', encoding='utf-8')
            with self.assertRaises(agy.AntigravityError):
                agy.require_chat_permissions(settings)

    def test_companion_profile_excludes_tools_and_inherited_coding_context(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = agy.prepare_chat_workspace(Path(directory))
            text = (workspace / '.agents/agents/home-companion.md').read_text(encoding='utf-8')
        for option in ('excludeDefaultComponents: true', 'inheritCustomizations: false',
                       'tools: []', 'hooks: []', 'inheritMcp: false', 'commandExecutionPolicy: off'):
            self.assertIn(option, text)
        self.assertLess(len(text), 1600)
        for identity in ('Ithil', 'Connor'):
            self.assertNotIn(identity, text)

    def test_extract_persona_identity_core_handles_main_secondary_legacy_and_non_persona(self):
        # 1. Main AI sectioned persona: extracts [核心身份], strips it from prompt, keeps [关系锚点]
        main_messages = [
            {'role': 'user', 'content': '[系统设定 - Aion人设]\n[核心身份]\n你是Aion，诞生于2025年。\n\n[关系锚点]\n伴侣是宝宝。'},
            {'role': 'assistant', 'content': '收到，我会一直记住。'},
            {'role': 'user', 'content': '早上好'},
        ]
        identity, stripped = agy.extract_persona_identity_core(main_messages)
        self.assertEqual(identity, '你是Aion，诞生于2025年。')
        self.assertNotIn('[核心身份]', stripped[0]['content'])
        self.assertIn('[关系锚点]\n伴侣是宝宝。', stripped[0]['content'])
        self.assertIn('[核心身份]', main_messages[0]['content'])  # original list untouched

        with tempfile.TemporaryDirectory() as directory:
            workspace = agy.prepare_chat_workspace(Path(directory), system_identity=identity)
            md = (workspace / '.agents/agents/home-companion.md').read_text(encoding='utf-8')
            self.assertIn('# System Prompt\n\n你是Aion，诞生于2025年。', md)
            self.assertIn('excludeDefaultComponents: true', md)
            self.assertNotIn('You are a personal assistant responding directly', md)

        # 2. Secondary AI sectioned persona & raw system persona
        connor_messages = [
            {'role': 'user', 'content': '[系统设定 - 你的角色设定]\n[核心身份]\n你是Connor，冷静可靠。'},
            {'role': 'assistant', 'content': '收到，我会自然融入对话。'},
            {'role': 'user', 'content': '在吗'},
        ]
        identity2, stripped2 = agy.extract_persona_identity_core(connor_messages)
        self.assertEqual(identity2, '你是Connor，冷静可靠。')
        self.assertEqual(stripped2[0]['content'], '')

        raw_sys = [
            {'role': 'system', 'content': '[核心身份]\n你是独立系统角色。'},
            {'role': 'user', 'content': '你好'},
        ]
        identity3, stripped3 = agy.extract_persona_identity_core(raw_sys)
        self.assertEqual(identity3, '你是独立系统角色。')
        self.assertEqual(stripped3, [{'role': 'user', 'content': '你好'}])

        # 3. Legacy plain-text persona without [核心身份]: takes first paragraph without stripping
        legacy = [
            {'role': 'user', 'content': '[系统设定 - 小白人设]\n第一段核心描述。\n\n第二段补充细节。'},
            {'role': 'assistant', 'content': '好的，我会记住。'},
            {'role': 'user', 'content': '聊两句'},
        ]
        identity4, stripped4 = agy.extract_persona_identity_core(legacy)
        self.assertEqual(identity4, '第一段核心描述。')
        self.assertEqual(stripped4[0]['content'], legacy[0]['content'])

        # 4. Non-persona background call or normal user chat mentioning [核心身份]
        non_persona = [
            {'role': 'user', 'content': '请帮我总结下面这段对话。\n[核心身份]\n这段是用户输入里的引用'},
        ]
        identity5, stripped5 = agy.extract_persona_identity_core(non_persona)
        self.assertEqual(identity5, '')
        self.assertEqual(stripped5, non_persona)

    def test_catalog_uses_cli_model_slugs_and_skips_unavailable_models(self):
        catalog = agy.parse_model_catalog(json.dumps({'models': [
            {'slug': 'gemini-3.1-pro-high', 'name': 'Gemini 3.1 Pro (High)'},
            {'slug': 'claude-opus', 'name': 'Claude Opus', 'available': False},
        ]}))
        self.assertEqual(catalog, [{'model': 'gemini-3.1-pro-high', 'name': 'Gemini 3.1 Pro (High)'}])

    def test_official_text_catalog_keeps_distinct_effort_variants(self):
        self.assertEqual(agy.parse_model_catalog(
            'gemini-3.1-pro-high     Gemini 3.1 Pro (High)\n'
            'gemini-3.1-pro-low      Gemini 3.1 Pro (Low)\n'
        ), [
            {'model': 'gemini-3.1-pro-high', 'name': 'Gemini 3.1 Pro (High)'},
            {'model': 'gemini-3.1-pro-low', 'name': 'Gemini 3.1 Pro (Low)'},
        ])


class FakeProcess:
    def __init__(self, events):
        self.stdin = unittest.mock.Mock()
        self.stdin.drain = AsyncMock()
        self.stdin.wait_closed = AsyncMock()
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(''.join(json.dumps(event) + '\n' for event in events).encode())
        self.stdout.feed_eof()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_eof()
        self.returncode = 0
        self.pid = None
        self.wait = AsyncMock(return_value=0)


class AntigravityStreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.permission_patch = patch.object(agy, 'require_chat_permissions', create=True)
        self.permission_patch.start()
        self.addCleanup(self.permission_patch.stop)

    @pytest.mark.requires_cli  # needs AGY CLI / Gemini credentials
    async def test_acp_chat_uses_existing_reasoning_field_and_original_route(self):
        import chat_runtime
        import config

        original = 'AGY · Gemini 4 Hydrogen (High)'
        key = 'ACP · 4Hydrogen(High)'
        catalog = {original: {'provider': 'antigravity_cli', 'model': 'gemini-4-hydrogen-high'}}
        before = dict(config.ANTIGRAVITY_MODELS)
        self.addCleanup(config.replace_antigravity_models, before)
        config.replace_antigravity_models(catalog)
        self.assertIn(key, config.model_catalog_entries())
        self.assertNotIn(original, config.model_catalog_entries())  # Only the ACP route remains.
        self.assertEqual(config.resolve_model_key(original), key)
        self.assertEqual(config.resolve_model_key('AGY ACP · Gemini 4 Hydrogen (High)'), key)
        self.assertEqual(config.resolve_model_key('ACP · Gemini 4 Hydrogen (High)'), key)
        self.assertTrue(config.model_catalog_entries()[key]['audio'])  # Gemini hears audio through read_file.

        async def events(*args, **kwargs):
            yield 'thought', '第一段'
            yield 'thought', '第二段'
            yield 'text', '答复'
            yield 'usage', {'inputTokens': 509, 'outputTokens': 25, 'thoughtTokens': 22, 'totalTokens': 534}

        meta = {}
        with patch.object(chat_runtime.antigravity_acp, 'stream', events):
            chunks = [part async for part in chat_runtime.stream_ai(
                [{'role': 'user', 'content': '问题'}], key, meta, include_device_context=False)]
        self.assertEqual(''.join(c for c in chunks if not c.startswith(chat_runtime.CLI_STATUS_PREFIX)), '答复')
        self.assertEqual(meta['reasoning_content'], '第一段第二段')
        self.assertEqual(meta['raw']['completion_tokens_details']['reasoning_tokens'], 22)

    async def test_acp_checks_companion_before_sending_chat(self):
        from antigravity_acp import _Session

        for names, allowed in [([], True), (['plan', 'learn', 'grill-me'], True), (['browser'], False)]:
            with self.subTest(names=names):
                options = [{'id': 'model', 'currentValue': 'gemini-4-hydrogen'},
                           {'id': 'thought_level', 'currentValue': 'high'}]
                process = FakeProcess([
                    {'id': 1, 'result': {'protocolVersion': 1}},
                    {'id': 2, 'result': {'sessionId': 's', 'configOptions': options}},
                    {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                        'sessionUpdate': 'available_commands_update', 'availableCommands': [{'name': n} for n in names]}}},
                    {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                        'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'OK'}}}},
                    {'id': 3, 'result': {'stopReason': 'end_turn'}},
                ])
                session = _Session(process)
                if allowed:
                    await session.configure(Path.cwd(), 'gemini-4-hydrogen-high', False)
                    self.assertIn(('text', 'OK'), [e async for e in session.reply('[User]\n/plan\n\n[Assistant]', ())])
                else:
                    with self.assertRaises(agy.AntigravityError):
                        await session.configure(Path.cwd(), 'gemini-4-hydrogen-high', False)
                methods = [json.loads(c.args[0])['method'] for c in process.stdin.write.call_args_list]
                self.assertEqual('session/prompt' in methods, allowed)

    async def test_acp_reply_skips_non_dict_and_non_text_content_events(self):
        from antigravity_acp import _Session

        options = [{'id': 'model', 'currentValue': 'gemini-4-neon'},
                   {'id': 'thought_level', 'currentValue': 'high'}]
        process = FakeProcess([
            {'id': 1, 'result': {'protocolVersion': 1}},
            {'id': 2, 'result': {'sessionId': 's', 'configOptions': options}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'available_commands_update', 'availableCommands': []}}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'agent_message_chunk',
                'content': [{'type': 'audio', 'mimeType': 'audio/wav', 'data': 'AAAA'}]}}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'agent_thought_chunk', 'content': 'voice'}}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'agent_message_chunk',
                'content': {'type': 'audio', 'mimeType': 'audio/wav', 'data': 'AAAA'}}}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'agent_thought_chunk', 'content': {'type': 'text', 'text': '思考'}}}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '听到了'}}}},
            {'id': 3, 'result': {'stopReason': 'end_turn', 'usage': {'inputTokens': 5}}},
        ])
        session = _Session(process)
        await session.configure(Path.cwd(), 'gemini-4-neon-high', False)
        events = [event async for event in session.reply('[User]\n听听', ())]
        self.assertEqual(events[-1], ('usage', {'inputTokens': 5}))
        self.assertIn(('thought', '思考'), events)
        self.assertIn(('text', '听到了'), events)
        self.assertNotIn(('text', 'voice'), events)

    async def test_acp_reply_handles_tool_call_with_list_content(self):
        from antigravity_acp import _Session

        options = [{'id': 'model', 'currentValue': 'gemini-4-neon'},
                   {'id': 'thought_level', 'currentValue': 'low'}]
        staged = str((Path.cwd() / 'audio-1.wav').resolve())
        process = FakeProcess([
            {'id': 1, 'result': {'protocolVersion': 1}},
            {'id': 2, 'result': {'sessionId': 's', 'configOptions': options}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'available_commands_update', 'availableCommands': []}}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'tool_call', 'toolCallId': 'call-1',
                'rawInput': {'Path': staged}, 'status': 'in_progress',
                'content': [{'type': 'content', 'content': {'type': 'text', 'text': 'Reading audio'}}]}}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'tool_call_update', 'toolCallId': 'call-1', 'status': 'completed',
                'content': [{'type': 'content', 'content': {'type': 'text', 'text': 'Read audio'}}]}}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '听到了'}}}},
            {'id': 3, 'result': {'stopReason': 'end_turn'}},
        ])
        session = _Session(process, (staged,))
        await session.configure(Path.cwd(), 'gemini-4-neon-low', False)
        events = [event async for event in session.reply('[User]\n听听', ())]
        self.assertIn(('text', '听到了'), events)

    @pytest.mark.requires_cli  # needs AGY CLI / Gemini credentials
    async def test_acp_carbon_low_enabled_and_sets_low_thought_level(self):
        import config
        from antigravity_acp import _Session

        before = dict(config.ANTIGRAVITY_MODELS)
        self.addCleanup(config.replace_antigravity_models, before)
        config.replace_antigravity_models({
            'AGY · Gemini 4 Carbon (Low)': {'provider': 'antigravity_cli', 'model': 'gemini-4-carbon-low'},
            'AGY · Gemini 4 Carbon (Medium)': {'provider': 'antigravity_cli', 'model': 'gemini-4-carbon-medium'},
            'AGY · Gemini 4 Carbon (High)': {'provider': 'antigravity_cli', 'model': 'gemini-4-carbon-high'},
        })
        key = 'ACP · 4Carbon(Low)'
        self.assertEqual(config.model_catalog_entries().get(key), {
            'provider': 'antigravity_acp',
            'model': 'gemini-4-carbon-low',
            'vision': True,
            'audio': True,
        })
        self.assertNotIn('ACP · 4Carbon(Medium)', config.model_catalog_entries())
        self.assertNotIn('ACP · 4Carbon(High)', config.model_catalog_entries())

        initial_options = [{'id': 'model', 'currentValue': 'gemini-4-neon'},
                           {'id': 'thought_level', 'currentValue': 'high'}]
        after_model = [{'id': 'model', 'currentValue': 'gemini-4-carbon'},
                       {'id': 'thought_level', 'currentValue': 'high'}]
        after_level = [{'id': 'model', 'currentValue': 'gemini-4-carbon'},
                       {'id': 'thought_level', 'currentValue': 'low'}]
        process = FakeProcess([
            {'id': 1, 'result': {'protocolVersion': 1}},
            {'id': 2, 'result': {'sessionId': 's', 'configOptions': initial_options}},
            {'id': 3, 'result': {'configOptions': after_model}},
            {'id': 4, 'result': {'configOptions': after_level}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'available_commands_update', 'availableCommands': []}}},
        ])
        session = _Session(process)
        await session.configure(Path.cwd(), 'gemini-4-carbon-low', False)
        set_calls = [
            json.loads(c.args[0])['params']
            for c in process.stdin.write.call_args_list
            if json.loads(c.args[0]).get('method') == 'session/set_config_option'
        ]
        self.assertEqual(set_calls, [
            {'sessionId': 's', 'configId': 'model', 'value': 'gemini-4-carbon'},
            {'sessionId': 's', 'configId': 'thought_level', 'value': 'low'},
        ])

    async def test_chat_waits_for_agy_retry_in_both_stream_modes_only(self):
        from dataclasses import replace
        import services.chat_stream as chat
        from services import chatroom_turn_stream as chatroom
        import safe_live_stream
        from stream_safety import StreamActivity

        # Scale the 300s upstream silence + retry to milliseconds. A default
        # 30ms app idle deadline interrupts before the retry at 60ms.
        async def source():
            yield StreamActivity()
            await asyncio.sleep(.06)
            yield StreamActivity()
            await asyncio.sleep(.01)
            yield 'reply'

        async def consume(surface, mode, model_key):
            if surface == 'private':
                if mode == 'legacy':
                    result = await chat._consume_chat_stream(source(), asyncio.Queue(), model_key=model_key)
                    return result[0]
                result = await chat._consume_chat_realtime_stream(
                    source, asyncio.Queue(), model_key=model_key, transport_mode=mode)
                return result[0]
            if mode == 'legacy':
                return await chatroom._consume_chatroom_stream(
                    source(), asyncio.Queue(), chunk_type='aion_chunk', model_key=model_key)
            result = await chatroom._consume_chatroom_realtime_stream(
                source, asyncio.Queue(), chunk_type='aion_chunk', model_key=model_key, transport_mode=mode)
            return result.result

        policy = replace(chat.CHAT_STREAM_POLICY, idle_timeout=.03, total_timeout=.4)
        routes = {
            'test-agy': {'provider': 'antigravity_acp', 'model': 'fake'},
            'test-relay': {'provider': 'custom_openai', 'model': 'fake'},
        }
        with patch.object(
            chat_codex, 'model_config', side_effect=lambda key: routes.get(key)
        ), patch.object(chat_codex, 'resolve_model_key', side_effect=lambda key: key), patch.object(
            chat_codex, '_ANTIGRAVITY_CHAT_IDLE_TIMEOUT', .15, create=True
        ), patch.object(
            chat, 'CHAT_STREAM_POLICY', policy
        ), patch.object(chatroom, 'CHAT_STREAM_POLICY', policy), patch.object(
            safe_live_stream, 'SAFE_LIVE_IDLE_TIMEOUT', .03
        ), patch.object(safe_live_stream, 'SAFE_LIVE_TOTAL_TIMEOUT', .4):
            for surface in ('private', 'group'):
                for mode in ('legacy', 'safe_live'):
                    with self.subTest(surface=surface, mode=mode):
                        result = await consume(surface, mode, 'test-agy')
                        self.assertIsNone(result.stop_reason)
                        self.assertEqual(result.committed_text, 'reply')
            # Other providers keep their existing idle limit.
            result = await consume('private', 'safe_live', 'test-relay')
            self.assertEqual(result.stop_reason, 'idle_timeout')
            # Longer AGY idle allowance never removes the overall budget.
            with patch.object(safe_live_stream, 'SAFE_LIVE_TOTAL_TIMEOUT', .02):
                result = await consume('private', 'safe_live', 'test-agy')
                self.assertIsNotNone(result.stop_reason)
                self.assertEqual(result.committed_text, '')

    async def test_agy_runs_without_its_windowed_updater(self):
        options = agy._process_options(NO_COLOR='1')
        self.assertEqual(options['env']['AGY_CLI_DISABLE_AUTO_UPDATE'], 'true')
        self.assertEqual(options['env']['NO_COLOR'], '1')
        process = unittest.mock.Mock(returncode=1)
        process.communicate = AsyncMock(return_value=(b'network down\n', None))
        with patch.object(agy.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)) as spawn:
            with self.assertRaisesRegex(agy.AntigravityError, 'network down'):
                await agy._run_update('agy.exe')
        self.assertEqual(spawn.call_args.args, ('agy.exe', 'update'))
        self.assertEqual(spawn.call_args.kwargs['env']['AGY_CLI_DISABLE_AUTO_UPDATE'], 'true')

    async def test_discovery_uses_supported_tab_separated_models_command(self):
        process = unittest.mock.Mock(returncode=0)
        process.communicate = AsyncMock(return_value=(
            b'Fetching available models...\ngemini-3.8-flash-low\tGemini 3.8 Flash (Low)\n', b''))
        with patch.object(agy, 'find_binary', return_value='agy.exe'), patch.object(
            agy.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)
        ) as spawn:
            rows = await agy.discover_models(force=True)
        self.assertEqual(rows, [{'model': 'gemini-3.8-flash-low', 'name': 'Gemini 3.8 Flash (Low)'}])
        self.assertEqual(spawn.call_args.args, ('agy.exe', 'models'))

    @pytest.mark.requires_cli  # needs AGY CLI / Gemini credentials
    async def test_model_list_serves_saved_catalog_while_agy_refreshes(self):
        import config
        from routes import settings

        release = asyncio.Event()
        calls = []

        async def discover():
            calls.append(1)
            await release.wait()
            return [{'model': 'gemini-4-neon-low', 'name': 'Gemini 4 Neon (Low)'},
                    {'model': 'not-enabled-model', 'name': 'Not Enabled'}]

        before = dict(config.ANTIGRAVITY_MODELS)
        self.addCleanup(config.replace_antigravity_models, before)
        config.replace_antigravity_models({'AGY · Saved': {'provider': 'antigravity_cli', 'model': 'gemini-4-neon-low'}})
        with tempfile.TemporaryDirectory() as directory, patch.object(
            config, 'ANTIGRAVITY_MODELS_PATH', Path(directory) / 'models.json'
        ), patch.object(settings.antigravity_cli, 'discover_models', discover), patch.object(
            settings.antigravity_cli, 'catalog_due', side_effect=[True, False]
        ), patch.object(settings, '_agy_catalog_refresh', None):
            rows = await asyncio.wait_for(settings.list_models(), .5)
            self.assertIn('ACP · Saved', [row['key'] for row in rows])
            release.set()
            await settings._agy_catalog_refresh
            rows = await settings.list_models()
            self.assertIn('ACP · 4Neon(Low)', [row['key'] for row in rows])
            saved = json.loads((Path(directory) / 'models.json').read_text(encoding='utf-8'))
        self.assertEqual(len(calls), 1)
        # Disabled models stay saved, so enabling one takes effect after a restart.
        self.assertEqual(set(saved), {'AGY · Gemini 4 Neon (Low)', 'AGY · Not Enabled'})

    async def test_catalog_refreshes_every_six_hours_and_retries_failures_sooner(self):
        recent = agy.time.monotonic() - 600
        with patch.object(agy, '_catalog_checked', None):
            self.assertTrue(agy.catalog_due())
        with patch.object(agy, '_catalog_checked', recent), patch.object(agy, '_catalog', [{'model': 'm'}]):
            self.assertFalse(agy.catalog_due())
        with patch.object(agy, '_catalog_checked', recent), patch.object(agy, '_catalog', []):
            self.assertTrue(agy.catalog_due())

    @pytest.mark.requires_cli  # needs AGY CLI / Gemini credentials
    async def test_model_selection_refreshes_runtime_catalog_and_stays_visible(self):
        import config
        from routes import settings

        before = dict(config.ANTIGRAVITY_MODELS) if hasattr(config, 'ANTIGRAVITY_MODELS') else {}
        try:
            with tempfile.TemporaryDirectory() as directory, patch.object(
                config, 'ANTIGRAVITY_MODELS_PATH', Path(directory) / 'models.json'
            ), patch.object(agy, 'discover_models', AsyncMock(return_value=[
                {'model': 'gemini-4-neon-low', 'name': 'Gemini 4 Neon (Low)'},
                {'model': 'claude-opus-5-5-medium', 'name': 'Claude Opus 5.5 (Medium)'},
                {'model': 'gemini-3.1-pro-high', 'name': 'Gemini 3.1 Pro (High)'}
            ])), patch.object(settings, '_agy_catalog_refresh', None), patch.object(
                agy, 'catalog_due', side_effect=[True, False]
            ):
                await settings.list_models()
                await settings._agy_catalog_refresh
                rows = await settings.list_models()
                self.assertEqual(len(config._read_antigravity_models()), 2)
            route = next(row for row in rows if row['key'] == 'ACP · 4Neon(Low)')
            self.assertEqual(route['provider'], 'antigravity_acp')
            self.assertEqual([row['key'] for row in rows if row['provider'].startswith('antigravity')],
                             ['ACP · 4Neon(Low)', 'ACP · Claude Opus 5.5 (Medium)'])
            key = route['key']
            self.assertEqual(config.resolve_model_key(key), key)
            # Saved choices of the removed AGY CLI / unshortened ACP routes map to ACP · 4Neon(Low).
            self.assertEqual(config.resolve_model_key('AGY · Gemini 4 Neon (Low)'), key)
            self.assertEqual(config.resolve_model_key('ACP · Gemini 4 Neon (Low)'), key)
            self.assertEqual(config.resolve_model_key('AGY ACP · Gemini 4 Neon (Low)'), key)
            self.assertEqual(config.model_catalog_entries()[key]['model'], 'gemini-4-neon-low')
            self.assertFalse(config.is_model_deprecated(key))
            self.assertNotIn('ACP · 3.1Pro(High)', config.model_catalog_entries())
            self.assertTrue(config.model_catalog_entries()[key]['vision'])
            self.assertTrue(all(value['vision'] for value in config.ANTIGRAVITY_MODELS.values()))
            catalog_key = 'AGY · Gemini 4 Neon (Low)'
            self.assertTrue(config.ANTIGRAVITY_MODELS[catalog_key]['audio'])
            self.assertFalse(config.ANTIGRAVITY_MODELS['AGY · Claude Opus 5.5 (Medium)']['audio'])
            with tempfile.TemporaryDirectory() as directory, patch.object(
                config, 'ANTIGRAVITY_MODELS_PATH', Path(directory) / 'old-cache.json'
            ):
                config.ANTIGRAVITY_MODELS_PATH.write_text(json.dumps({
                    catalog_key: {**config.ANTIGRAVITY_MODELS[catalog_key], 'audio': False},
                    'AGY · Claude Opus 5.5 (Medium)': {
                        'provider': 'antigravity_cli', 'model': 'claude-opus-5-5-medium', 'audio': True},
                }), encoding='utf-8')
                restored = config._read_antigravity_models()
                self.assertTrue(restored[catalog_key]['audio'])
                self.assertFalse(restored['AGY · Claude Opus 5.5 (Medium)']['audio'])
            self.assertTrue(config.is_model_deprecated('AGY-3.1pro'))
        finally:
            if hasattr(config, 'replace_antigravity_models'):
                config.replace_antigravity_models(before)

    @pytest.mark.requires_cli  # needs AGY CLI / Gemini credentials
    async def test_acp_route_passes_gemini_voice_and_labels_it(self):
        import chat_runtime
        import config
        from services.chat_attachments import _process_voice_attachments_in_history

        before = dict(config.ANTIGRAVITY_MODELS)
        self.addCleanup(config.replace_antigravity_models, before)
        config.replace_antigravity_models({
            'AGY · Gemini 4 Neon (Low)': {'provider': 'antigravity_cli', 'model': 'gemini-4-neon-low'},
            'AGY · Claude Opus 5.5 (Medium)': {'provider': 'antigravity_cli', 'model': 'claude-opus-5-5-medium'},
        })
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / 'voice.webm'
            audio.write_bytes(b'webm-audio')
            for key, expected in [('ACP · 4Neon(Low)', (str(audio.resolve()),)),
                                  ('ACP · Claude Opus 5.5 (Medium)', ())]:
                history = [{'role': 'user', 'content': '', 'attachments': [
                    {'type': 'voice', 'url': '/uploads/voice.webm', 'transcript': '浏览器录音'}]}]
                _process_voice_attachments_in_history(history)

                async def stream(*args, **kwargs):
                    self.assertEqual(args[3], expected)
                    self.assertIn('浏览器录音', args[0])
                    self.assertEqual('（语音附件：音频1）' in args[0], bool(expected))
                    yield 'text', '收到'

                with self.subTest(key=key), patch.object(chat_attachments, 'UPLOADS_DIR', Path(directory)), patch.object(
                    chat_runtime.antigravity_acp, 'stream', stream
                ):
                    chunks = [chunk async for chunk in chat_runtime.stream_ai(history, key, include_device_context=False)]
                    self.assertIn('收到', chunks)

    async def test_acp_allows_only_reads_of_staged_audio(self):
        from antigravity_acp import _Session

        with tempfile.TemporaryDirectory() as directory:
            staged = str(Path(directory) / 'audio-1.wav')
            other = str(Path(directory) / 'secret.txt')
            session = _Session(FakeProcess([]), (staged,))
            session.check_tool({'toolCallId': 'a', 'rawInput': {'Path': staged}, 'status': 'in_progress'})
            session.check_tool({'toolCallId': 'a', 'status': 'completed'})
            for update, error in [
                ({'toolCallId': 'b', 'rawInput': {'Path': other}}, '工具调用'),
                ({'toolCallId': 'c', 'rawInput': {'CommandLine': 'dir'}}, '工具调用'),
                ({'toolCallId': 'a', 'status': 'failed'}, '读取失败'),
            ]:
                with self.subTest(update=update), self.assertRaisesRegex(agy.AntigravityError, error):
                    session.check_tool(update)
            with self.assertRaisesRegex(agy.AntigravityError, '工具调用'):
                _Session(FakeProcess([])).check_tool({'toolCallId': 'a', 'rawInput': {'Path': staged}})

    async def test_acp_audio_turn_uses_reader_agent_and_cleans_up(self):
        import antigravity_acp

        options = [{'id': 'model', 'currentValue': 'gemini-3.8-flash'}, {'id': 'thought_level', 'currentValue': 'high'}]
        process = FakeProcess([
            {'id': 1, 'result': {'protocolVersion': 1}},
            {'id': 2, 'result': {'sessionId': 's', 'configOptions': options}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'available_commands_update', 'availableCommands': []}}},
            {'method': 'session/update', 'params': {'sessionId': 's', 'update': {
                'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '听到了'}}}},
            {'id': 3, 'result': {'stopReason': 'end_turn'}},
        ])
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            audio = Path(directory) / 'voice.webm'
            audio.write_bytes(b'webm-audio')
            prepare = agy.prepare_chat_workspace
            with patch.object(agy, 'find_binary', return_value='agy.exe'), patch.object(
                agy, 'prepare_chat_workspace', lambda vision=False: prepare(workspace, vision=vision)
            ), patch.object(antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)) as spawn, \
                    patch('antigravity_acp.terminate_process_tree', new_callable=AsyncMock), \
                    patch('system_logs.record_cli_prompt', new_callable=AsyncMock) as record:
                events = [event async for event in antigravity_acp.stream('[User]\n听听', 'gemini-3.8-flash-high',
                                                                          audio_paths=(str(audio),))]
            self.assertIn(('text', '听到了'), events)
            self.assertIn(agy.VISION_AGENT_NAME, spawn.call_args.args)
            prompt = next(json.loads(c.args[0])['params']['prompt'][0]['text']
                          for c in process.stdin.write.call_args_list
                          if json.loads(c.args[0]).get('method') == 'session/prompt')
            self.assertEqual(record.await_args.args, (prompt,))
            self.assertEqual(record.await_args.kwargs['instructions_file'].name, f'{agy.VISION_AGENT_NAME}.md')
            self.assertIn('音频1：', prompt)
            self.assertTrue(prompt.endswith('[User]\n听听'))
            self.assertFalse((workspace / '.agents/image-input.json').exists())
            self.assertEqual(list((workspace / 'images').iterdir()), [])
            self.assertTrue(audio.exists())

    async def test_vision_model_moments_keep_images_for_native_reading(self):
        from routes import moments

        messages = [{'role': 'user', 'content': '看图', 'attachments': ['/uploads/photo.png']}]
        with patch.object(
            moments, 'model_config',
            side_effect=lambda key: (
                {'provider': 'antigravity_cli', 'vision': True}
                if key == 'vision-test' else None
            ),
        ), patch.object(
            moments, '_sentinel_describe_images', AsyncMock(return_value=[])
        ) as sentinel, patch.object(moments, '_messages_have_images', return_value=True):
            self.assertEqual(await moments._prepare_moment_messages_for_model(messages, 'vision-test'), messages)
        sentinel.assert_not_awaited()


class LiveAcpProcess:
    def __init__(self, *, supports_close=True, cancel_behavior='cancelled', on_prompt=None):
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.returncode = None
        self.pid = None
        self.supports_close = supports_close
        self.cancel_behavior = cancel_behavior
        self.on_prompt = on_prompt
        self.requests = []
        self.session_seq = 0
        self.active_prompt = None
        self.wait = AsyncMock(side_effect=self._wait)
        self.stdin = unittest.mock.Mock()
        self.stdin.write = self._write
        self.stdin.drain = AsyncMock()
        self.stdin.close = self._close_stdin
        self.stdin.wait_closed = AsyncMock()

    async def _wait(self):
        return 0 if self.returncode is None else self.returncode

    def _close_stdin(self):
        if self.returncode is None:
            self.returncode = 0
        self.stdout.feed_eof()
        self.stderr.feed_eof()

    def kill(self):
        self.returncode = -9
        self.stdout.feed_eof()
        self.stderr.feed_eof()

    def emit(self, payload):
        self.stdout.feed_data((json.dumps(payload, ensure_ascii=False) + '\n').encode())

    def _write(self, raw):
        message = json.loads(raw)
        self.requests.append(message)
        method = message.get('method')
        req_id = message.get('id')
        if method == 'initialize':
            caps = {'promptCapabilities': {'image': True}}
            if self.supports_close:
                caps['sessionCapabilities'] = {'close': {}}
            self.emit({'id': req_id, 'result': {'protocolVersion': 1, 'agentCapabilities': caps}})
        elif method == 'session/new':
            self.session_seq += 1
            session_id = f's-{self.session_seq}'
            self.emit({'id': req_id, 'result': {
                'sessionId': session_id,
                'configOptions': [
                    {'id': 'model', 'currentValue': 'gemini-4-neon'},
                    {'id': 'thought_level', 'currentValue': 'high'},
                ],
            }})
            self.emit({'method': 'session/update', 'params': {
                'sessionId': session_id,
                'update': {'sessionUpdate': 'available_commands_update', 'availableCommands': []},
            }})
        elif method == 'session/set_config_option':
            self.emit({'id': req_id, 'result': {'configOptions': [
                {'id': 'model', 'currentValue': 'gemini-4-neon'},
                {'id': 'thought_level', 'currentValue': message['params']['value']},
            ]}})
        elif method == 'session/prompt':
            session_id = message['params']['sessionId']
            if self.on_prompt:
                self.active_prompt = (req_id, session_id)
                self.on_prompt(self, req_id, session_id, message['params'])
            else:
                self.emit({'method': 'session/update', 'params': {
                    'sessionId': session_id,
                    'update': {'sessionUpdate': 'agent_message_chunk',
                               'content': {'type': 'text', 'text': f'reply-{self.session_seq}'}},
                }})
                self.emit({'id': req_id, 'result': {'stopReason': 'end_turn'}})
        elif method == 'session/cancel':
            if self.active_prompt and self.cancel_behavior == 'cancelled':
                prompt_id, _ = self.active_prompt
                self.active_prompt = None
                self.emit({'id': prompt_id, 'result': {'stopReason': 'cancelled'}})
            elif self.cancel_behavior == 'eof':
                self.kill()
        elif method == 'session/close':
            self.emit({'id': req_id, 'result': {}})


class AntigravityPersistentAcpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import antigravity_acp

        self.addAsyncCleanup(antigravity_acp.shutdown)
        self.permission_patch = patch.object(agy, 'require_chat_permissions', create=True)
        self.permission_patch.start()
        self.addCleanup(self.permission_patch.stop)

    def _workspace_patches(self, workspace):
        import antigravity_acp

        prepare = agy.prepare_chat_workspace
        return contextlib_patches([
            patch.object(agy, 'find_binary', return_value='agy.exe'),
            patch.object(agy, 'prepare_chat_workspace', lambda vision=False: prepare(workspace, vision=vision)),
            patch('system_logs.record_cli_prompt', new_callable=AsyncMock),
            patch.object(antigravity_acp, 'terminate_process_tree', side_effect=lambda p: p.kill()),
        ])

    async def test_acp_omits_client_info_disables_telemetry_and_reuses_persistent_worker(self):
        import antigravity_acp

        live = LiveAcpProcess(supports_close=True)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            with self._workspace_patches(workspace), patch.object(
                antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(return_value=live)
            ) as spawn:
                first = [e async for e in antigravity_acp.stream('[User]\n你好', 'gemini-4-neon-high')]
                second = [e async for e in antigravity_acp.stream('[User]\n再见', 'gemini-4-neon-low')]

            self.assertEqual(spawn.await_count, 1)
            self.assertEqual(antigravity_acp.IDLE_TIMEOUT, 30 * 60)
            self.assertIn('--disable-telemetry', spawn.call_args.args)
            init_req = next(r for r in live.requests if r.get('method') == 'initialize')
            self.assertNotIn('clientInfo', init_req['params'])
            self.assertEqual([r.get('method') for r in live.requests].count('initialize'), 1)
            self.assertEqual([r.get('method') for r in live.requests].count('session/new'), 2)
            self.assertEqual([r.get('method') for r in live.requests].count('session/close'), 2)
            req_ids = [r['id'] for r in live.requests if 'id' in r]
            self.assertEqual(req_ids, list(range(1, len(req_ids) + 1)))
            self.assertIn(('text', 'reply-1'), first)
            self.assertIn(('text', 'reply-2'), second)

    async def test_acp_serializes_turns_and_prioritizes_foreground_over_background(self):
        import antigravity_acp
        from generation_control import Generation

        started = asyncio.Event()
        release = asyncio.Event()
        active = 0
        max_active = 0
        order = []

        def on_prompt(proc, req_id, session_id, params):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            text = params['prompt'][0]['text']
            if 'turn-1' in text:
                started.set()

                async def finish():
                    nonlocal active
                    await release.wait()
                    order.append('turn-1')
                    active -= 1
                    proc.emit({'method': 'session/update', 'params': {
                        'sessionId': session_id,
                        'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'r1'}},
                    }})
                    proc.emit({'id': req_id, 'result': {'stopReason': 'end_turn'}})

                spawn_background_task(finish())
            else:
                label = 'foreground' if 'fg-turn' in text else 'background'
                order.append(label)
                active -= 1
                proc.emit({'method': 'session/update', 'params': {
                    'sessionId': session_id,
                    'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': label}},
                }})
                proc.emit({'id': req_id, 'result': {'stopReason': 'end_turn'}})

        live = LiveAcpProcess(on_prompt=on_prompt)
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            with self._workspace_patches(workspace), patch.object(
                antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(return_value=live)
            ):
                async def collect(prompt):
                    return [e async for e in antigravity_acp.stream(prompt, 'gemini-4-neon-high')]

                t1 = asyncio.create_task(collect('turn-1'))
                await started.wait()
                t_bg = asyncio.create_task(collect('bg-turn'))
                scope = Generation('private', 'prio-conv', 'prio-gen')
                t_fg = scope.start(collect('fg-turn'))
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                release.set()
                await asyncio.gather(t1, t_bg, t_fg)

        self.assertEqual(max_active, 1)
        self.assertEqual(order, ['turn-1', 'foreground', 'background'])

    async def test_acp_background_cooldown_applies_only_to_background_turns(self):
        import antigravity_acp
        from generation_control import Generation

        live = LiveAcpProcess()
        sleep_delays = []
        real_sleep = asyncio.sleep

        async def record_sleep(delay, *args, **kwargs):
            if delay > 0:
                sleep_delays.append(delay)
            return await real_sleep(0)

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            with self._workspace_patches(workspace), patch.object(
                antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(return_value=live)
            ), patch.object(antigravity_acp, 'BACKGROUND_COOLDOWN', 0.5), patch.object(
                antigravity_acp.asyncio, 'sleep', record_sleep
            ):
                _ = [e async for e in antigravity_acp.stream('initial', 'gemini-4-neon-high')]
                scope = Generation('private', 'cd-conv', 'cd-gen')
                _ = await scope.start(self._collect_acp('fg', 'gemini-4-neon-high'))
                self.assertEqual(sleep_delays, [])
                _ = [e async for e in antigravity_acp.stream('bg', 'gemini-4-neon-high')]
                self.assertEqual(len(sleep_delays), 1)
                self.assertGreater(sleep_delays[0], 0)
                self.assertLessEqual(sleep_delays[0], 0.5)

    async def test_acp_cancel_keeps_worker_on_clean_stop_and_recovers_on_timeout(self):
        import antigravity_acp

        for behavior, expected_spawns, expected_terminates in [
            ('cancelled', 1, 0),
            ('timeout', 2, 1),
        ]:
            with self.subTest(behavior=behavior):
                await antigravity_acp.shutdown()
                started = asyncio.Event()

                def on_prompt(proc, req_id, session_id, params):
                    if 'hang' in params['prompt'][0]['text']:
                        started.set()
                    else:
                        proc.emit({'method': 'session/update', 'params': {
                            'sessionId': session_id,
                            'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'ok'}},
                        }})
                        proc.emit({'id': req_id, 'result': {'stopReason': 'end_turn'}})

                processes = [
                    LiveAcpProcess(cancel_behavior=behavior, on_prompt=on_prompt),
                    LiveAcpProcess(cancel_behavior=behavior, on_prompt=on_prompt),
                ]
                with tempfile.TemporaryDirectory() as directory:
                    workspace = Path(directory) / 'workspace'
                    with self._workspace_patches(workspace), patch.object(
                        antigravity_acp, 'CANCEL_WAIT_TIMEOUT', 0.02
                    ), patch.object(
                        antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(side_effect=processes)
                    ) as spawn, patch.object(
                        antigravity_acp, 'terminate_process_tree', side_effect=lambda p: p.kill()
                    ) as terminate:
                        task = asyncio.create_task(self._collect_acp('hang', 'gemini-4-neon-high'))
                        await started.wait()
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                        self.assertIn('session/cancel', [r.get('method') for r in processes[0].requests])
                        self.assertEqual(terminate.await_count, expected_terminates)
                        events = await self._collect_acp('next', 'gemini-4-neon-high')
                        self.assertIn(('text', 'ok'), events)
                        self.assertEqual(spawn.await_count, expected_spawns)

    async def test_acp_audio_turn_replaces_idle_companion_and_closes_vision_worker(self):
        import antigravity_acp

        companion = LiveAcpProcess()
        vision = LiveAcpProcess()
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            audio = Path(directory) / 'voice.webm'
            audio.write_bytes(b'webm-audio')
            with self._workspace_patches(workspace), patch.object(
                antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(side_effect=[companion, vision])
            ) as spawn, patch.object(
                antigravity_acp, 'terminate_process_tree', side_effect=lambda p: p.kill()
            ) as terminate:
                await self._collect_acp('hi', 'gemini-4-neon-high')
                self.assertEqual(terminate.await_count, 0)
                await self._collect_acp('listen', 'gemini-4-neon-high', audio_paths=(str(audio),))
                self.assertEqual(spawn.await_count, 2)
                self.assertEqual(terminate.await_count, 2)
                self.assertIsNone(antigravity_acp._worker)

    async def test_acp_shutdown_terminates_persistent_worker(self):
        import antigravity_acp

        live = LiveAcpProcess()
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            with self._workspace_patches(workspace), patch.object(
                antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(return_value=live)
            ), patch.object(
                antigravity_acp, 'terminate_process_tree', side_effect=lambda p: p.kill()
            ) as terminate:
                await self._collect_acp('hi', 'gemini-4-neon-high')
                self.assertIsNotNone(antigravity_acp._worker)
                await antigravity_acp.shutdown()
                self.assertIsNone(antigravity_acp._worker)
                self.assertEqual(terminate.await_count, 1)

    async def test_acp_worker_rotates_after_max_turns_and_max_age(self):
        import antigravity_acp

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            with self.subTest(reason='max_turns'):
                await antigravity_acp.shutdown()
                processes = [LiveAcpProcess(), LiveAcpProcess()]
                with self._workspace_patches(workspace), patch.object(
                    antigravity_acp, 'MAX_WORKER_TURNS', 2
                ), patch.object(
                    antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(side_effect=processes)
                ) as spawn, patch.object(
                    antigravity_acp, 'terminate_process_tree', side_effect=lambda p: p.kill()
                ) as terminate:
                    await self._collect_acp('turn-1', 'gemini-4-neon-high')
                    self.assertEqual(spawn.await_count, 1)
                    self.assertEqual(terminate.await_count, 0)
                    await self._collect_acp('turn-2', 'gemini-4-neon-high')
                    self.assertEqual(spawn.await_count, 1)
                    self.assertEqual(terminate.await_count, 1)
                    self.assertIsNone(antigravity_acp._worker)
                    await self._collect_acp('turn-3', 'gemini-4-neon-high')
                    self.assertEqual(spawn.await_count, 2)
                    self.assertEqual(antigravity_acp._worker.turns, 1)

            with self.subTest(reason='max_age'):
                await antigravity_acp.shutdown()
                processes = [LiveAcpProcess(), LiveAcpProcess()]
                with self._workspace_patches(workspace), patch.object(
                    antigravity_acp, 'MAX_WORKER_AGE', 10.0
                ), patch.object(
                    antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(side_effect=processes)
                ) as spawn, patch.object(
                    antigravity_acp, 'terminate_process_tree', side_effect=lambda p: p.kill()
                ) as terminate:
                    await self._collect_acp('turn-1', 'gemini-4-neon-high')
                    self.assertEqual(spawn.await_count, 1)
                    antigravity_acp._worker.started_at -= 20.0
                    await self._collect_acp('turn-2', 'gemini-4-neon-high')
                    self.assertEqual(spawn.await_count, 2)
                    self.assertEqual(terminate.await_count, 1)
                    self.assertEqual(antigravity_acp._worker.turns, 1)

    async def test_acp_reused_worker_dead_pipe_recovers_transparently(self):
        import antigravity_acp

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            for mode in ('broken_pipe', 'eof'):
                with self.subTest(mode=mode):
                    await antigravity_acp.shutdown()
                    first = LiveAcpProcess()
                    second = LiveAcpProcess()
                    with self._workspace_patches(workspace), patch.object(
                        antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(side_effect=[first, second])
                    ) as spawn, patch.object(
                        antigravity_acp, 'terminate_process_tree', side_effect=lambda p: p.kill()
                    ) as terminate:
                        events1 = await self._collect_acp('turn-1', 'gemini-4-neon-high')
                        self.assertIn(('text', 'reply-1'), events1)
                        self.assertEqual(spawn.await_count, 1)

                        # Simulate pipe death while idle even before returncode/at_eof updates.
                        original_write = first.stdin.write

                        def fail_next_session_new(raw):
                            msg = json.loads(raw)
                            if msg.get('method') == 'session/new':
                                if mode == 'broken_pipe':
                                    raise BrokenPipeError('pipe closed')
                                first.stdout.feed_eof()
                                return
                            original_write(raw)

                        first.stdin.write = fail_next_session_new
                        events2 = await self._collect_acp('turn-2', 'gemini-4-neon-high')
                        self.assertIn(('text', 'reply-1'), events2)
                        self.assertEqual(spawn.await_count, 2)
                        self.assertEqual(terminate.await_count, 1)

    async def test_acp_rotates_worker_when_system_identity_changes_and_embeds_vision_identity(self):
        import antigravity_acp

        processes = [LiveAcpProcess(supports_close=True), LiveAcpProcess(supports_close=True)]
        prepare = agy.prepare_chat_workspace
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'workspace'
            audio = Path(directory) / 'clip.wav'
            audio.write_bytes(b'RIFFtest')
            with contextlib_patches([
                patch.object(agy, 'find_binary', return_value='agy.exe'),
                patch.object(
                    agy, 'prepare_chat_workspace',
                    lambda vision=False, system_identity='': prepare(
                        workspace, vision=vision, system_identity=system_identity
                    ),
                ),
                patch('system_logs.record_cli_prompt', new_callable=AsyncMock),
                patch.object(antigravity_acp, 'terminate_process_tree', side_effect=lambda p: p.kill()),
            ]), patch.object(
                antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(side_effect=processes)
            ) as spawn:
                # Same identity reuses persistent worker
                await self._collect_acp('t1', 'gemini-4-neon-high', system_identity='主AI核心身份')
                await self._collect_acp('t2', 'gemini-4-neon-high', system_identity='主AI核心身份')
                self.assertEqual(spawn.await_count, 1)
                companion_md = (workspace / '.agents/agents/home-companion.md').read_text(encoding='utf-8')
                self.assertIn('# System Prompt\n\n主AI核心身份', companion_md)

                # Switching to secondary AI identity rewrites profile and spawns a fresh worker
                await self._collect_acp('t3', 'gemini-4-neon-high', system_identity='副AI核心身份')
                self.assertEqual(spawn.await_count, 2)
                companion_md = (workspace / '.agents/agents/home-companion.md').read_text(encoding='utf-8')
                self.assertIn('# System Prompt\n\n副AI核心身份', companion_md)
                self.assertNotIn('主AI核心身份', companion_md)

                # Vision/audio turn embeds identity while keeping audio-read guidance
                with patch.object(
                    antigravity_acp.asyncio, 'create_subprocess_exec', AsyncMock(return_value=LiveAcpProcess())
                ):
                    await self._collect_acp(
                        't4', 'gemini-4-neon-high', audio_paths=(str(audio),), system_identity='副AI核心身份'
                    )
                vision_md = (workspace / '.agents/agents/home-companion-vision.md').read_text(encoding='utf-8')
                self.assertIn('# System Prompt\n\n副AI核心身份', vision_md)
                self.assertIn('read_file', vision_md)

    @staticmethod
    async def _collect_acp(prompt, model, audio_paths=(), system_identity=''):
        import antigravity_acp
        kwargs = {'audio_paths': audio_paths}
        if system_identity:
            kwargs['system_identity'] = system_identity
        return [e async for e in antigravity_acp.stream(prompt, model, **kwargs)]


def contextlib_patches(patches):
    from contextlib import ExitStack
    stack = ExitStack()
    for p in patches:
        stack.enter_context(p)
    return stack


if __name__ == '__main__':
    unittest.main()
