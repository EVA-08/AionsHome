"""HTTP contract for private-chat history, stars, windows, feedback, reads and reactions.

These tests characterize the externally visible behavior of the endpoints that
move from ``routes.chat`` into its ``history`` submodule (ticket #75).  They run
against the real application through ``app_client`` on an isolated database, so
they stay valid regardless of how the package is laid out internally.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiosqlite

import database
import services.chat_history as chat_history


def _run(coro):
    return asyncio.run(coro)


def seed_conversation(
    conv_id: str = "conv_hist",
    *,
    title: str = "History",
    model: str = "gemini-3-flash",
    updated_at: float = 100.0,
) -> None:
    async def run():
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations (id, title, model, created_at, updated_at) "
                "VALUES (?,?,?,?,?)",
                (conv_id, title, model, 10.0, updated_at),
            )
            await db.commit()

    _run(run())


def seed_message(
    msg_id: str,
    conv_id: str = "conv_hist",
    *,
    role: str = "assistant",
    content: str = "正文",
    created_at: float = 100.0,
    starred: int = 0,
) -> None:
    async def run():
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO messages (id, conv_id, role, content, created_at, attachments, starred) "
                "VALUES (?,?,?,?,?,?,?)",
                (msg_id, conv_id, role, content, created_at, "[]", starred),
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


def test_conversation_crud_round_trip(app_client):
    created = app_client.post("/api/conversations", json={"title": "新主题"})
    assert created.status_code == 200
    conv = created.json()
    assert conv["title"] == "新主题"
    assert conv["id"].startswith("conv_")
    assert conv["model"]

    defaulted = app_client.post("/api/conversations", json={})
    assert defaulted.status_code == 200
    assert defaulted.json()["title"] == "新对话"

    listing = app_client.get("/api/conversations")
    assert listing.status_code == 200
    by_id = {item["id"]: item for item in listing.json()}
    assert by_id[conv["id"]]["title"] == "新主题"
    assert by_id[conv["id"]]["message_count"] == 0

    renamed = app_client.put(
        f"/api/conversations/{conv['id']}", json={"title": "改名后"}
    )
    assert renamed.status_code == 200
    assert renamed.json() == {"ok": True}
    after = {item["id"]: item for item in app_client.get("/api/conversations").json()}
    assert after[conv["id"]]["title"] == "改名后"

    deleted = app_client.delete(f"/api/conversations/{conv['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}
    remaining = {item["id"] for item in app_client.get("/api/conversations").json()}
    assert conv["id"] not in remaining


def test_conversation_create_accepts_empty_body(app_client):
    # Voice/video call auto-create posts with no body (api("POST", "/api/conversations")).
    created = app_client.post(
        "/api/conversations", headers={"Content-Type": "application/json"}
    )
    assert created.status_code == 200
    conv = created.json()
    assert conv["id"].startswith("conv_")
    assert conv["title"] == "新对话"
    assert conv["model"]


def test_message_listing_pagination_and_window(app_client):
    seed_conversation()
    for index, timestamp in enumerate((100.0, 200.0, 300.0, 400.0, 500.0), start=1):
        seed_message(f"m{index}", content=f"c{index}", created_at=timestamp)

    latest = app_client.get("/api/conversations/conv_hist/messages?limit=3")
    assert latest.status_code == 200
    assert [row["id"] for row in latest.json()] == ["m3", "m4", "m5"]
    assert latest.json()[0]["attachments"] == []
    assert latest.json()[0]["starred"] == 0

    earlier = app_client.get(
        "/api/conversations/conv_hist/messages?limit=2&before=400"
    )
    assert earlier.status_code == 200
    assert [row["id"] for row in earlier.json()] == ["m2", "m3"]

    window = app_client.get("/api/conversations/conv_hist/messages-around/m3?limit=1")
    assert window.status_code == 200
    assert [row["id"] for row in window.json()] == ["m3", "m4"]

    missing = app_client.get("/api/conversations/conv_hist/messages-around/nope")
    assert missing.status_code == 200
    assert missing.json() == []


def test_message_edit_and_delete_contract(app_client):
    seed_conversation()
    seed_message("edit-me", role="user", content="旧文本")

    updated = app_client.put("/api/messages/edit-me", json={"content": "新文本"})
    assert updated.status_code == 200
    assert updated.json()["ok"] is True
    assert updated.json()["message"]["content"] == "新文本"
    row = fetch_row("SELECT content FROM messages WHERE id=?", ("edit-me",))
    assert row["content"] == "新文本"

    empty = app_client.put("/api/messages/edit-me", json={"content": "  \n "})
    assert empty.status_code == 400
    assert empty.json()["detail"] == "内容不能为空"

    missing = app_client.put("/api/messages/nope", json={"content": "新文本"})
    assert missing.status_code == 404
    assert missing.json()["detail"] == "消息不存在"

    deleted = app_client.delete("/api/messages/edit-me")
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}
    listing = app_client.get("/api/conversations/conv_hist/messages")
    assert listing.json() == []
    assert app_client.delete("/api/messages/edit-me").json() == {"ok": True}


def test_star_toggle_and_starred_listing(app_client):
    seed_conversation(title="Starred Conversation")
    seed_message("star-me", content="值得收藏", created_at=200.0)

    first = app_client.patch("/api/messages/star-me/star")
    assert first.status_code == 200
    assert first.json() == {"ok": True, "starred": 1}
    second = app_client.patch("/api/messages/star-me/star")
    assert second.json() == {"ok": True, "starred": 0}

    seed_message("starred", content="已收藏", created_at=300.0, starred=1)
    listing = app_client.get("/api/starred-messages")
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()] == ["starred"]
    assert listing.json()[0]["conv_title"] == "Starred Conversation"
    assert listing.json()[0]["attachments"] == []

    missing = app_client.patch("/api/messages/nope/star")
    assert missing.status_code == 200
    assert missing.json() == {"error": "message not found"}


def test_feedback_contract(app_client):
    seed_conversation()
    seed_message("ai-msg", role="assistant")
    seed_message("user-msg", role="user")

    rated = app_client.patch(
        "/api/messages/ai-msg/feedback", json={"rating": "like", "reason": "很有帮助"}
    )
    assert rated.status_code == 200
    assert rated.json()["message"]["ai_feedback_rating"] == "like"
    row = fetch_row(
        "SELECT ai_feedback_rating, ai_feedback_reason FROM messages WHERE id=?",
        ("ai-msg",),
    )
    assert row["ai_feedback_rating"] == "like"
    assert row["ai_feedback_reason"] == "很有帮助"

    bad_rating = app_client.patch(
        "/api/messages/ai-msg/feedback", json={"rating": "meh", "reason": "好"}
    )
    assert bad_rating.status_code == 400
    assert bad_rating.json()["detail"] == "rating must be like or dislike"

    no_reason = app_client.patch(
        "/api/messages/ai-msg/feedback", json={"rating": "like", "reason": "  "}
    )
    assert no_reason.status_code == 400
    assert no_reason.json()["detail"] == "reason is required"

    missing = app_client.patch(
        "/api/messages/nope/feedback", json={"rating": "like", "reason": "好"}
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "message not found"

    wrong_actor = app_client.patch(
        "/api/messages/user-msg/feedback", json={"rating": "like", "reason": "好"}
    )
    assert wrong_actor.status_code == 400
    assert wrong_actor.json()["detail"] == "only assistant messages can be rated"


def test_user_reaction_and_read_stamp_contract(app_client):
    seed_conversation()
    seed_message("ai-msg", role="assistant")
    seed_message("user-msg", role="user")

    added = app_client.post("/api/messages/ai-msg/user-reaction", json={"emoji": "😀"})
    assert added.status_code == 200
    assert added.json()["ok"] is True
    assert added.json()["msg_id"] == "ai-msg"
    reactions = fetch_row(
        "SELECT emoji FROM message_reactions WHERE msg_id=? AND actor='user'",
        ("ai-msg",),
    )
    assert reactions["emoji"] == "😀"

    removed = app_client.post("/api/messages/ai-msg/user-reaction", json={"emoji": ""})
    assert removed.status_code == 200
    assert removed.json()["ok"] is True

    invalid = app_client.post(
        "/api/messages/ai-msg/user-reaction", json={"emoji": "ab"}
    )
    assert invalid.status_code == 400
    assert invalid.json()["detail"] == "invalid emoji"

    wrong_actor = app_client.post(
        "/api/messages/user-msg/user-reaction", json={"emoji": "😀"}
    )
    assert wrong_actor.status_code == 400
    assert wrong_actor.json()["detail"] == "only AI messages can receive user reactions"

    missing = app_client.post("/api/messages/nope/user-reaction", json={"emoji": "😀"})
    assert missing.status_code == 404
    assert missing.json()["detail"] == "message not found"

    cleared = app_client.delete("/api/messages/ai-msg/user-read-stamp")
    assert cleared.status_code == 200
    assert cleared.json()["ok"] is True
    assert cleared.json()["stamped"] is False
    assert cleared.json()["msg_id"] == "ai-msg"

    clear_missing = app_client.delete("/api/messages/nope/user-read-stamp")
    assert clear_missing.status_code == 404
    assert clear_missing.json()["detail"] == "message not found"

    clear_wrong_actor = app_client.delete("/api/messages/user-msg/user-read-stamp")
    assert clear_wrong_actor.status_code == 400
    assert clear_wrong_actor.json()["detail"] == "only AI messages can be stamped"

    stamp_missing = app_client.post("/api/messages/nope/user-read-stamp", json={})
    assert stamp_missing.status_code == 404

    stamp_wrong_actor = app_client.post(
        "/api/messages/user-msg/user-read-stamp", json={}
    )
    assert stamp_wrong_actor.status_code == 400
    assert stamp_wrong_actor.json()["detail"] == "only AI messages can be stamped"


def test_user_read_stamp_success_path_persists_the_acknowledgement(app_client):
    """The read-stamp SSE path must build, persist and broadcast its reply."""
    seed_conversation()
    seed_message("stamp-target", role="assistant", content="晚安")

    stream_result = SimpleNamespace(
        committed_text="看见了，早点休息。",
        notice="",
        stop_reason=None,
        diagnostic_error=None,
    )

    async def passthrough(text, *args, **kwargs):
        return text

    async def finalize(text, **kwargs):
        return text

    async def consume(*args, **kwargs):
        return stream_result, "看见了，早点休息。", False, False

    patches = [
        patch.object(chat_history, "record_aion_private_active", new=AsyncMock()),
        patch.object(chat_history.cam, "reset_patrol_timer", new=Mock()),
        patch.object(
            chat_history.chat_context,
            "_resolve_private_chat_model",
            return_value=("unit-model", False),
        ),
        patch.object(chat_history, "fetch_merged_timeline", new=AsyncMock(return_value=[])),
        patch.object(
            chat_history,
            "with_family_dynamics",
            new=AsyncMock(side_effect=lambda merged: merged),
        ),
        patch.object(chat_history, "render_merged_timeline", return_value=[]),
        patch.object(
            chat_history,
            "load_worldbook",
            return_value={"ai_name": "A", "user_name": "U"},
        ),
        patch.object(chat_history, "_insert_private_ability_block", new=AsyncMock(return_value=0)),
        patch.object(chat_history, "build_health_summary", new=AsyncMock(return_value="")),
        patch.object(chat_history, "_consume_chat_realtime_stream", new=consume),
        patch.object(chat_history, "_is_ai_error_text", return_value=False),
        patch.object(chat_history, "_finalize_private_reactions", new=finalize),
        patch.object(chat_history, "process_pat_commands", new=passthrough),
        patch.object(chat_history, "process_ambience_commands", new=passthrough),
        patch.object(
            chat_history,
            "finish_kitchen_reply",
            new=AsyncMock(side_effect=lambda text, **kwargs: (text, [])),
        ),
        patch.object(chat_history, "process_widget_control_commands", new=passthrough),
        patch.object(
            chat_history,
            "_extract_reply_image_attachments",
            side_effect=lambda text: (text, []),
        ),
        patch.object(
            chat_history,
            "_with_link_previews",
            new=AsyncMock(side_effect=lambda content, atts: list(atts or [])),
        ),
        patch.object(chat_history, "strip_urls_for_message", side_effect=lambda text: text),
        patch.object(chat_history.manager, "broadcast", new=AsyncMock()),
        patch.object(chat_history.chat_context, "export_conversation", new=AsyncMock()),
        patch.object(chat_history, "emit_chat_debug", new=AsyncMock()),
    ]
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        response = app_client.post("/api/messages/stamp-target/user-read-stamp", json={})

    assert response.status_code == 200
    messages = app_client.get("/api/conversations/conv_hist/messages?limit=50").json()
    replies = [
        message for message in messages
        if message["role"] == "assistant" and message["content"] == "看见了，早点休息。"
    ]
    assert len(replies) == 1
    assert replies[0]["model_key"] == "unit-model"


def test_chat_router_keeps_the_documented_route_table():
    from routes import chat

    routes = {
        (method, route.path)
        for route in chat.router.routes
        for method in (route.methods or ())
    }
    assert routes == {
        ("GET", "/api/conversations"),
        ("POST", "/api/conversations"),
        ("PUT", "/api/conversations/{conv_id}"),
        ("DELETE", "/api/conversations/{conv_id}"),
        ("GET", "/api/conversations/{conv_id}/messages"),
        ("GET", "/api/conversations/{conv_id}/messages-around/{msg_id}"),
        ("GET", "/api/conversations/{conv_id}/generation-status"),
        ("POST", "/api/conversations/{conv_id}/abort"),
        ("POST", "/api/conversations/{conv_id}/send"),
        ("POST", "/api/conversations/{conv_id}/regenerate"),
        ("GET", "/api/conversations/{conv_id}/intimacy"),
        ("GET", "/api/conversations/{conv_id}/intimacy/preview"),
        ("PUT", "/api/conversations/{conv_id}/intimacy"),
        ("POST", "/api/conversations/{conv_id}/intimacy/start"),
        ("GET", "/api/luckin/order/{order_id}"),
        ("DELETE", "/api/messages/{msg_id}"),
        ("PUT", "/api/messages/{msg_id}"),
        ("PATCH", "/api/messages/{msg_id}/star"),
        ("PATCH", "/api/messages/{msg_id}/feedback"),
        ("POST", "/api/messages/{msg_id}/edit-resend"),
        ("POST", "/api/messages/{msg_id}/user-reaction"),
        ("POST", "/api/messages/{msg_id}/user-read-stamp"),
        ("DELETE", "/api/messages/{msg_id}/user-read-stamp"),
        ("GET", "/api/starred-messages"),
        ("POST", "/api/video-call-sys-msg"),
        ("POST", "/api/video-call-init-sys-msg"),
        ("POST", "/api/cam-check-trigger"),
    }

