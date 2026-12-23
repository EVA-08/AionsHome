"""HTTP/SSE characterization for chatroom AI turns (ticket #87).

These tests pin the externally visible behaviour of ``/send``, ``/reply-once``,
``/ai-chat`` and ``/generation-status`` before the turn code moves out of
``routes.chatroom.legacy`` into ``services.chatroom_ai_turns``: SSE event names
and order, persisted message order, dedupe and the generation-id plumbing.
They run against the real application through ``app_client`` on an isolated
database, so the layout of the implementation is not part of the contract.
"""

from __future__ import annotations

import asyncio
import json

from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import aiosqlite

import database


def _run(coro):
    return asyncio.run(coro)


def _seed_message(msg_id: str, room_id: str, *, sender: str = "user", content: str = "你好") -> None:
    async def run():
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_messages "
                "(id, room_id, sender, content, attachments, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (msg_id, room_id, sender, content, "[]", 1.0),
            )
            await db.commit()

    _run(run())


def _messages(app_client, room_id: str) -> list[dict]:
    response = app_client.get(f"/api/chatroom/rooms/{room_id}/messages?limit=50")
    assert response.status_code == 200, response.text
    return response.json()


def _sse_events(text: str) -> list[dict]:
    events = []
    for frame in text.split("\n\n"):
        frame = frame.strip()
        if not frame or frame.startswith(":"):
            continue
        assert frame.startswith("data: "), frame
        events.append(json.loads(frame[len("data: "):]))
    return events


def _post_send(app_client, room_id: str, body: dict, headers: dict | None = None) -> str:
    with app_client.stream(
        "POST", f"/api/chatroom/rooms/{room_id}/send", json=body, headers=headers or {}
    ) as response:
        assert response.status_code == 200, response.text
        return "".join(response.iter_text())


def _turn_patches(*, aion_text: str = "Aion 回复", connor_text: str = "Connor 回复", reply_order: str = "aion"):
    """Patch the turn's context, model and command seams only."""
    import kitchen
    from services import chatroom_ai_turns, chatroom_replies

    async def fake_stream_ai(*args, **kwargs):
        yield aion_text

    async def fake_connor_stream(*args, **kwargs):
        yield connor_text

    async def fake_kitchen_stream(prompts, stream_factory, **kwargs):
        async for chunk in stream_factory(prompts):
            yield chunk

    async def passthrough_commands(text, *args, **kwargs):
        return text, {}

    async def passthrough_kitchen(text, **kwargs):
        return text, []

    return [
        patch("kitchen.enabled", return_value=False),
        patch.object(chatroom_ai_turns, "load_chatroom_config", return_value={"reply_order": reply_order}),
        patch.object(chatroom_replies, "load_chatroom_config", return_value={"reply_order": reply_order}),
        patch("services.connor.load_chatroom_config", return_value={"reply_order": reply_order}),
        patch.object(chatroom_replies, "instant_digest", new=AsyncMock(return_value={
            "first_responder": reply_order,
            "keywords": [],
            "topic": "",
            "is_search_needed": False,
            "require_detail": False,
            "status": "",
        })),
        patch.object(chatroom_replies, "resolve_model_transport_mode", return_value="legacy"),
        patch.object(chatroom_replies, "build_aion_group_context", new=AsyncMock(return_value=(
            [{"role": "user", "content": "你好"}], {},
        ))),
        patch.object(chatroom_replies, "build_connor_group_context", new=AsyncMock(return_value=(
            [{"role": "user", "content": "你好"}], {},
        ))),
        patch.object(chatroom_replies, "build_connor_1v1_context", new=AsyncMock(return_value=(
            [{"role": "user", "content": "你好"}], {},
        ))),
        patch.object(chatroom_replies, "stream_ai", fake_stream_ai),
        patch.object(chatroom_replies, "_stream_connor_model", fake_connor_stream),
        patch.object(chatroom_replies, "kitchen_stream", fake_kitchen_stream),
        patch.object(chatroom_replies, "finish_kitchen_reply", new=AsyncMock(side_effect=passthrough_kitchen)),
        patch.object(chatroom_replies, "_process_chatroom_commands", new=passthrough_commands),
        patch.object(chatroom_replies, "_extract_and_save_images", new=AsyncMock(return_value=[])),
        patch.object(chatroom_replies, "_emit_chatroom_debug", new=AsyncMock()),
        patch.object(chatroom_replies, "_fire_chatroom_followups"),
        patch.object(chatroom_ai_turns.cam, "reset_patrol_timer"),
    ]


def _room(app_client, *, room_type: str = "group") -> str:
    response = app_client.post(
        "/api/chatroom/rooms", json={"title": "AI turn room", "type": room_type}
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def test_group_send_streams_actors_in_order_and_persists_both_replies(app_client):
    room_id = _room(app_client)
    with ExitStack() as stack:
        for item in _turn_patches():
            stack.enter_context(item)
        body = _post_send(app_client, room_id, {"content": "在吗"})

    events = _sse_events(body)
    kinds = [event["type"] for event in events]
    critical = [kind for kind in kinds if kind in {
        "preparing", "aion_start", "aion_chunk", "aion_done",
        "connor_start", "connor_chunk", "connor_done",
    }]
    assert critical == [
        "preparing", "aion_start", "aion_chunk", "aion_done",
        "preparing", "connor_start", "connor_chunk", "connor_done",
    ]
    assert "done" not in kinds
    # Every event carries the generation cursor used by status/stop.
    assert all(event.get("generation_id") for event in events)

    persisted = _messages(app_client, room_id)
    assert [message["sender"] for message in persisted] == ["user", "aion", "connor"]
    assert [message["content"] for message in persisted] == ["在吗", "Aion 回复", "Connor 回复"]


def test_group_send_in_single_ai_mode_only_aion_replies(app_client):
    from services import chatroom_replies

    room_id = _room(app_client)
    with ExitStack() as stack:
        for item in _turn_patches():
            stack.enter_context(item)
        stack.enter_context(patch.object(
            chatroom_replies, "load_chatroom_config",
            return_value={"reply_order": "random", "connor_enabled": False},
        ))
        body = _post_send(app_client, room_id, {"content": "在吗"})

    kinds = [event["type"] for event in _sse_events(body)]
    assert "aion_start" in kinds and "aion_done" in kinds, kinds
    assert "connor_start" not in kinds and "connor_done" not in kinds
    persisted = _messages(app_client, room_id)
    assert [message["sender"] for message in persisted] == ["user", "aion"]


def test_duplicate_send_does_not_create_or_answer_a_second_message(app_client):
    room_id = _room(app_client)
    body = {"content": "重复的话"}
    with ExitStack() as stack:
        for item in _turn_patches():
            stack.enter_context(item)
        first = _post_send(app_client, room_id, body)
        second = _post_send(app_client, room_id, body)

    assert _sse_events(first)
    assert _sse_events(second) == []
    persisted = _messages(app_client, room_id)
    assert [message["sender"] for message in persisted] == ["user", "aion", "connor"]
    assert [message["content"] for message in persisted].count("重复的话") == 1


def test_reply_once_streams_only_the_requested_actor(app_client):
    room_id = _room(app_client)
    _seed_message("user-1", room_id)
    with ExitStack() as stack:
        for item in _turn_patches():
            stack.enter_context(item)
        with app_client.stream(
            "POST",
            f"/api/chatroom/rooms/{room_id}/reply-once",
            json={"speaker": "aion"},
        ) as response:
            assert response.status_code == 200, response.text
            body = "".join(response.iter_text())

    kinds = [event["type"] for event in _sse_events(body)]
    assert "aion_start" in kinds and "aion_done" in kinds, _sse_events(body)
    assert "connor_start" not in kinds and "connor_done" not in kinds
    persisted = _messages(app_client, room_id)
    assert [message["sender"] for message in persisted] == ["user", "aion"]


def test_ai_chat_emits_round_boundary_then_both_actors(app_client):
    room_id = _room(app_client)
    _seed_message("user-1", room_id)
    with ExitStack() as stack:
        for item in _turn_patches():
            stack.enter_context(item)
        with app_client.stream(
            "POST",
            f"/api/chatroom/rooms/{room_id}/ai-chat",
            json={"rounds": 1},
        ) as response:
            assert response.status_code == 200, response.text
            body = "".join(response.iter_text())

    events = _sse_events(body)
    kinds = [event["type"] for event in events]
    critical = [kind for kind in kinds if kind in {
        "round_start", "preparing", "aion_start", "aion_done",
        "connor_start", "connor_done",
    }]
    assert critical == [
        "round_start", "preparing", "aion_start", "aion_done",
        "preparing", "connor_start", "connor_done",
    ]
    round_event = events[kinds.index("round_start")]
    assert round_event["round"] == 1 and round_event["total"] == 1
    persisted = _messages(app_client, room_id)
    assert [message["sender"] for message in persisted] == ["user", "aion", "connor"]


def test_group_send_forwards_cli_status_chunks_without_saving_them(app_client):
    from chat_runtime import CLI_STATUS_PREFIX
    from services import chatroom_replies

    room_id = _room(app_client)

    async def stream_with_status(*args, **kwargs):
        yield CLI_STATUS_PREFIX + "正在思考..."
        yield "Aion 回复"

    with ExitStack() as stack:
        for item in _turn_patches():
            stack.enter_context(item)
        stack.enter_context(patch.object(chatroom_replies, "stream_ai", stream_with_status))
        body = _post_send(app_client, room_id, {"content": "在吗"})

    events = _sse_events(body)
    status_events = [
        event for event in events
        if event["type"] == "aion_status" and event.get("text") == "正在思考..."
    ]
    assert len(status_events) == 1, events
    persisted = _messages(app_client, room_id)
    assert [message["sender"] for message in persisted] == ["user", "aion", "connor"]
    assert [message["content"] for message in persisted] == ["在吗", "Aion 回复", "Connor 回复"]


def test_generation_status_reports_known_and_unknown_ids(app_client):
    room_id = _room(app_client)
    unknown = app_client.get(
        f"/api/chatroom/rooms/{room_id}/generation-status?generation_id=missing"
    )
    assert unknown.status_code == 200
    assert unknown.json() == {
        "active": False,
        "stopping": False,
        "background_active": False,
        "message_ids": [],
    }

    with ExitStack() as stack:
        for item in _turn_patches():
            stack.enter_context(item)
        _post_send(
            app_client,
            room_id,
            {"content": "带生成号的"},
            headers={"X-Generation-Id": "gen-http"},
        )
    finished = app_client.get(
        f"/api/chatroom/rooms/{room_id}/generation-status?generation_id=gen-http"
    )
    assert finished.status_code == 200
    assert finished.json()["active"] is False
