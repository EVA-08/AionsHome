"""Chatroom message HTTP endpoints: CRUD, search, windows, feedback, reactions, reads.

Request parsing, validation, ``HTTPException`` mapping and response shapes live
here.  Every query goes through ``services.chatroom_messages`` and
``repositories.chatroom_repository``.  The AI reply that follows a read stamp
is still orchestrated by ``legacy`` until the AI-turn ticket moves it.
"""

from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from generation_control import cancellable, stream_generation_queue
from message_reactions import extract_single_emoji
from message_validation import (
    normalize_feedback,
    require_actor,
    require_message,
    require_non_empty_content,
)
from services import chatroom_ai_turns, chatroom_messages

router = APIRouter()


class MsgUpdate(BaseModel):
    content: str


class MessageFeedbackUpdate(BaseModel):
    rating: str
    reason: str


class ChatroomUserReactionRequest(BaseModel):
    emoji: str = ""


class ChatroomUserReadStampRequest(BaseModel):
    model: Optional[str] = None
    connor_model: Optional[str] = None
    whisper_mode: bool = False
    tts_enabled: bool = False
    tts_aion_voice: str = ""
    tts_connor_voice: str = ""


@router.get("/rooms/{room_id}/messages")
async def list_messages(room_id: str, limit: int = Query(50, ge=1, le=500), before: Optional[float] = Query(None)):
    return await chatroom_messages.list_messages(room_id, limit=limit, before=before)


@router.get("/rooms/{room_id}/messages/search")
async def search_messages(room_id: str, q: str = Query(..., min_length=1, max_length=80), limit: int = Query(50, ge=1, le=100)):
    return await chatroom_messages.search_messages(room_id, query=q, limit=limit)


@router.get("/rooms/{room_id}/messages/around/{msg_id}")
async def messages_around(room_id: str, msg_id: str, before_count: int = Query(60, ge=10, le=200), after_count: int = Query(30, ge=0, le=100)):
    return await chatroom_messages.messages_around(
        room_id,
        msg_id,
        before_count=before_count,
        after_count=after_count,
    )


@router.delete("/messages/{msg_id}")
async def delete_message(msg_id: str):
    await chatroom_messages.delete_message(msg_id)
    return {"ok": True}


@router.put("/messages/{msg_id}")
async def update_message(msg_id: str, body: MsgUpdate):
    """Save an AI text correction without invoking reply/command processing."""
    require_non_empty_content(body.content)
    msg = await chatroom_messages.get_message(msg_id)
    require_message(msg, detail="消息不存在")
    require_actor(msg, field="sender", allowed=("aion", "connor"), detail="这里只能编辑 AI 回复")
    data = await chatroom_messages.update_message_content(msg_id, body.content, row=msg)
    return {"ok": True, "message": data}


@router.patch("/messages/{msg_id}/feedback")
async def update_message_feedback(msg_id: str, body: MessageFeedbackUpdate):
    rating, reason = normalize_feedback(body.rating, body.reason)
    row = await chatroom_messages.get_message_for_feedback(msg_id)
    require_message(row, detail="message not found")
    allowed = {
        "group": ("aion", "connor"),
        "connor_1v1": ("connor",),
    }.get(row["room_type"], ())
    require_actor(row, field="sender", allowed=allowed, detail="only AI messages can be rated here")
    data = await chatroom_messages.update_feedback(
        msg_id,
        rating,
        reason,
        existing_created_at=row["ai_feedback_created_at"],
    )
    return {"ok": True, "message": data}


@router.post("/messages/{msg_id}/user-reaction")
async def set_chatroom_user_reaction(msg_id: str, body: ChatroomUserReactionRequest):
    """用户给聊天室 AI 消息贴/取消 emoji（静默记录，不唤醒回复）。"""
    row = await chatroom_messages.get_message_identity(msg_id)
    require_message(row, detail="message not found")
    require_actor(row, field="sender", allowed=("aion", "connor"), detail="only AI messages can receive user reactions")

    raw_emoji = (body.emoji or "").strip()
    if not raw_emoji:
        state = await chatroom_messages.clear_user_reaction(msg_id, row["room_id"])
    else:
        clean_emoji = extract_single_emoji(raw_emoji)
        if not clean_emoji:
            raise HTTPException(status_code=400, detail="invalid emoji")
        state = await chatroom_messages.set_user_reaction(msg_id, row["room_id"], clean_emoji)
    return {"ok": True, "msg_id": msg_id, **state}


@router.delete("/messages/{msg_id}/user-read-stamp")
async def clear_chatroom_user_read_stamp(msg_id: str):
    """用户取消聊天室 AI 消息上的「已阅」章（不触发回复）。"""
    row = await chatroom_messages.get_message_identity(msg_id)
    require_message(row, detail="message not found")
    require_actor(row, field="sender", allowed=("aion", "connor"), detail="only AI messages can be stamped")

    state = await chatroom_messages.clear_user_read(msg_id, row["room_id"])
    return {"ok": True, "stamped": False, "msg_id": msg_id, **state}


@router.post("/messages/{msg_id}/user-read-stamp")
@cancellable("chatroom", chatroom_ai_turns._save_cancelled_reply)
async def stamp_chatroom_message_read(msg_id: str, body: ChatroomUserReadStampRequest):
    """用户给聊天室 AI 消息盖「已阅」章，并单人通知该消息对应的 AI 响应一次。"""
    target = await chatroom_messages.get_message(msg_id)
    require_message(target, detail="message not found")
    target_actor = require_actor(
        target,
        field="sender",
        allowed=("aion", "connor"),
        detail="only AI messages can be stamped",
        normalize=lambda value: str(value or "").strip().lower(),
    )

    state = await chatroom_messages.mark_user_read(msg_id, target["room_id"])
    try:
        queue = await chatroom_ai_turns.read_stamp_reply(
            target=target,
            target_actor=target_actor,
            body=body,
            state=state,
        )
    except chatroom_ai_turns.ChatroomAIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    return StreamingResponse(
        stream_generation_queue(queue),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
