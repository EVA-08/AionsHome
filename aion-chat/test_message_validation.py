"""HTTP-boundary contract for private-chat and chatroom edit/feedback validation.

Both routers share one validation helper (ticket #29), so every 400/404 and its
error text is pinned here on the real FastAPI surface. The app is served by a
plain ``TestClient`` and each router's ``get_db`` points at a temporary SQLite
file, so no lifespan or production data is involved.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import chat, chatroom
from routes.chat import history as chat_history_routes
from services import chat_history as chat_history_service
from services import chatroom_messages as chatroom_message_service


class MessageValidationHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "validation.db"

        async with aiosqlite.connect(self.path) as db:
            await db.executescript(
                """
                CREATE TABLE messages (
                    id TEXT PRIMARY KEY, conv_id TEXT, role TEXT, content TEXT,
                    created_at REAL, attachments TEXT, starred INTEGER,
                    ai_feedback_rating TEXT DEFAULT '', ai_feedback_reason TEXT DEFAULT '',
                    ai_feedback_created_at REAL, ai_feedback_updated_at REAL
                );
                CREATE TABLE chatroom_rooms (id TEXT PRIMARY KEY, type TEXT);
                CREATE TABLE chatroom_messages (
                    id TEXT PRIMARY KEY, room_id TEXT, sender TEXT, content TEXT,
                    created_at REAL, attachments TEXT,
                    ai_feedback_rating TEXT DEFAULT '', ai_feedback_reason TEXT DEFAULT '',
                    ai_feedback_created_at REAL, ai_feedback_updated_at REAL
                );
                INSERT INTO chatroom_rooms VALUES ('group', 'group');
                INSERT INTO chatroom_rooms VALUES ('dm', 'connor_1v1');
                """
            )
            await db.commit()

        self.broadcast = AsyncMock()
        self.export = AsyncMock()
        self.broadcast_synced = AsyncMock()
        for p in (
            patch.object(chat_history_service, "get_db", lambda: aiosqlite.connect(self.path)),
            patch.object(chatroom_message_service, "get_db", lambda: aiosqlite.connect(self.path)),
            patch.object(chat_history_service.manager, "broadcast", self.broadcast),
            patch.object(chat_history_routes, "export_conversation", self.export),
            patch.object(chatroom_message_service, "broadcast_synced", self.broadcast_synced),
        ):
            p.start()
            self.addCleanup(p.stop)

        app = FastAPI()
        app.include_router(chat.router)
        app.include_router(chatroom.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    async def insert_private(self, msg_id, role="assistant", content="原文"):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at, attachments, starred) "
                "VALUES (?,?,?,?,?,?,?)",
                (msg_id, "conv", role, content, 100.0, "[]", 0),
            )
            await db.commit()

    async def insert_chatroom(self, msg_id, sender="aion", room_id="group", content="原文"):
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "INSERT INTO chatroom_messages (id, room_id, sender, content, created_at, attachments) "
                "VALUES (?,?,?,?,?,?)",
                (msg_id, room_id, sender, content, 100.0, "[]"),
            )
            await db.commit()

    async def private_row(self, msg_id):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM messages WHERE id=?", (msg_id,))
            return await cur.fetchone()

    async def chatroom_row(self, msg_id):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM chatroom_messages WHERE id=?", (msg_id,))
            return await cur.fetchone()

    # ── Edit ────────────────────────────────────────────────────────────────

    async def test_edit_rejects_empty_content_on_both_sides(self):
        await self.insert_private("p")
        await self.insert_chatroom("c")
        for method, url in (
            (self.client.put, "/api/messages/p"),
            (self.client.put, "/api/chatroom/messages/c"),
        ):
            with self.subTest(url=url):
                response = method(url, json={"content": " \n "})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["detail"], "内容不能为空")
        self.assertEqual((await self.private_row("p"))["content"], "原文")
        self.assertEqual((await self.chatroom_row("c"))["content"], "原文")

    async def test_edit_returns_404_for_missing_message_on_both_sides(self):
        for url in ("/api/messages/missing", "/api/chatroom/messages/missing"):
            with self.subTest(url=url):
                response = self.client.put(url, json={"content": "新内容"})
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json()["detail"], "消息不存在")

    async def test_edit_rejects_roles_outside_each_scope(self):
        await self.insert_private("p-system", role="system")
        await self.insert_chatroom("c-system", sender="system")
        private = self.client.put("/api/messages/p-system", json={"content": "新内容"})
        room = self.client.put("/api/chatroom/messages/c-system", json={"content": "新内容"})
        self.assertEqual(private.status_code, 400)
        self.assertEqual(private.json()["detail"], "只能编辑聊天消息")
        self.assertEqual(room.status_code, 400)
        self.assertEqual(room.json()["detail"], "这里只能编辑 AI 回复")

    async def test_edit_success_updates_content_and_keeps_each_broadcast(self):
        await self.insert_private("p")
        await self.insert_chatroom("c")

        private = self.client.put("/api/messages/p", json={"content": "私聊新内容"})
        self.assertEqual(private.status_code, 200)
        self.assertEqual(private.json()["message"]["content"], "私聊新内容")
        self.assertEqual((await self.private_row("p"))["content"], "私聊新内容")
        event = self.broadcast.await_args.args[0]
        self.assertEqual(event["type"], "msg_updated")
        self.assertEqual(event["data"]["id"], "p")
        self.assertEqual(event["data"]["content"], "私聊新内容")
        self.export.assert_awaited_once()

        room = self.client.put("/api/chatroom/messages/c", json={"content": "聊天室新内容"})
        self.assertEqual(room.status_code, 200)
        self.assertEqual(room.json()["message"]["content"], "聊天室新内容")
        self.assertEqual((await self.chatroom_row("c"))["content"], "聊天室新内容")
        synced = self.broadcast_synced.await_args.args[1]
        self.assertEqual(synced["type"], "chatroom_msg_updated")
        self.assertEqual(synced["data"]["id"], "c")
        self.assertEqual(synced["data"]["content"], "聊天室新内容")

    # ── Feedback ───────────────────────────────────────────────────────────

    async def test_feedback_rejects_bad_rating_and_requires_reason_on_both_sides(self):
        await self.insert_private("p")
        await self.insert_chatroom("c")
        for url in ("/api/messages/p/feedback", "/api/chatroom/messages/c/feedback"):
            with self.subTest(url=url):
                bad_rating = self.client.patch(
                    url, json={"rating": "meh", "reason": "好"}
                )
                self.assertEqual(bad_rating.status_code, 400)
                self.assertEqual(
                    bad_rating.json()["detail"], "rating must be like or dislike"
                )
                no_reason = self.client.patch(
                    url, json={"rating": "like", "reason": "  "}
                )
                self.assertEqual(no_reason.status_code, 400)
                self.assertEqual(no_reason.json()["detail"], "reason is required")

    async def test_feedback_returns_404_for_missing_message_on_both_sides(self):
        for url in ("/api/messages/missing/feedback", "/api/chatroom/messages/missing/feedback"):
            with self.subTest(url=url):
                response = self.client.patch(
                    url, json={"rating": "like", "reason": "好"}
                )
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json()["detail"], "message not found")

    async def test_feedback_rejects_non_ai_actor_on_both_sides(self):
        await self.insert_private("p", role="user")
        await self.insert_chatroom("c-group", sender="user", room_id="group")
        await self.insert_chatroom("c-dm", sender="aion", room_id="dm")
        private = self.client.patch(
            "/api/messages/p/feedback", json={"rating": "like", "reason": "好"}
        )
        group = self.client.patch(
            "/api/chatroom/messages/c-group/feedback", json={"rating": "like", "reason": "好"}
        )
        dm = self.client.patch(
            "/api/chatroom/messages/c-dm/feedback", json={"rating": "like", "reason": "好"}
        )
        self.assertEqual(private.status_code, 400)
        self.assertEqual(private.json()["detail"], "only assistant messages can be rated")
        self.assertEqual(group.status_code, 400)
        self.assertEqual(group.json()["detail"], "only AI messages can be rated here")
        self.assertEqual(dm.status_code, 400)
        self.assertEqual(dm.json()["detail"], "only AI messages can be rated here")

    async def test_feedback_success_persists_and_keeps_each_broadcast(self):
        await self.insert_private("p")
        await self.insert_chatroom("c-group", sender="aion", room_id="group")
        await self.insert_chatroom("c-dm", sender="connor", room_id="dm")

        private = self.client.patch(
            "/api/messages/p/feedback", json={"rating": "like", "reason": "很有帮助"}
        )
        self.assertEqual(private.status_code, 200)
        self.assertEqual(private.json()["message"]["ai_feedback_rating"], "like")
        row = await self.private_row("p")
        self.assertEqual(row["ai_feedback_rating"], "like")
        self.assertEqual(row["ai_feedback_reason"], "很有帮助")
        event = self.broadcast.await_args.args[0]
        self.assertEqual(event["type"], "msg_updated")
        self.assertEqual(event["data"]["id"], "p")

        for msg_id in ("c-group", "c-dm"):
            with self.subTest(msg_id=msg_id):
                response = self.client.patch(
                    f"/api/chatroom/messages/{msg_id}/feedback",
                    json={"rating": "dislike", "reason": "偏题"},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json()["message"]["ai_feedback_rating"], "dislike"
                )
                row = await self.chatroom_row(msg_id)
                self.assertEqual(row["ai_feedback_rating"], "dislike")
                self.assertEqual(row["ai_feedback_reason"], "偏题")
                synced = self.broadcast_synced.await_args.args[1]
                self.assertEqual(synced["type"], "chatroom_msg_updated")
                self.assertEqual(synced["data"]["id"], msg_id)


if __name__ == "__main__":
    unittest.main()
