"""Characterization for private-chat regenerate, edit-resend and abort (#81).

These tests pin the externally observable contract before the orchestration
moves out of ``routes.chat.legacy``: SSE event names that the client consumes,
response headers, persistence read back through the API/database, cancellation
and request validation.  They run at the HTTP/SSE boundary so the assertions
stay valid when the implementation moves to the ``send`` submodule and its
service.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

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


def _open_conversation(client) -> str:
    response = client.post("/api/conversations", json={"title": "regen-edit-abort"})
    assert response.status_code == 200
    return response.json()["id"]


def _post_send(client, conv_id: str, content: str) -> dict:
    response = client.post(
        f"/api/conversations/{conv_id}/send",
        json={"content": content, "fast_mode": True},
    )
    assert response.status_code == 200
    return response


def _message_rows(conv_id: str):
    return asyncio.run(
        _fetchall(
            "SELECT id, role, content FROM messages WHERE conv_id=? "
            "ORDER BY created_at, rowid",
            (conv_id,),
        )
    )


def test_regenerate_streams_a_new_reply_and_persists_it(
    smoke_app, smoke_fake_providers
):
    fakes = smoke_fake_providers
    fakes.reply_chunks = ("第一次回复",)
    conv_id = _open_conversation(smoke_app)
    _post_send(smoke_app, conv_id, "在吗")

    fakes.reply_chunks = ("重新", "生成")
    response = smoke_app.post(
        f"/api/conversations/{conv_id}/regenerate",
        params={"context_limit": 10, "fast_mode": True},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"

    events = _sse_events(response.text)
    kinds = [event.get("type") for event in events]
    assert "done" not in kinds
    assert kinds[0] == "reply_timing"
    assert events[0]["phase"] == "context_ready"
    assert kinds[1] == "start"
    assert kinds[2] == "reply_timing"
    assert events[2]["phase"] == "first_visible_text"
    assert kinds[-1] == "debug"

    chunks = [event for event in events if event.get("type") == "chunk"]
    assert "".join(event["content"] for event in chunks) == fakes.reply_text
    for chunk in chunks:
        assert set(chunk) == {"type", "content", "generation_id"}
    debug = events[-1]
    assert debug["msg_id"] == events[1]["id"]
    assert debug["has_error"] is False
    assert debug["generation_id"] == events[1]["generation_id"]

    rows = _message_rows(conv_id)
    assert [row[1] for row in rows] == ["user", "assistant", "assistant"]
    assert rows[-1][0] == events[1]["id"]
    assert rows[-1][2] == fakes.reply_text


def test_regenerate_rejects_an_invalid_context_limit(smoke_app, smoke_fake_providers):
    conv_id = _open_conversation(smoke_app)

    response = smoke_app.post(
        f"/api/conversations/{conv_id}/regenerate",
        params={"context_limit": "not-a-number"},
    )

    assert response.status_code == 422


def test_edit_resend_replaces_followups_and_streams_a_new_reply(
    smoke_app, smoke_fake_providers
):
    fakes = smoke_fake_providers
    fakes.reply_chunks = ("旧回复。",)
    conv_id = _open_conversation(smoke_app)
    _post_send(smoke_app, conv_id, "第一句")
    _post_send(smoke_app, conv_id, "第二句")

    rows = _message_rows(conv_id)
    assert [row[1] for row in rows] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    target_id = rows[0][0]

    fakes.reply_chunks = ("编辑", "后的回复")
    # The edit-resend path has no fast flag; keep the local memory helpers from
    # reaching a provider while still exercising the real orchestration.
    with patch("memory.get_embedding", AsyncMock(return_value=None)):
        response = smoke_app.post(
            f"/api/messages/{target_id}/edit-resend",
            json={"content": "编辑后的第一句"},
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _sse_events(response.text)
    kinds = [event.get("type") for event in events]
    assert "done" not in kinds
    assert kinds[0] == "reply_timing"
    assert kinds[1] == "start"
    assert kinds[-1] == "debug"
    chunks = [event for event in events if event.get("type") == "chunk"]
    assert "".join(event["content"] for event in chunks) == fakes.reply_text

    rows = _message_rows(conv_id)
    assert [row[1] for row in rows] == ["user", "assistant"]
    assert rows[0][0] == target_id
    assert rows[0][2] == "编辑后的第一句"
    assert rows[1][0] == events[1]["id"]
    assert rows[1][2] == fakes.reply_text


def test_edit_resend_reports_a_missing_message(smoke_app, smoke_fake_providers):
    # ``cancellable`` resolves the message target before the handler runs.
    response = smoke_app.post(
        "/api/messages/msg_missing/edit-resend",
        json={"content": "不会再发送"},
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Message not found"


def test_abort_stops_the_active_generation_and_releases_the_task(isolated_data_dir):
    async def run():
        import database
        from routes import chat

        await database.init_db()
        app = FastAPI()
        app.include_router(chat.router)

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
                "/api/conversations", json={"title": "abort"}
            )
            conv_id = created.json()["id"]
            with patch("services.chat_send.stream_ai", blocking_stream), patch.object(
                manager, "broadcast", AsyncMock()
            ):
                pending = asyncio.create_task(
                    client.post(
                        f"/api/conversations/{conv_id}/send",
                        json={"content": "开始吧", "fast_mode": True},
                        headers={"X-Generation-Id": "http-stop"},
                    )
                )
                await asyncio.wait_for(ready.wait(), 3)
                abort = await client.post(
                    f"/api/conversations/{conv_id}/abort"
                    "?generation_id=http-stop"
                )
                assert abort.status_code == 200
                body = abort.json()
                assert body["ok"] is True
                assert body["stopped"] is True
                assert body["generation_id"] == "http-stop"
                assert closed.is_set()

                original = await asyncio.wait_for(pending, 3)
                assert original.status_code == 200
                assert "stopped" in original.text

        from generation_control import generation_status

        assert generation_status("private", conv_id, "http-stop")["active"] is False

    asyncio.run(run())
