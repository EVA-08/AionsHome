"""HTTP characterization for chatroom message CRUD, search, windows and feedback.

These tests pin the externally visible behaviour of the endpoints that move
from ``routes.chatroom.legacy`` into ``routes.chatroom.messages`` (ticket #83)
plus the matching service/repository split.  They run against the real
application through ``app_client`` on an isolated database, so they stay valid
regardless of how the package is laid out internally.
"""

from __future__ import annotations

import asyncio
import json

import aiosqlite

import database


def _run(coro):
    return asyncio.run(coro)


def create_room(app_client, *, title: str = "消息房间", room_type: str = "group") -> str:
    response = app_client.post(
        "/api/chatroom/rooms", json={"title": title, "type": room_type}
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def seed_message(
    msg_id: str,
    room_id: str,
    *,
    sender: str = "user",
    content: str = "正文",
    created_at: float = 100.0,
    attachments: list | None = None,
) -> None:
    async def run():
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_messages "
                "(id, room_id, sender, content, attachments, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (
                    msg_id,
                    room_id,
                    sender,
                    content,
                    json.dumps(attachments or [], ensure_ascii=False),
                    created_at,
                ),
            )
            await db.commit()

    _run(run())


def fetch_row(sql: str, params: tuple = ()):
    async def run():
        async with database.get_db() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(sql, params)
            return await cursor.fetchone()

    return _run(run())


def test_message_listing_pagination_and_window(app_client):
    room_id = create_room(app_client)
    for index in range(1, 26):
        seed_message(
            f"m{index:02d}",
            room_id,
            content=f"c{index}",
            created_at=float(index * 100),
        )

    latest = app_client.get(f"/api/chatroom/rooms/{room_id}/messages?limit=3")
    assert latest.status_code == 200
    assert [row["id"] for row in latest.json()] == ["m23", "m24", "m25"]
    assert latest.json()[0]["attachments"] == []
    assert latest.json()[0]["content"] == "c23"

    earlier = app_client.get(
        f"/api/chatroom/rooms/{room_id}/messages?limit=3&before=2400"
    )
    assert earlier.status_code == 200
    assert [row["id"] for row in earlier.json()] == ["m21", "m22", "m23"]

    window = app_client.get(
        f"/api/chatroom/rooms/{room_id}/messages/around/m20"
        "?before_count=10&after_count=5"
    )
    assert window.status_code == 200
    payload = window.json()
    assert payload["ok"] is True
    assert payload["target_id"] == "m20"
    assert payload["has_more_older"] is True
    assert [row["id"] for row in payload["messages"]] == [
        f"m{index:02d}" for index in range(10, 26)
    ]

    missing = app_client.get(
        f"/api/chatroom/rooms/{room_id}/messages/around/nope"
    )
    assert missing.status_code == 200
    assert missing.json() == {"ok": False, "error": "message not found", "messages": []}


def test_message_search_contract(app_client):
    room_id = create_room(app_client)
    seed_message("a", room_id, content="alpha 计划", created_at=100.0)
    seed_message("b", room_id, content="beta", created_at=200.0)
    seed_message("c", room_id, content="100% 完成", created_at=300.0)
    seed_message("d", room_id, content="100 完成", created_at=400.0)

    found = app_client.get(f"/api/chatroom/rooms/{room_id}/messages/search?q=alpha")
    assert found.status_code == 200
    assert [row["id"] for row in found.json()["items"]] == ["a"]

    escaped = app_client.get(f"/api/chatroom/rooms/{room_id}/messages/search?q=100%25")
    assert escaped.status_code == 200
    assert [row["id"] for row in escaped.json()["items"]] == ["c"]

    whitespace = app_client.get(
        f"/api/chatroom/rooms/{room_id}/messages/search?q=%20"
    )
    assert whitespace.status_code == 200
    assert whitespace.json() == {"items": []}


def test_message_edit_and_delete_contract(app_client):
    room_id = create_room(app_client)
    seed_message("ai", room_id, sender="aion", content="旧错字")
    seed_message("user", room_id, sender="user", content="用户发言")
    seed_message("system", room_id, sender="system", content="系统消息")
    seed_message("delete-me", room_id, sender="user", content="待删除")

    updated = app_client.put(
        "/api/chatroom/messages/ai", json={"content": "修正后的文本"}
    )
    assert updated.status_code == 200
    assert updated.json()["ok"] is True
    assert updated.json()["message"]["content"] == "修正后的文本"
    assert fetch_row("SELECT content FROM chatroom_messages WHERE id='ai'")[
        "content"
    ] == "修正后的文本"

    empty = app_client.put("/api/chatroom/messages/ai", json={"content": "  \n "})
    assert empty.status_code == 400
    assert empty.json()["detail"] == "内容不能为空"

    wrong_actor = app_client.put(
        "/api/chatroom/messages/user", json={"content": "新文本"}
    )
    assert wrong_actor.status_code == 400
    assert wrong_actor.json()["detail"] == "这里只能编辑 AI 回复"

    missing = app_client.put(
        "/api/chatroom/messages/nope", json={"content": "新文本"}
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "消息不存在"

    deleted = app_client.delete("/api/chatroom/messages/delete-me")
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}
    listed = app_client.get(f"/api/chatroom/rooms/{room_id}/messages")
    assert "delete-me" not in {row["id"] for row in listed.json()}
    assert app_client.delete("/api/chatroom/messages/delete-me").json() == {"ok": True}


def test_message_feedback_contract(app_client):
    room_id = create_room(app_client)
    private_id = create_room(app_client, title="Connor", room_type="connor_1v1")
    seed_message("aion-msg", room_id, sender="aion", content="Aion 回复")
    seed_message("connor-msg", room_id, sender="connor", content="Connor 回复")
    seed_message("user-msg", room_id, sender="user", content="用户发言")
    seed_message("private-aion", private_id, sender="aion", content="不应可评价")
    seed_message("private-connor", private_id, sender="connor", content="可以评价")

    rated = app_client.patch(
        "/api/chatroom/messages/aion-msg/feedback",
        json={"rating": "like", "reason": "很有帮助"},
    )
    assert rated.status_code == 200
    assert rated.json()["ok"] is True
    assert rated.json()["message"]["ai_feedback_rating"] == "like"
    row = fetch_row(
        "SELECT ai_feedback_rating, ai_feedback_reason FROM chatroom_messages "
        "WHERE id='aion-msg'"
    )
    assert row["ai_feedback_rating"] == "like"
    assert row["ai_feedback_reason"] == "很有帮助"

    bad_rating = app_client.patch(
        "/api/chatroom/messages/aion-msg/feedback",
        json={"rating": "meh", "reason": "好"},
    )
    assert bad_rating.status_code == 400
    assert bad_rating.json()["detail"] == "rating must be like or dislike"

    no_reason = app_client.patch(
        "/api/chatroom/messages/aion-msg/feedback",
        json={"rating": "like", "reason": "  "},
    )
    assert no_reason.status_code == 400
    assert no_reason.json()["detail"] == "reason is required"

    missing = app_client.patch(
        "/api/chatroom/messages/nope/feedback",
        json={"rating": "like", "reason": "好"},
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "message not found"

    wrong_actor = app_client.patch(
        "/api/chatroom/messages/user-msg/feedback",
        json={"rating": "like", "reason": "好"},
    )
    assert wrong_actor.status_code == 400
    assert wrong_actor.json()["detail"] == "only AI messages can be rated here"

    private_aion = app_client.patch(
        "/api/chatroom/messages/private-aion/feedback",
        json={"rating": "like", "reason": "好"},
    )
    assert private_aion.status_code == 400
    assert private_aion.json()["detail"] == "only AI messages can be rated here"

    private_connor = app_client.patch(
        "/api/chatroom/messages/private-connor/feedback",
        json={"rating": "dislike", "reason": "语气"},
    )
    assert private_connor.status_code == 200
    assert private_connor.json()["message"]["ai_feedback_rating"] == "dislike"


def test_user_reaction_and_read_stamp_contract(app_client):
    room_id = create_room(app_client)
    seed_message("ai-msg", room_id, sender="connor", content="AI 回复")
    seed_message("user-msg", room_id, sender="user", content="用户发言")

    added = app_client.post(
        "/api/chatroom/messages/ai-msg/user-reaction", json={"emoji": "😀"}
    )
    assert added.status_code == 200
    assert added.json()["ok"] is True
    assert added.json()["msg_id"] == "ai-msg"
    added_reactions = added.json()["reactions"]
    assert len(added_reactions) == 1
    assert added_reactions[0]["actor"] == "user"
    assert added_reactions[0]["emoji"] == "😀"
    listed = app_client.get(f"/api/chatroom/rooms/{room_id}/messages").json()
    listed_ai = next(row for row in listed if row["id"] == "ai-msg")
    assert listed_ai["reactions"][0]["emoji"] == "😀"

    removed = app_client.post(
        "/api/chatroom/messages/ai-msg/user-reaction", json={"emoji": ""}
    )
    assert removed.status_code == 200
    assert removed.json()["ok"] is True
    assert removed.json()["reactions"] == []

    invalid = app_client.post(
        "/api/chatroom/messages/ai-msg/user-reaction", json={"emoji": "ab"}
    )
    assert invalid.status_code == 400
    assert invalid.json()["detail"] == "invalid emoji"

    wrong_actor = app_client.post(
        "/api/chatroom/messages/user-msg/user-reaction", json={"emoji": "😀"}
    )
    assert wrong_actor.status_code == 400
    assert wrong_actor.json()["detail"] == (
        "only AI messages can receive user reactions"
    )

    missing = app_client.post(
        "/api/chatroom/messages/nope/user-reaction", json={"emoji": "😀"}
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "message not found"

    stamped = app_client.delete("/api/chatroom/messages/ai-msg/user-read-stamp")
    assert stamped.status_code == 200
    assert stamped.json()["ok"] is True
    assert stamped.json()["stamped"] is False
    assert stamped.json()["msg_id"] == "ai-msg"

    clear_missing = app_client.delete("/api/chatroom/messages/nope/user-read-stamp")
    assert clear_missing.status_code == 404
    assert clear_missing.json()["detail"] == "message not found"

    clear_wrong_actor = app_client.delete(
        "/api/chatroom/messages/user-msg/user-read-stamp"
    )
    assert clear_wrong_actor.status_code == 400
    assert clear_wrong_actor.json()["detail"] == "only AI messages can be stamped"

    stamp_missing = app_client.post(
        "/api/chatroom/messages/nope/user-read-stamp", json={}
    )
    assert stamp_missing.status_code == 404

    stamp_wrong_actor = app_client.post(
        "/api/chatroom/messages/user-msg/user-read-stamp", json={}
    )
    assert stamp_wrong_actor.status_code == 400
    assert stamp_wrong_actor.json()["detail"] == "only AI messages can be stamped"


def test_chatroom_router_keeps_the_documented_route_table():
    from routes import chatroom

    routes = {
        (method, route.path)
        for route in chatroom.router.routes
        for method in (route.methods or ())
    }
    assert routes == {
        ("GET", "/api/chatroom/rooms"),
        ("POST", "/api/chatroom/rooms"),
        ("GET", "/api/chatroom/rooms/{room_id}"),
        ("PUT", "/api/chatroom/rooms/{room_id}"),
        ("DELETE", "/api/chatroom/rooms/{room_id}"),
        ("GET", "/api/chatroom/rooms/{room_id}/settings"),
        ("PATCH", "/api/chatroom/rooms/{room_id}/settings"),
        ("GET", "/api/chatroom/config"),
        ("PUT", "/api/chatroom/config"),
        ("GET", "/api/chatroom/rooms/{room_id}/messages"),
        ("GET", "/api/chatroom/rooms/{room_id}/messages/search"),
        ("GET", "/api/chatroom/rooms/{room_id}/messages/around/{msg_id}"),
        ("GET", "/api/chatroom/rooms/{room_id}/messages/{msg_id}/retry-image"),
        ("PUT", "/api/chatroom/rooms/{room_id}/messages/{msg_id}/retry-image"),
        ("POST", "/api/chatroom/rooms/{room_id}/messages/{msg_id}/retry-image"),
        ("DELETE", "/api/chatroom/messages/{msg_id}"),
        ("PUT", "/api/chatroom/messages/{msg_id}"),
        ("PATCH", "/api/chatroom/messages/{msg_id}/feedback"),
        ("POST", "/api/chatroom/messages/{msg_id}/user-reaction"),
        ("POST", "/api/chatroom/messages/{msg_id}/user-read-stamp"),
        ("DELETE", "/api/chatroom/messages/{msg_id}/user-read-stamp"),
        ("POST", "/api/chatroom/messages/{msg_id}/edit-resend"),
        ("POST", "/api/chatroom/messages/{msg_id}/regenerate"),
        ("POST", "/api/chatroom/rooms/{room_id}/send"),
        ("POST", "/api/chatroom/rooms/{room_id}/reply-once"),
        ("POST", "/api/chatroom/rooms/{room_id}/ambient-voice/evaluate"),
        ("GET", "/api/chatroom/rooms/{room_id}/generation-status"),
        ("POST", "/api/chatroom/rooms/{room_id}/abort"),
        ("GET", "/api/chatroom/rooms/{room_id}/intimacy"),
        ("GET", "/api/chatroom/rooms/{room_id}/intimacy/preview"),
        ("PUT", "/api/chatroom/rooms/{room_id}/intimacy"),
        ("POST", "/api/chatroom/rooms/{room_id}/intimacy/start"),
        ("POST", "/api/chatroom/rooms/{room_id}/ai-chat"),
        ("GET", "/api/chatroom/rooms/{room_id}/memories"),
        ("POST", "/api/chatroom/rooms/{room_id}/digest"),
        ("POST", "/api/chatroom/rooms/{room_id}/memories"),
        ("PUT", "/api/chatroom/memories/{mem_id}"),
        ("PATCH", "/api/chatroom/memories/{mem_id}/unresolved"),
        ("GET", "/api/chatroom/memories/{mem_id}/source-legacy"),
        ("GET", "/api/chatroom/memories/{mem_id}/source"),
        ("POST", "/api/chatroom/memories/{mem_id}/source-selection"),
        ("DELETE", "/api/chatroom/memories/{mem_id}"),
        ("GET", "/api/chatroom/ambient-voice/listener"),
        ("POST", "/api/chatroom/ambient-voice/claim"),
        ("POST", "/api/chatroom/ambient-voice/release"),
        ("GET", "/api/chatroom/connor-status"),
        ("POST", "/api/chatroom/upload"),
    }
