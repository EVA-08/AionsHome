"""Private-chat history routes: conversation/message CRUD, stars, windows, feedback, reads, reactions.

HTTP parsing, validation, ``HTTPException`` mapping and response shapes live
here.  Every database query for these endpoints goes through
``services.chat_history`` and ``repositories.chat_repository``.
"""

from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from config import default_model_key
from generation_control import cancellable, stream_generation_queue
from message_reactions import extract_single_emoji
from message_validation import (
    normalize_feedback,
    require_actor,
    require_message,
    require_non_empty_content,
)
from routes.files import delete_exported_file, export_conversation
from services import chat_history
from ws import manager

from . import legacy

router = APIRouter()


class ConvCreate(BaseModel):
    title: str = "新对话"
    model: str = Field(default_factory=default_model_key)


class ConvUpdate(BaseModel):
    title: Optional[str] = None
    model: Optional[str] = None


class MsgUpdate(BaseModel):
    content: str


class MessageFeedbackUpdate(BaseModel):
    rating: str
    reason: str


class UserReactionRequest(BaseModel):
    emoji: str = ""


class UserReadStampRequest(BaseModel):
    context_limit: int = 30
    whisper_mode: bool = False
    tts_enabled: bool = False
    tts_voice: str = ""
    client_id: str = ""


# ── 对话 CRUD ─────────────────────────────────────
@router.get("/api/conversations")
async def list_conversations():
    return await chat_history.list_conversations()


@router.post("/api/conversations")
async def create_conversation(body: Optional[ConvCreate] = None):
    # Callers such as the voice/video call overlays POST without a body to
    # create a default conversation; treat that the same as an empty object.
    body = body or ConvCreate()
    conv = await chat_history.create_conversation(body.title, body.model)
    await export_conversation(conv["id"])
    return conv


@router.put("/api/conversations/{conv_id}")
async def update_conversation(conv_id: str, body: ConvUpdate):
    await chat_history.update_conversation(conv_id, title=body.title, model=body.model)
    await export_conversation(conv_id)
    return {"ok": True}


@router.delete("/api/conversations/{conv_id}")
async def delete_conversation(conv_id: str):
    await chat_history.delete_conversation(conv_id)
    delete_exported_file(conv_id)
    return {"ok": True}


# ── 消息 CRUD ─────────────────────────────────────
@router.get("/api/conversations/{conv_id}/messages")
async def list_messages(conv_id: str, limit: int = Query(50, ge=1, le=500), before: Optional[float] = Query(None)):
    """获取消息，支持分页。limit=条数，before=时间戳(加载更早的消息)"""
    return await chat_history.list_messages(conv_id, limit=limit, before=before)


@router.delete("/api/messages/{msg_id}")
async def delete_message(msg_id: str):
    conv_id = await chat_history.delete_message(msg_id)
    if conv_id:
        await export_conversation(conv_id)
    return {"ok": True}


@router.put("/api/messages/{msg_id}")
async def update_message(msg_id: str, body: MsgUpdate):
    require_non_empty_content(body.content)
    msg = await chat_history.get_message(msg_id)
    require_message(msg, detail="消息不存在")
    require_actor(msg, field="role", allowed=("user", "assistant"), detail="只能编辑聊天消息")
    data = await chat_history.update_message_content(msg_id, body.content)
    await export_conversation(data["conv_id"])
    return {"ok": True, "message": data}


# ── 星标消息 ─────────────────────────────────────
@router.patch("/api/messages/{msg_id}/star")
async def toggle_star_message(msg_id: str):
    """切换消息星标状态"""
    starred = await chat_history.toggle_star(msg_id)
    if starred is None:
        return {"error": "message not found"}
    return {"ok": True, "starred": starred}


@router.patch("/api/messages/{msg_id}/feedback")
async def update_message_feedback(msg_id: str, body: MessageFeedbackUpdate):
    rating, reason = normalize_feedback(body.rating, body.reason)
    row = await chat_history.get_message(msg_id)
    require_message(row, detail="message not found")
    require_actor(row, field="role", allowed=("assistant",), detail="only assistant messages can be rated")
    message = await chat_history.update_feedback(
        msg_id,
        rating,
        reason,
        existing_created_at=row["ai_feedback_created_at"],
    )
    return {"ok": True, "message": message}


@router.get("/api/starred-messages")
async def list_starred_messages():
    """获取所有星标消息，按时间倒序，附带对话标题"""
    return await chat_history.list_starred_messages()


@router.get("/api/conversations/{conv_id}/messages-around/{msg_id}")
async def messages_around(conv_id: str, msg_id: str, limit: int = Query(25, ge=1, le=100)):
    """获取指定消息前后各 limit 条消息，用于跳转定位"""
    return await chat_history.messages_around(conv_id, msg_id, limit=limit)


# ── 用户反应与已读 ────────────────────────────────
@router.post("/api/messages/{msg_id}/user-reaction")
async def set_private_user_reaction(msg_id: str, body: UserReactionRequest):
    """用户给私聊 AI 消息贴/取消 emoji（静默记录，不唤醒回复）。"""
    row = await chat_history.get_message(msg_id)
    require_message(row, detail="message not found")
    require_actor(row, field="role", allowed=("assistant",), detail="only AI messages can receive user reactions")

    raw_emoji = (body.emoji or "").strip()
    if not raw_emoji:
        state = await chat_history.clear_user_reaction(msg_id, row["conv_id"])
    else:
        clean_emoji = extract_single_emoji(raw_emoji)
        if not clean_emoji:
            raise HTTPException(status_code=400, detail="invalid emoji")
        state = await chat_history.set_user_reaction(msg_id, row["conv_id"], clean_emoji)
    return {"ok": True, "msg_id": msg_id, **state}


@router.delete("/api/messages/{msg_id}/user-read-stamp")
async def clear_private_user_read_stamp(msg_id: str):
    """用户取消私聊 AI 消息上的「已阅」章（不触发回复）。"""
    row = await chat_history.get_message(msg_id)
    require_message(row, detail="message not found")
    require_actor(row, field="role", allowed=("assistant",), detail="only AI messages can be stamped")

    state = await chat_history.clear_user_read(msg_id, row["conv_id"])
    return {"ok": True, "stamped": False, "msg_id": msg_id, **state}


@router.post("/api/messages/{msg_id}/user-read-stamp")
@cancellable("private", legacy._save_cancelled_reply)
async def stamp_private_message_read(msg_id: str, body: UserReadStampRequest):
    """用户给私聊 AI 消息盖「已阅」章并通知 Aion 响应一次。"""
    if body.client_id:
        manager.set_last_sender(body.client_id)

    target = await chat_history.get_message(msg_id)
    require_message(target, detail="message not found")
    require_actor(target, field="role", allowed=("assistant",), detail="only AI messages can be stamped")
    conv_id = target["conv_id"]
    conv_model = await chat_history.get_conversation_model(conv_id)
    state = await chat_history.mark_user_read(msg_id, conv_id)
    queue = await chat_history.stream_read_stamp_reply(
        target=target,
        conv_model=conv_model,
        body=body,
        state=state,
    )
    return StreamingResponse(
        stream_generation_queue(queue),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
