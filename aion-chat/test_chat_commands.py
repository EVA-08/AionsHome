"""Characterization tests for private-chat tool commands (ticket #78).

These exercise the command helpers at their observable seam: cleaned text,
external calls and persisted system messages.  They are independent of where
the implementation lives, so they kept guarding behavior while the commands
moved to ``services.chat_commands`` and ``routes.chat.commands``.
"""

from __future__ import annotations

import contextlib
import json
import pathlib
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import aiosqlite

from services import chat_commands as chat


def _message_table_sql() -> str:
    return (
        "CREATE TABLE messages ("
        "id TEXT PRIMARY KEY, conv_id TEXT, role TEXT, content TEXT, "
        "created_at REAL, attachments TEXT)"
    )


@contextlib.asynccontextmanager
async def _test_db(db_path: pathlib.Path):
    db = await aiosqlite.connect(db_path)
    try:
        yield db
    finally:
        await db.close()


class HomeCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_home_command_cleans_tag_and_reports_tool_result(self):
        payload = {
            "ok": True,
            "entity": {
                "state": "on",
                "attributes": {"current_temperature": 23, "unit_of_measurement": "°C"},
            },
        }
        call_tool = AsyncMock(
            return_value=[{"type": "text", "text": json.dumps(payload)}]
        )
        with (
            patch.object(chat.mcp_manager, "is_connected", return_value=True),
            patch.object(chat.mcp_manager, "call_tool", new=call_tool),
        ):
            cleaned = await chat.process_home_commands(
                "好的 [HOME:state|客厅灯] 已经处理"
            )

        self.assertNotIn("[HOME:", cleaned)
        self.assertIn("智能家居：客厅灯 当前状态 on", cleaned)
        self.assertIn("当前 23°C", cleaned)
        call_tool.assert_awaited_once()
        self.assertEqual(call_tool.await_args.args[1], "get_alias_state")
        self.assertEqual(call_tool.await_args.args[2], {"alias": "客厅灯"})

    async def test_home_command_reports_incomplete_and_unknown_actions(self):
        with (
            patch.object(chat.mcp_manager, "is_connected", return_value=True),
            patch.object(chat.mcp_manager, "call_tool", new=AsyncMock()),
        ):
            cleaned = await chat.process_home_commands(
                "[HOME:on] [HOME:explode|客厅灯]"
            )

        self.assertIn("指令格式不完整", cleaned)
        self.assertIn("不支持的智能家居动作：explode", cleaned)

    async def test_home_text_without_commands_is_unchanged(self):
        text = "今天天气不错"
        self.assertEqual(await chat.process_home_commands(text), text)


class WishCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_wish_command_creates_shared_wish_and_strips_tag(self):
        create_wish = AsyncMock()
        with patch("wish_pool.create_wish", new=create_wish):
            cleaned = await chat.process_wish_commands(
                "希望 [许愿：去海边看日出] 可以实现",
                author="aion",
                source_type="chat_command",
                source_ref="conv-1:msg-2",
            )

        self.assertNotIn("许愿", cleaned)
        create_wish.assert_awaited_once_with(
            author="aion",
            content="去海边看日出",
            visibility="shared",
            origin="chat_command",
            source_type="chat_command",
            source_ref="conv-1:msg-2",
        )

    async def test_wish_text_without_commands_is_unchanged(self):
        text = "没有愿望"
        self.assertEqual(
            await chat.process_wish_commands(
                text, author="aion", source_type="chat_command"
            ),
            text,
        )


class SystemMessageTests(unittest.IsolatedAsyncioTestCase):
    async def _run_with_db(self, coro_factory):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = pathlib.Path(temp_dir) / "messages.db"
            async with aiosqlite.connect(db_path) as db:
                await db.execute(_message_table_sql())
                await db.commit()

            broadcasts = AsyncMock()
            with (
                patch.object(chat, "get_db", lambda: _test_db(db_path)),
                patch.object(chat.manager, "broadcast", broadcasts),
            ):
                result = await coro_factory()

            async with aiosqlite.connect(db_path) as db:
                rows = await (
                    await db.execute(
                        "SELECT role, content, attachments FROM messages"
                    )
                ).fetchall()
            return result, rows, broadcasts

    async def test_toy_system_message_uses_preset_name(self):
        _, rows, broadcasts = await self._run_with_db(
            lambda: chat.toy_sys_msg("conv-1", ["3", "STOP"])
        )

        self.assertEqual(2, len(rows))
        self.assertEqual("system", rows[0][0])
        self.assertEqual("❤️ AI · 心动3 · 暗流涌动", rows[0][1])
        self.assertEqual("system", rows[1][0])
        self.assertEqual("❤️ AI 停止了玩具", rows[1][1])
        self.assertEqual(2, broadcasts.await_count)

    async def test_music_system_message_records_cards_and_requests(self):
        record = AsyncMock()
        cards = [{"id": 7, "name": "夜曲", "artist": "周杰伦"}]
        _, rows, _ = await self._run_with_db(
            lambda: self._music_sys_msg_with_patch(cards, record)
        )

        self.assertEqual(1, len(rows))
        self.assertEqual("system", rows[0][0])
        self.assertEqual("🎵 AI点了一首《夜曲》- 周杰伦", rows[0][1])
        record.assert_awaited_once()
        self.assertEqual(record.await_args.args[0], cards[0])

    async def _music_sys_msg_with_patch(self, cards, record):
        with patch.object(chat, "record_music_request", new=record):
            return await chat.music_sys_msg("conv-1", cards)

    async def test_video_call_system_messages_cover_incoming_outgoing_and_duration(self):
        _, rows, _ = await self._run_with_db(self._video_call_messages)

        contents = [row[1] for row in rows]
        self.assertEqual(
            ["📹 AI打来了视频电话", "📹 你拨打了视频电话", "📹【AI视频通话 01:05】"],
            contents,
        )

    async def _video_call_messages(self):
        await chat.video_call_incoming_sys_msg("conv-1")
        await chat.video_call_outgoing_sys_msg("conv-1")
        await chat.video_call_sys_msg("conv-1", 65)

    async def test_wechat_system_message_keeps_order_attachment(self):
        _, rows, _ = await self._run_with_db(
            lambda: chat.wechat_sys_msg(
                "conv-1", "本条为微信消息：去看手机", after_msg_id="msg-9"
            )
        )

        self.assertEqual(1, len(rows))
        self.assertEqual("本条为微信消息：去看手机", rows[0][1])
        self.assertEqual(
            [{"type": "system_notice_order", "after_msg_id": "msg-9"}],
            json.loads(rows[0][2]),
        )


class WechatCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_wechat_command_cleans_text_and_saves_system_message(self):
        cleaned = "已经发到微信了。"
        received = {}

        async def fake_process(full_text, **kwargs):
            received["text"] = full_text
            received.update(kwargs)
            await kwargs["save_system_message"]("已经发到微信了。")
            return cleaned, [{"content": "去看手机"}]

        wechat_sys = AsyncMock()

        with (
            patch.object(chat.wechat_bridge, "process_wechat_outbound_commands", new=fake_process),
            patch.object(chat, "wechat_sys_msg", new=wechat_sys),
        ):
            result = await chat.process_private_wechat_commands(
                "去看手机", "conv-1", "msg-2"
            )

        self.assertEqual(cleaned, result)
        self.assertEqual("去看手机", received["text"])
        self.assertEqual("aion_private", received["source_type"])
        self.assertEqual("conv-1", received["source_id"])
        self.assertEqual("msg-2", received["source_msg_id"])
        wechat_sys.assert_awaited_once_with(
            "conv-1", "已经发到微信了。", after_msg_id="msg-2"
        )


class CommandParsingTests(unittest.TestCase):
    def test_strip_toy_commands_respects_legacy_gate(self):
        from routes.chat import commands

        with patch.object(chat, "allow_legacy_toy", return_value=True):
            text, matches = commands.strip_toy_commands(
                "先这样 [TOY:3] 再这样 [TOY:STOP]"
            )
        self.assertEqual("先这样  再这样", text)
        self.assertEqual(["3", "STOP"], matches)

        with patch.object(chat, "allow_legacy_toy", return_value=False):
            text, matches = commands.strip_toy_commands("先这样 [TOY:3] 再这样")
        self.assertEqual("先这样  再这样", text)
        self.assertEqual([], matches)

    def test_strip_pet_commands_hides_tags(self):
        from routes.chat import commands

        text, matches = commands.strip_pet_commands("你好 [PET:dance] ")
        self.assertEqual("你好", text)
        self.assertEqual(["dance"], matches)

    def test_strip_video_call_command_reports_trigger(self):
        from routes.chat import commands

        self.assertEqual(
            ("稍等", True), commands.strip_video_call_command("稍等 [视频电话]")
        )
        self.assertEqual(
            ("没有命令", False), commands.strip_video_call_command("没有命令")
        )


class VideoCallRingTests(unittest.IsolatedAsyncioTestCase):
    async def test_ring_falls_back_to_broadcast_when_last_sender_is_unreachable(self):
        sent = []
        broadcast = []

        class FakeManager:
            _last_sender_client_id = "client-1"

            async def send_to_last_sender(self, payload):
                sent.append(payload)
                return False

            async def broadcast(self, payload):
                broadcast.append(payload)

        with (
            patch.object(chat, "manager", FakeManager()),
            patch.object(chat.asyncio, "sleep", new=AsyncMock()),
        ):
            await chat.delayed_video_call({"type": "video_call_incoming"})
        self.assertEqual(len(sent), 1)
        self.assertEqual(broadcast, [{"type": "video_call_ring", "data": {"type": "video_call_incoming"}}])

    async def test_ring_prefers_reachable_last_sender(self):
        sent = []
        broadcast = []

        class FakeManager:
            _last_sender_client_id = "client-1"

            async def send_to_last_sender(self, payload):
                sent.append(payload)
                return True

            async def broadcast(self, payload):
                broadcast.append(payload)

        with (
            patch.object(chat, "manager", FakeManager()),
            patch.object(chat.asyncio, "sleep", new=AsyncMock()),
        ):
            await chat.delayed_video_call({"type": "video_call_incoming"})
        self.assertEqual(len(sent), 1)
        self.assertEqual(broadcast, [])


class MusicCommandTests(unittest.IsolatedAsyncioTestCase):
    def test_music_gateway_exposes_explicit_lazy_symbols(self):
        """No ``__getattr__`` proxy: only the two used symbols are exposed."""

        self.assertFalse(hasattr(type(chat.music), "__getattr__"))
        self.assertTrue(hasattr(chat.music, "search_songs"))
        self.assertTrue(hasattr(chat.music, "get_audio_url"))

    async def test_search_music_commands_resolves_first_result_and_hides_tags(self):
        songs = [
            {"id": 7, "name": "夜曲", "artist": "周杰伦"},
            {"id": 8, "name": "夜曲 live", "artist": "周杰伦"},
        ]
        with (
            patch.object(chat.music, "search_songs", return_value=songs),
            patch.object(chat.music, "get_audio_url", return_value="https://audio/7"),
        ):
            text, matches, cards = await chat.search_music_commands(
                "来一首 [MUSIC:夜曲] 好吗"
            )

        self.assertEqual("来一首  好吗", text)
        self.assertEqual(["夜曲"], matches)
        self.assertEqual(1, len(cards))
        self.assertEqual("https://audio/7", cards[0]["audio_url"])
        self.assertEqual([songs[1]], cards[0]["candidates"])

    async def test_search_music_commands_without_tags_is_unchanged(self):
        text = "不点歌"
        cleaned, matches, cards = await chat.search_music_commands(text)
        self.assertEqual((text, [], []), (cleaned, matches, cards))


class PillowCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_pillow_commands_keep_private_context_and_system_writer(self):
        process = AsyncMock(return_value="清理后")
        sys_msg = AsyncMock()
        with (
            patch.object(
                chat.hug_pillow_commands, "process_hug_pillow_commands", new=process
            ),
            patch.object(chat, "hug_pillow_sys_msg", new=sys_msg),
        ):
            result = await chat.process_pillow_commands(
                "原文 [拍拍抱枕:拍打开关]", conv_id="conv-1", ai_msg_id="msg-2"
            )
            await process.await_args.kwargs["save_system_message"]("通知")

        self.assertEqual("清理后", result)
        self.assertEqual("private", process.await_args.kwargs["source_type"])
        self.assertEqual("conv-1", process.await_args.kwargs["source_id"])
        self.assertEqual("msg-2", process.await_args.kwargs["source_msg_id"])
        sys_msg.assert_awaited_once_with("conv-1", "通知", after_msg_id="msg-2")


class LoungeCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_lounge_commands_start_visit_with_private_context(self):
        handler = AsyncMock(return_value=("清理后", []))
        start_visit = AsyncMock(return_value="friend-1")
        with (
            patch.object(
                chat.lounge_visit_commands,
                "handle_lounge_visit_commands",
                new=handler,
            ),
            patch.object(chat, "start_private_lounge_visit", new=start_visit),
        ):
            result = await chat.process_lounge_visit_commands(
                "去串门 [闲置串门:friend-1]",
                actor_id="aion",
                user_text="去串门",
                conv_id="conv-1",
                ai_msg_id="msg-2",
            )
            await handler.await_args.kwargs["start_visit"]("aion", "friend-1", "聊聊")

        self.assertEqual("清理后", result)
        self.assertEqual("aion", handler.await_args.kwargs["actor_id"])
        self.assertEqual("去串门", handler.await_args.kwargs["user_text"])
        start_visit.assert_awaited_once_with(
            "aion", "friend-1", "聊聊", conv_id="conv-1", ai_msg_id="msg-2"
        )


def test_video_call_system_message_endpoints_persist_messages(app_client):
    conv = app_client.post("/api/conversations", json={"title": "视频"}).json()

    incoming = app_client.post(
        "/api/video-call-init-sys-msg", json={"conv_id": conv["id"]}
    )
    assert incoming.status_code == 200
    assert incoming.json() == {"ok": True}

    finished = app_client.post(
        "/api/video-call-sys-msg", json={"conv_id": conv["id"], "duration": 65}
    )
    assert finished.status_code == 200
    assert finished.json() == {"ok": True}

    messages = app_client.get(f"/api/conversations/{conv['id']}/messages").json()
    contents = [row["content"] for row in messages if row["role"] == "system"]
    assert contents == ["📹 你拨打了视频电话", "📹【AI视频通话 01:05】"]


if __name__ == "__main__":
    unittest.main()
