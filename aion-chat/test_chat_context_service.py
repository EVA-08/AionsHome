"""Characterization for private-chat context/model behavior (ticket #77).

These tests pin externally observable behavior before the post-reply context
workflow (memory search, web search, POI, device activity, monitoring checks)
and private-chat model resolution move into ``services.chat_context``.  They are
written against the current definition module and retargeted to the service
after the move; the assertions describe behavior, not file layout.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import aiosqlite

from services import chat_context
from services import chat_followup_checks


def _sse_events(raw: str) -> list[dict]:
    """Parse the server-sent events out of a fully buffered stream body."""
    events = []
    for block in raw.split("\n\n"):
        block = block.strip()
        if not block or block.startswith(":"):
            continue
        for line in block.splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if payload:
                events.append(json.loads(payload))
    return events


async def _noop(*args, **kwargs):
    return None


def _assistant_contents(conv_id: str) -> list[str]:
    import database

    async def _fetch() -> list[str]:
        async with database.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT content FROM messages WHERE conv_id=? AND role='assistant' "
                "ORDER BY created_at, rowid",
                (conv_id,),
            )
            return [row["content"] for row in await cursor.fetchall()]

    return asyncio.run(_fetch())


def _db_factory(path: Path):
    return lambda: aiosqlite.connect(path)


async def _init_conversation_db(path: Path) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute(
            "CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT, model TEXT, created_at REAL, updated_at REAL)"
        )
        await db.execute(
            "CREATE TABLE messages (id TEXT PRIMARY KEY, conv_id TEXT, role TEXT, content TEXT, "
            "created_at REAL, attachments TEXT, reasoning_content TEXT DEFAULT '', model_key TEXT DEFAULT '')"
        )
        await db.execute(
            "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES ('conv-1','私聊','model',0,0)"
        )
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) "
            "VALUES ('u1','conv-1','user','附近有什么吃的',1,'[]')"
        )
        await db.commit()


async def _fetch_one(path: Path, sql: str):
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(sql)
        return await cursor.fetchone()


class PrivateModelResolutionTest(unittest.TestCase):
    def test_random_pool_wins_only_when_allowed(self):
        models = {
            "Fixed-Aion": {"provider": "gemini", "model": "fa"},
            "Pool-A1": {"provider": "gemini", "model": "pa1"},
        }
        cfg = {"aion_random_model_enabled": True, "aion_random_models": ["Pool-A1"]}
        with (
            patch.object(chat_context, "model_catalog_entries", return_value=models),
            patch.object(chat_context, "resolve_model_key", side_effect=lambda k: k),
            patch("chatroom.load_chatroom_config", return_value=cfg),
        ):
            self.assertEqual(
                chat_context._resolve_private_chat_model("Fixed-Aion", allow_random=True),
                ("Pool-A1", True),
            )
            self.assertEqual(
                chat_context._resolve_private_chat_model("Fixed-Aion", allow_random=False),
                ("Fixed-Aion", False),
            )

    def test_disabled_pool_falls_back_to_fixed_route(self):
        models = {"Fixed-Aion": {"provider": "gemini", "model": "fa"}}
        cfg = {"aion_random_model_enabled": False, "aion_random_models": ["Missing"]}
        with (
            patch.object(chat_context, "model_catalog_entries", return_value=models),
            patch.object(chat_context, "resolve_model_key", side_effect=lambda k: k),
            patch("chatroom.load_chatroom_config", return_value=cfg),
        ):
            self.assertEqual(
                chat_context._resolve_private_chat_model("Fixed-Aion", allow_random=True),
                ("Fixed-Aion", False),
            )


class MemorySearchFollowupTest(unittest.IsolatedAsyncioTestCase):
    async def test_command_scan_is_capability_gated(self):
        with patch.object(chat_context, "is_capability_enabled", return_value=True):
            requests = chat_context._private_memory_search_requests(
                "我去翻翻看。【MEMORY_SEARCH：过敏药|latest】"
            )
        self.assertEqual(["过敏药"], [request.query for request in requests])
        with patch.object(chat_context, "is_capability_enabled", return_value=False):
            self.assertEqual(
                chat_context._private_memory_search_requests("[MEMORY_SEARCH:过敏药|latest]"),
                [],
            )

    async def test_completion_rewrites_status_message_and_broadcasts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status.db"
            async with aiosqlite.connect(path) as db:
                await db.execute(
                    "CREATE TABLE messages (id TEXT, conv_id TEXT, role TEXT, content TEXT, created_at REAL, attachments TEXT)"
                )
                await db.execute(
                    "INSERT INTO messages VALUES (?,?,?,?,?,?)",
                    ("status-1", "conv-1", "system", "星野正在翻找记忆……", 1.0, "[]"),
                )
                await db.commit()

            broadcast = AsyncMock()
            with (
                patch.object(chat_context, "get_db", side_effect=_db_factory(path)),
                patch.object(chat_context.manager, "broadcast", broadcast),
            ):
                await chat_context._complete_private_memory_search_status(
                    "conv-1", "status-1", {"ai_name": "星野"}
                )

            row = await _fetch_one(path, "SELECT content FROM messages WHERE id='status-1'")
            self.assertEqual("星野翻找了记忆", row[0])
            self.assertEqual("msg_updated", broadcast.await_args.args[0]["type"])


class WebSearchFollowupTest(unittest.IsolatedAsyncioTestCase):
    async def test_results_enter_prompt_and_reply_is_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "web.db"
            await _init_conversation_db(path)
            captured: list[list[dict]] = []

            async def fake_stream(messages, model_key, temperature=None):
                captured.append(messages)
                yield "车站旁的"
                yield "星河面馆不错。"

            async def passthrough(text, **kwargs):
                return text

            with (
                patch.object(
                    chat_followup_checks,
                    "run_web_commands",
                    AsyncMock(return_value=["【搜索结果】星河面馆在车站旁"]),
                ),
                patch.object(
                    chat_followup_checks,
                    "load_worldbook",
                    return_value={"user_name": "用户", "ai_name": "AI"},
                ),
                patch.object(chat_followup_checks, "get_db", side_effect=_db_factory(path)),
                patch.object(chat_followup_checks, "stream_ai", new=fake_stream),
                patch.object(chat_followup_checks.manager, "any_tts_enabled", return_value=False),
                patch.object(chat_followup_checks.manager, "broadcast", AsyncMock()),
                patch.object(
                    chat_followup_checks, "with_band_vibration_attachment", AsyncMock(return_value=[])
                ),
                patch.object(chat_followup_checks, "export_conversation", AsyncMock()),
                patch("schedule._process_background_reply_commands", new=passthrough),
            ):
                await chat_followup_checks.perform_web_search_check(
                    "conv-1", "model-x", ["星河面馆"], []
                )

            prompt = captured[0][-1]["content"]
            self.assertIn("星河面馆在车站旁", prompt)
            self.assertIn("请根据这些结果自然回答用户", prompt)
            row = await _fetch_one(
                path, "SELECT content FROM messages WHERE id LIKE '%_web_reply'"
            )
            self.assertEqual("车站旁的星河面馆不错。", row[0])

    async def test_empty_commands_do_not_stream_or_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "web-empty.db"
            await _init_conversation_db(path)
            stream = AsyncMock()
            with (
                patch.object(chat_followup_checks, "get_db", side_effect=_db_factory(path)),
                patch.object(chat_followup_checks, "stream_ai", new=stream),
            ):
                await chat_followup_checks.perform_web_search_check("conv-1", "model-x", [], [])
            stream.assert_not_called()
            row = await _fetch_one(
                path, "SELECT COUNT(*) FROM messages WHERE id LIKE '%_web_reply'"
            )
            self.assertEqual(0, row[0])


class PoiFollowupTest(unittest.IsolatedAsyncioTestCase):
    async def test_poi_results_enter_prompt_and_notice_is_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "poi.db"
            await _init_conversation_db(path)
            captured: list[list[dict]] = []

            async def fake_stream(messages, model_key, temperature=None):
                captured.append(messages)
                yield "推荐你去星河面馆。"

            async def passthrough(text, **kwargs):
                return text

            with (
                patch(
                    "location.load_location_config",
                    return_value={"poi_types": {"美食": "050000"}, "poi_radius": 2000},
                ),
                patch("location.get_amap_key", return_value="amap-key"),
                patch(
                    "location.load_location_status",
                    return_value={"lng": 1.0, "lat": 2.0},
                ),
                patch(
                    "location.amap_regeo",
                    AsyncMock(return_value={"address": "某街", "adcode": "100000"}),
                ),
                patch(
                    "location.amap_poi_search",
                    AsyncMock(
                        return_value=[
                            {
                                "name": "星河面馆",
                                "distance": 120,
                                "rating": "4.8",
                                "cost": "30",
                                "address": "车站旁",
                            }
                        ]
                    ),
                ),
                patch("location.save_location_status"),
                patch("location.format_location_for_prompt", return_value="当前位置：某街"),
                patch.object(
                    chat_followup_checks,
                    "load_worldbook",
                    return_value={"user_name": "用户", "ai_name": "AI"},
                ),
                patch.object(chat_followup_checks, "get_db", side_effect=_db_factory(path)),
                patch.object(chat_followup_checks, "stream_ai", new=fake_stream),
                patch.object(chat_followup_checks.manager, "any_tts_enabled", return_value=False),
                patch.object(chat_followup_checks.manager, "broadcast", AsyncMock()),
                patch.object(
                    chat_followup_checks, "with_band_vibration_attachment", AsyncMock(return_value=[])
                ),
                patch.object(chat_followup_checks, "export_conversation", AsyncMock()),
                patch("schedule._process_background_reply_commands", new=passthrough),
            ):
                await chat_followup_checks.perform_poi_check("conv-1", "model-x", ["美食"])

            prompt = captured[0][-1]["content"]
            self.assertIn("星河面馆", prompt)
            self.assertIn("当前位置：某街", prompt)
            notice = await _fetch_one(
                path, "SELECT content FROM messages WHERE id LIKE '%_poi_sys'"
            )
            self.assertEqual("AI搜索了用户周边的美食信息", notice[0])
            row = await _fetch_one(
                path, "SELECT content FROM messages WHERE id LIKE '%_poi' AND role='assistant'"
            )
            self.assertEqual("推荐你去星河面馆。", row[0])


class ActivityFollowupTest(unittest.IsolatedAsyncioTestCase):
    async def test_device_activity_and_heart_rate_enter_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "activity.db"
            await _init_conversation_db(path)
            captured: list[list[dict]] = []

            async def fake_stream(messages, model_key, temperature=None):
                captured.append(messages)
                yield "散步回来啦。"

            async def passthrough(text, **kwargs):
                return text

            with (
                patch.object(
                    chat_followup_checks,
                    "get_activity_summary_for_prompt",
                    return_value="使用了微信；刷了视频",
                ),
                patch.object(
                    chat_followup_checks,
                    "get_user_dynamics_for_prompt",
                    return_value="在楼下散步",
                ),
                patch(
                    "health_context.build_heart_rate_prompt_block",
                    AsyncMock(return_value="心率 72"),
                ),
                patch.object(
                    chat_followup_checks,
                    "load_worldbook",
                    return_value={"user_name": "用户", "ai_name": "AI"},
                ),
                patch.object(chat_followup_checks, "get_db", side_effect=_db_factory(path)),
                patch.object(chat_followup_checks, "stream_ai", new=fake_stream),
                patch.object(chat_followup_checks.manager, "any_tts_enabled", return_value=False),
                patch.object(chat_followup_checks.manager, "broadcast", AsyncMock()),
                patch.object(
                    chat_followup_checks, "with_band_vibration_attachment", AsyncMock(return_value=[])
                ),
                patch.object(chat_followup_checks, "export_conversation", AsyncMock()),
                patch("schedule._process_background_reply_commands", new=passthrough),
            ):
                await chat_followup_checks.perform_activity_check("conv-1", "model-x", 3)

            prompt = captured[0][-1]["content"]
            self.assertIn("使用了微信；刷了视频", prompt)
            self.assertIn("在楼下散步", prompt)
            self.assertIn("心率 72", prompt)
            self.assertIn("过去30分钟", prompt)
            notice = await _fetch_one(
                path, "SELECT content FROM messages WHERE id LIKE '%_ac_sys'"
            )
            self.assertEqual("AI查看了用户过去30分钟的动态", notice[0])
            row = await _fetch_one(
                path,
                "SELECT content FROM messages WHERE id LIKE '%_ac' AND role='assistant'",
            )
            self.assertEqual("散步回来啦。", row[0])


class CamCheckServiceTest(unittest.IsolatedAsyncioTestCase):
    async def test_delayed_cam_check_skips_when_already_active(self):
        chat_context._cam_check_active.clear()
        chat_context._cam_check_active.add("conv-1")
        try:
            with (
                patch.object(chat_context.asyncio, "sleep", AsyncMock()),
                patch.object(chat_context, "perform_cam_check", AsyncMock()) as perform,
            ):
                await chat_context._delayed_cam_check("conv-1", "model-x", delay=0)
            perform.assert_not_awaited()
        finally:
            chat_context._cam_check_active.discard("conv-1")

    async def test_start_cam_check_deduplicates_and_schedules(self):
        chat_context._cam_check_active.clear()
        guarded = object()
        try:
            with (
                patch.object(
                    chat_context, "_guarded_cam_check", new=Mock(return_value=guarded)
                ) as guard,
                patch.object(chat_context, "spawn_generation_task") as spawn,
            ):
                self.assertTrue(chat_context.start_cam_check("conv-1", "model-x"))
                guard.assert_called_once_with("conv-1", "model-x")
                spawn.assert_called_once_with(guarded)
                self.assertFalse(chat_context.start_cam_check("conv-1", "model-x"))
                guard.assert_called_once()
        finally:
            chat_context._cam_check_active.discard("conv-1")


def test_cam_check_trigger_route_reports_in_progress_and_starts(app_client):
    chat_context._cam_check_active.clear()
    chat_context._cam_check_active.add("conv-busy")
    try:
        busy = app_client.post(
            "/api/cam-check-trigger",
            json={"conv_id": "conv-busy", "model_key": "m"},
        )
    finally:
        chat_context._cam_check_active.discard("conv-busy")
    assert busy.status_code == 200
    assert busy.json() == {"ok": False, "error": "cam check already in progress"}

    guarded = object()
    with (
        patch.object(
            chat_context, "_guarded_cam_check", new=Mock(return_value=guarded)
        ) as guard,
        patch.object(chat_context, "spawn_generation_task") as spawn,
    ):
        accepted = app_client.post(
            "/api/cam-check-trigger",
            json={"conv_id": "conv-free", "model_key": "m"},
        )
    chat_context._cam_check_active.discard("conv-free")
    assert accepted.status_code == 200
    assert accepted.json() == {"ok": True}
    guard.assert_called_once_with("conv-free", "m")
    spawn.assert_called_once_with(guarded)


class TestFollowupTriggerHttpSeam:
    """The reply-driven follow-up triggers at the real HTTP/SSE boundary."""

    def test_reply_commands_emit_followup_events_in_order(
        self, smoke_app, smoke_fake_providers
    ):
        fakes = smoke_fake_providers
        fakes.reply_chunks = (
            "稍等。",
            "[CAM_CHECK]",
            "[POI_SEARCH:美食][POI_SEARCH:咖啡]",
            "[WEB_SEARCH:天气]",
            "[WEB_EXTRACT:https://example.com/x]",
            "[查看动态:99]",
            "好了。",
        )
        conv = smoke_app.post("/api/conversations", json={"title": "followup"})
        conv_id = conv.json()["id"]
        with (
            patch.object(chat_context, "_delayed_cam_check", new=_noop),
            patch.object(chat_context, "perform_poi_check", new=_noop),
            patch.object(chat_context, "perform_web_search_check", new=_noop),
            patch.object(chat_context, "_web_search_sys_msg", AsyncMock()),
            patch.object(chat_context, "perform_activity_check", new=_noop),
        ):
            response = smoke_app.post(
                f"/api/conversations/{conv_id}/send",
                json={"content": "在吗", "fast_mode": True},
            )
        assert response.status_code == 200

        events = _sse_events(response.text)
        followups = [
            event
            for event in events
            if event.get("type")
            in {"cam_check", "poi_search", "web_search", "activity_check"}
        ]
        assert [event["type"] for event in followups] == [
            "cam_check",
            "poi_search",
            "web_search",
            "activity_check",
        ]
        cam, poi, web, activity = followups
        assert cam["content"] == "监控查看"
        assert cam["conv_id"] == conv_id
        assert cam["model_key"]
        assert poi["categories"] == ["美食", "咖啡"]
        assert poi["conv_id"] == conv_id
        assert web["searches"] == ["天气"]
        assert web["extracts"] == ["https://example.com/x"]
        assert web["conv_id"] == conv_id
        # 99 is clamped to the existing 12-window ceiling.
        assert activity["n"] == 12
        assert activity["conv_id"] == conv_id

        contents = _assistant_contents(conv_id)
        assert len(contents) == 1
        for command in (
            "[CAM_CHECK]",
            "[POI_SEARCH:",
            "[WEB_SEARCH:",
            "[WEB_EXTRACT:",
            "[查看动态:",
        ):
            assert command not in contents[0]
        assert "稍等。" in contents[0]
        assert "好了。" in contents[0]

    def test_memory_search_reply_emits_event_and_saves_preface(
        self, smoke_app, smoke_fake_providers
    ):
        fakes = smoke_fake_providers
        fakes.reply_chunks = ("我去翻翻。", "[MEMORY_SEARCH:过敏药|latest]")
        conv = smoke_app.post("/api/conversations", json={"title": "memory"})
        conv_id = conv.json()["id"]
        with (
            patch.object(chat_context, "is_capability_enabled", return_value=True),
            patch.object(
                chat_context,
                "_private_memory_search_sys_msg",
                AsyncMock(return_value="status-1"),
            ) as status_msg,
            patch.object(
                chat_context, "_save_private_memory_preface", new=AsyncMock()
            ) as preface,
            patch.object(chat_context, "perform_private_memory_search", new=_noop),
        ):
            response = smoke_app.post(
                f"/api/conversations/{conv_id}/send",
                json={"content": "还记得吗", "fast_mode": True},
            )
        assert response.status_code == 200
        events = _sse_events(response.text)
        memory_events = [
            event for event in events if event.get("type") == "memory_search"
        ]
        assert len(memory_events) == 1
        assert memory_events[0]["queries"] == ["过敏药"]
        assert memory_events[0]["msg_id"] == "status-1"
        assert memory_events[0]["conv_id"] == conv_id
        preface.assert_awaited_once()
        assert preface.await_args.args[2] == "我去翻翻。"
        status_msg.assert_awaited_once_with(conv_id, after_msg_id=preface.await_args.args[1])

    def test_plain_reply_does_not_emit_followup_events(
        self, smoke_app, smoke_fake_providers
    ):
        fakes = smoke_fake_providers
        fakes.reply_chunks = ("普通", "回复。")
        conv = smoke_app.post("/api/conversations", json={"title": "plain"})
        conv_id = conv.json()["id"]
        response = smoke_app.post(
            f"/api/conversations/{conv_id}/send",
            json={"content": "在吗", "fast_mode": True},
        )
        assert response.status_code == 200
        events = _sse_events(response.text)
        followups = [
            event
            for event in events
            if event.get("type")
            in {"cam_check", "poi_search", "web_search", "activity_check"}
        ]
        assert followups == []
        assert _assistant_contents(conv_id) == ["普通回复。"]


if __name__ == "__main__":
    unittest.main()
