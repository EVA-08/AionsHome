"""Characterization for the private-chat send path and its SSE stream (#80).

These tests pin the externally observable contract before send orchestration
moves out of ``routes.chat.legacy``: event names, their order, payload shapes,
the ``done`` end frame (consumed, never serialized), persistence, duplicate
handling and response headers.  They run at the real HTTP/SSE boundary through
``smoke_app`` so the assertions stay valid when the implementation moves.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

from ws import manager


def _sse_events(raw: str) -> list[dict]:
    """Parse data frames out of a fully buffered stream body."""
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


async def _fetchall(query: str, params: tuple = ()):
    import database

    async with database.get_db() as db:
        cursor = await db.execute(query, params)
        return await cursor.fetchall()


def _open_conversation(client) -> str:
    response = client.post("/api/conversations", json={"title": "send-sse"})
    assert response.status_code == 200
    return response.json()["id"]


def test_send_stream_frames_and_payload_shapes(smoke_app, smoke_fake_providers):
    fakes = smoke_fake_providers
    fakes.reply_chunks = ("第一段", "第二段。")
    conv_id = _open_conversation(smoke_app)

    response = smoke_app.post(
        f"/api/conversations/{conv_id}/send",
        json={"content": "在吗", "fast_mode": True},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"

    events = _sse_events(response.text)
    kinds = [event.get("type") for event in events]

    # The end frame is a sentinel consumed by the serializer, never emitted.
    assert "done" not in kinds
    # Timing reports bracket the provider call: context ready, then first text.
    assert kinds[0] == "reply_timing"
    assert events[0]["phase"] == "context_ready"
    assert kinds[1] == "start"
    assert kinds[2] == "reply_timing"
    assert events[2]["phase"] == "first_visible_text"

    chunks = [event for event in events if event.get("type") == "chunk"]
    assert chunks
    assert "".join(event["content"] for event in chunks) == fakes.reply_text

    assert set(events[1]) == {"id", "type", "generation_id"}
    assert events[1]["id"]
    assert len(events[1]["generation_id"]) > 0
    for chunk in chunks:
        assert set(chunk) == {"type", "content", "generation_id"}

    debug = next(event for event in events if event.get("type") == "debug")
    assert debug["model_key"] == debug["model"]
    assert debug["msg_id"] == events[1]["id"]
    assert debug["has_error"] is False
    assert debug["error_text"] is None
    assert debug["usage"] is None
    assert debug["generation_id"] == events[1]["generation_id"]
    assert kinds[-1] == "debug"

    rows = asyncio.run(
        _fetchall(
            "SELECT id, role, content, reasoning_content, model_key FROM messages "
            "WHERE conv_id=? ORDER BY created_at, rowid",
            (conv_id,),
        )
    )
    assert [row[1] for row in rows] == ["user", "assistant"]
    assert rows[0][2] == "在吗"
    assert rows[1][0] == events[1]["id"]
    assert rows[1][2] == fakes.reply_text
    assert rows[1][3] == ""
    assert rows[1][4] == debug["model_key"]


def test_send_command_side_effects_persist_through_repository(
    smoke_app, smoke_fake_providers
):
    """``[转账]``/``[MOMENT]``/``[MEMORY]`` writes keep their original order."""
    fakes = smoke_fake_providers
    fakes.reply_chunks = (
        "好。",
        "[转账：5元][MOMENT:今天好|false]",
        "[MEMORY:喜欢猫]",
    )
    conv_id = _open_conversation(smoke_app)

    with patch("services.chat_send.get_embedding", AsyncMock(return_value=[1.0, 0.0])):
        response = smoke_app.post(
            f"/api/conversations/{conv_id}/send",
            json={"content": "在吗", "fast_mode": True},
        )

    assert response.status_code == 200
    events = _sse_events(response.text)
    assistant = next(
        event for event in events if event.get("type") == "debug"
    )
    assert assistant["has_error"] is False

    wallet = asyncio.run(
        _fetchall(
            "SELECT record_type, amount, description FROM bookkeeping ORDER BY rowid"
        )
    )
    assert len(wallet) == 1
    assert wallet[0][0] == "wallet_ai"
    assert wallet[0][1] == -5.0

    moments = asyncio.run(_fetchall("SELECT author, content FROM moments ORDER BY rowid"))
    assert moments == [("aion", "今天好")]

    memories = asyncio.run(
        _fetchall("SELECT content, type FROM memories ORDER BY rowid")
    )
    assert memories == [("喜欢猫", "重要事件")]

    rows = asyncio.run(
        _fetchall(
            "SELECT content FROM messages WHERE conv_id=? AND role='assistant'",
            (conv_id,),
        )
    )
    assert rows
    saved = rows[0][0]
    assert "[MOMENT:" not in saved
    assert "[MEMORY:" not in saved
    assert "[转账：5元]" in saved


def test_send_duplicate_returns_empty_stream_and_keeps_one_turn(
    smoke_app, smoke_fake_providers
):
    fakes = smoke_fake_providers
    fakes.reply_chunks = ("收到。",)
    conv_id = _open_conversation(smoke_app)
    body = {"content": "重复消息", "fast_mode": True}

    first = smoke_app.post(f"/api/conversations/{conv_id}/send", json=body)
    assert first.status_code == 200
    assert _sse_events(first.text)

    broadcast = AsyncMock()
    with patch.object(manager, "broadcast", broadcast):
        second = smoke_app.post(f"/api/conversations/{conv_id}/send", json=body)

    assert second.status_code == 200
    assert second.headers["content-type"].startswith("text/event-stream")
    assert second.text == ""
    assert fakes.chat_calls == 1

    duplicate = next(
        call.args[0]
        for call in broadcast.await_args_list
        if call.args[0].get("type") == "msg_created"
        and call.args[0].get("data", {}).get("duplicate") is True
    )
    assert duplicate["data"]["role"] == "user"
    assert duplicate["data"]["content"] == "重复消息"

    rows = asyncio.run(
        _fetchall(
            "SELECT role FROM messages WHERE conv_id=? ORDER BY created_at, rowid",
            (conv_id,),
        )
    )
    assert [row[0] for row in rows] == ["user", "assistant"]
