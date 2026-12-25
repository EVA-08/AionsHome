"""Characterization for chatroom regenerate, edit-resend and abort (#88).

These tests pin the externally observable contract before the orchestration
moves out of ``routes.chatroom.legacy``: status codes, SSE event names, response
headers, persistence read back through the API/database, and cancellation.
They run at the HTTP boundary so the assertions stay valid when the
implementation moves to ``routes.chatroom.ai_turns`` and
``services.chatroom_regeneration``.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from ws import manager


def _sse_events(raw: str) -> list[dict]:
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


async def _insert_message(
    msg_id: str,
    room_id: str,
    sender: str,
    content: str,
    created_at: float,
) -> None:
    import database

    async with database.get_db() as db:
        await db.execute(
            "INSERT INTO chatroom_messages (id, room_id, sender, content, created_at, attachments) "
            "VALUES (?,?,?,?,?,?)",
            (msg_id, room_id, sender, content, created_at, "[]"),
        )
        await db.commit()


def _message_rows(room_id: str):
    return asyncio.run(
        _fetchall(
            "SELECT id, sender, content, created_at FROM chatroom_messages "
            "WHERE room_id=? ORDER BY created_at, rowid",
            (room_id,),
        )
    )


def _open_room(client, room_type: str = "group") -> str:
    response = client.post(
        "/api/chatroom/rooms", json={"title": "regen-edit-abort", "type": room_type}
    )
    assert response.status_code == 200
    return response.json()["id"]


def _fake_stream(text: str):
    async def stream(*args, **kwargs):
        for char in text:
            yield char

    return stream


def test_regenerate_deletes_only_target_and_preserves_later_messages(app_client):
    room_id = _open_room(app_client, "group")
    asyncio.run(_insert_message("u1", room_id, "user", "第一句", 1.0))
    asyncio.run(_insert_message("a1", room_id, "aion", "旧回复", 2.0))
    asyncio.run(_insert_message("u2", room_id, "user", "后续一句", 3.0))

    with patch(
        "services.chatroom_replies.stream_ai",
        _fake_stream("重新生成"),
    ):
        response = app_client.post("/api/chatroom/messages/a1/regenerate", json={})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"

    events = _sse_events(response.text)
    kinds = [event.get("type") for event in events]
    assert "done" not in kinds
    assert kinds[0] == "preparing"
    start = next(event for event in events if event.get("type") == "aion_start")
    chunks = [event for event in events if event.get("type") == "aion_chunk"]
    assert "".join(event["content"] for event in chunks) == "重新生成"
    assert "aion_done" in kinds
    assert kinds[-1] == "debug"

    rows = _message_rows(room_id)
    assert [row[1] for row in rows] == ["user", "user", "aion"]
    assert [row[0] for row in rows[:2]] == ["u1", "u2"]
    assert rows[2][0] == start["id"]
    assert rows[2][2] == "重新生成"


def test_edit_resend_replaces_followups_and_streams_new_reply(app_client):
    room_id = _open_room(app_client, "connor_1v1")
    asyncio.run(_insert_message("u1", room_id, "user", "原来那句", 1.0))
    asyncio.run(_insert_message("c1", room_id, "connor", "旧回复", 2.0))
    asyncio.run(_insert_message("u2", room_id, "user", "后续一句", 3.0))

    with patch(
        "services.chatroom_replies._stream_connor_model",
        _fake_stream("编辑后的回复"),
    ):
        response = app_client.post(
            "/api/chatroom/messages/u1/edit-resend",
            json={"content": "改过的第一句"},
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"

    events = _sse_events(response.text)
    kinds = [event.get("type") for event in events]
    assert "done" not in kinds
    assert kinds[0] == "preparing"
    start = next(event for event in events if event.get("type") == "connor_start")
    chunks = [event for event in events if event.get("type") == "connor_chunk"]
    assert "".join(event["content"] for event in chunks) == "编辑后的回复"
    assert "connor_done" in kinds
    assert kinds[-1] == "debug"

    rows = _message_rows(room_id)
    assert [row[1] for row in rows] == ["user", "connor"]
    assert rows[0][0] == "u1"
    assert rows[0][2] == "改过的第一句"
    assert rows[1][0] == start["id"]
    assert rows[1][2] == "编辑后的回复"


def test_edit_resend_reports_missing_and_non_user_messages(app_client):
    room_id = _open_room(app_client, "group")
    asyncio.run(_insert_message("a1", room_id, "aion", "AI 消息", 1.0))

    # ``cancellable`` resolves the generation target before the handler runs.
    missing = app_client.post(
        "/api/chatroom/messages/missing/edit-resend", json={"content": "不会再发送"}
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Message not found"

    not_user = app_client.post(
        "/api/chatroom/messages/a1/edit-resend", json={"content": "不能改"}
    )
    assert not_user.status_code == 200
    assert not_user.json() == {"error": "only user messages can be edited"}


def test_regenerate_reports_missing_and_non_ai_messages(app_client):
    room_id = _open_room(app_client, "group")
    asyncio.run(_insert_message("u1", room_id, "user", "用户消息", 1.0))

    missing = app_client.post("/api/chatroom/messages/missing/regenerate", json={})
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Message not found"

    not_ai = app_client.post("/api/chatroom/messages/u1/regenerate", json={})
    assert not_ai.status_code == 200
    assert not_ai.json() == {"error": "only AI messages can be regenerated"}
    assert [row[0] for row in _message_rows(room_id)] == ["u1"]


def test_abort_stops_the_active_generation_and_releases_the_task(isolated_data_dir):
    async def noop(*args, **kwargs):
        return None

    async def run():
        import database
        from routes import chatroom

        await database.init_db()
        app = FastAPI()
        app.include_router(chatroom.router)

        ready = asyncio.Event()
        closed = asyncio.Event()

        async def blocking_stream(*args, **kwargs):
            try:
                yield "开始"
                ready.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            created = await client.post(
                "/api/chatroom/rooms", json={"title": "abort", "type": "group"}
            )
            room_id = created.json()["id"]
            async with database.get_db() as db:
                await db.execute(
                    "INSERT INTO chatroom_messages "
                    "(id, room_id, sender, content, created_at, attachments) "
                    "VALUES (?,?,?,?,?,?)",
                    ("a1", room_id, "aion", "旧回复", 1.0, "[]"),
                )
                await db.commit()

            with patch(
                "services.chatroom_replies.stream_ai", blocking_stream
            ), patch.object(manager, "broadcast", noop):
                pending = asyncio.create_task(
                    client.post(
                        "/api/chatroom/messages/a1/regenerate",
                        json={},
                        headers={"X-Generation-Id": "chatroom-stop"},
                    )
                )
                await asyncio.wait_for(ready.wait(), 3)
                abort = await client.post(
                    f"/api/chatroom/rooms/{room_id}/abort"
                    "?generation_id=chatroom-stop"
                )
                assert abort.status_code == 200
                body = abort.json()
                assert body["ok"] is True
                assert body["stopped"] is True
                assert body["generation_id"] == "chatroom-stop"
                assert closed.is_set()

                original = await asyncio.wait_for(pending, 3)
                assert original.status_code == 200

        from generation_control import generation_status

        assert generation_status("chatroom", room_id, "chatroom-stop")["active"] is False

    asyncio.run(run())
