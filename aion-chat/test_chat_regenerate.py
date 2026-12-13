import json
import sys
import unittest
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from routes.chat import send as chat_routes
from safe_live_stream import SAFE_LIVE_QUARANTINE_CHARS
from ws import manager


class FakeCursor:
    def __init__(self, row=None):
        self.row = row

    async def fetchone(self):
        return self.row

    async def fetchall(self):
        return []


class FakeDb:
    def __init__(self):
        self.row_factory = None
        self.statements = []

    async def execute(self, sql, params=()):
        self.statements.append((sql, params))
        if "SELECT model FROM conversations" in sql:
            return FakeCursor({"model": "unit-model"})
        return FakeCursor()

    async def commit(self):
        return None


class FakeDbContext:
    async def __aenter__(self):
        return FakeDb()

    async def __aexit__(self, exc_type, exc, tb):
        return False


def fake_get_db():
    return FakeDbContext()


async def fake_stream_ai(*args, **kwargs):
    yield "regenerated"


class ChatRegenerateTests(unittest.IsolatedAsyncioTestCase):
    async def test_regenerate_uses_latest_user_message_as_recall_query(self):
        captured = {}

        def fake_build_recall_query(topic, keywords, *, query_text, recent_messages, status):
            captured["query_text"] = query_text
            captured["recent_messages"] = recent_messages
            return "unit recall query"

        async def fake_instant_digest(actual_recent):
            captured["actual_recent"] = actual_recent
            return {
                "keywords": [],
                "topic": "unit topic",
                "is_search_needed": False,
                "status": "ok",
            }

        rendered_history = [
            {"role": "user", "content": "older user prompt", "attachments": []},
            {"role": "assistant", "content": "older reply", "attachments": []},
            {"role": "user", "content": "latest user prompt", "attachments": []},
        ]

        patches = [
            patch("services.chat_generation.get_db", new=fake_get_db),
            patch("services.chat_context.resolve_model_key", return_value="unit-model"),
            patch("services.chat_generation.fetch_merged_timeline", new=AsyncMock(return_value=[])),
            patch("services.chat_generation.render_merged_timeline", return_value=list(rendered_history)),
            patch("services.chat_generation.load_worldbook", return_value={}),
            patch("services.chat_generation._insert_private_ability_block", new=AsyncMock(return_value=0)),
            patch("services.chat_generation.instant_digest", new=fake_instant_digest),
            patch("services.chat_generation.build_health_summary", new=AsyncMock(return_value="")),
            patch("services.chat_generation.build_surfacing_memories", new=AsyncMock(return_value=([], set()))),
            patch("services.chat_generation._build_recall_query", side_effect=fake_build_recall_query),
            patch("services.chat_generation.recall_memories", new=AsyncMock(return_value=([], []))),
            patch("services.chat_generation.stream_ai", new=fake_stream_ai),
            patch("services.chat_generation.process_schedule_commands", new=AsyncMock(side_effect=lambda text, *a, **k: text)),
            patch("services.chat_generation.process_home_commands", new=AsyncMock(side_effect=lambda text: text)),
            patch("services.chat_generation.handle_luckin_commands", new=AsyncMock(side_effect=lambda text: (text, []))),
            patch("services.chat_generation.process_wish_commands", new=AsyncMock(side_effect=lambda text, **k: text)),
            patch("services.chat_generation._extract_reply_image_attachments", side_effect=lambda text: (text, [])),
            patch("services.chat_generation.luckin_payment_attachments", return_value=[]),
            patch("services.chat_generation.export_conversation", new=AsyncMock()),
            patch.object(manager, "broadcast", new=AsyncMock()),
            patch.object(manager, "set_tts_fallback", new=Mock()),
        ]
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            response = await chat_routes.regenerate_message("conv_test", context_limit=10)
            body = ""
            async for chunk in response.body_iterator:
                body += chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk

        self.assertEqual(captured["query_text"], "latest user prompt")
        self.assertEqual(captured["actual_recent"], rendered_history[-3:])
        self.assertIn('"type": "start"', body)
        self.assertIn("regenerated", body)

    async def test_regenerate_discards_unvalidated_tail_when_stream_breaks(self):
        stream_creations = 0
        persisted_contents = []

        async def interrupted_stream(*args, **kwargs):
            nonlocal stream_creations
            stream_creations += 1
            yield "regenerated partial"
            raise RuntimeError("peer closed connection")

        class RecordingDb(FakeDb):
            async def execute(self, sql, params=()):
                if "INSERT INTO messages" in sql:
                    persisted_contents.append(params[3])
                return await super().execute(sql, params)

        @asynccontextmanager
        async def recording_get_db():
            yield RecordingDb()

        rendered_history = [
            {"role": "user", "content": "latest user prompt", "attachments": []},
        ]

        patches = [
            patch("services.chat_generation.get_db", new=recording_get_db),
            patch("services.chat_stream.get_db", new=recording_get_db),
            patch("services.chat_context.resolve_model_key", return_value="unit-model"),
            patch("services.chat_generation.fetch_merged_timeline", new=AsyncMock(return_value=[])),
            patch("services.chat_generation.render_merged_timeline", return_value=list(rendered_history)),
            patch("services.chat_generation.load_worldbook", return_value={}),
            patch("services.chat_generation._insert_private_ability_block", new=AsyncMock(return_value=0)),
            patch("services.chat_generation.instant_digest", new=AsyncMock(return_value={
                "keywords": [],
                "topic": "unit topic",
                "is_search_needed": False,
                "status": "ok",
            })),
            patch("services.chat_generation.build_health_summary", new=AsyncMock(return_value="")),
            patch("services.chat_generation.build_surfacing_memories", new=AsyncMock(return_value=([], set()))),
            patch("services.chat_generation._build_recall_query", return_value="unit recall query"),
            patch("services.chat_generation.recall_memories", new=AsyncMock(return_value=([], []))),
            patch("services.chat_generation.stream_ai", new=interrupted_stream),
            patch("services.chat_generation.process_schedule_commands", new=AsyncMock(side_effect=lambda text, *a, **k: text)),
            patch("services.chat_generation.process_home_commands", new=AsyncMock(side_effect=lambda text: text)),
            patch("services.chat_generation.handle_luckin_commands", new=AsyncMock(side_effect=lambda text: (text, []))),
            patch("services.chat_generation.process_wish_commands", new=AsyncMock(side_effect=lambda text, **k: text)),
            patch("services.chat_generation._extract_reply_image_attachments", side_effect=lambda text: (text, [])),
            patch("services.chat_generation.luckin_payment_attachments", return_value=[]),
            patch("services.chat_generation.with_band_vibration_attachment", new=AsyncMock(side_effect=lambda _id, attachments: attachments)),
            patch("services.chat_generation.export_conversation", new=AsyncMock()),
            patch.object(manager, "broadcast", new=AsyncMock()),
            patch.object(manager, "set_tts_fallback", new=Mock()),
        ]
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            response = await chat_routes.regenerate_message("conv_test", context_limit=10)
            body = ""
            async for chunk in response.body_iterator:
                body += chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk

        self.assertEqual(stream_creations, 1)
        events = [
            json.loads(block[6:])
            for block in body.split("\n\n")
            if block.startswith("data: ")
        ]
        visible_chunks = [
            event["content"]
            for event in events
            if event.get("type") == "chunk"
        ]
        raw_reply = "regenerated partial"
        visible_text = "".join(visible_chunks)
        # Safe-live deliberately releases the validated prefix but never the
        # quarantined tail: what reaches the client is a strict prefix of the
        # broken reply, at least one quarantine window short of the full text.
        self.assertTrue(visible_text, "validated prefix should be delivered")
        self.assertTrue(raw_reply.startswith(visible_text))
        self.assertNotEqual(visible_text, raw_reply)
        self.assertGreaterEqual(
            len(raw_reply) - len(visible_text),
            SAFE_LIVE_QUARANTINE_CHARS,
        )
        self.assertNotIn(raw_reply, visible_text)
        # The transport notice rides on the persisted reply, not on a chunk.
        self.assertTrue(persisted_contents, "reply should be persisted")
        persisted_text = persisted_contents[-1]
        self.assertIn("回复连接中断，可重试。", persisted_text)
        self.assertNotIn(raw_reply, persisted_text)


if __name__ == "__main__":
    unittest.main()
